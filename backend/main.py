# -*- coding: utf-8 -*-
"""职途罗盘 · FastAPI 入口（spec §5 API 规格）

正式接口：POST /api/chat、GET /api/session/{id}、POST /api/reset
调试接口：POST /api/tool —— 直接调用工具层，供 curl 验证（不依赖 DeepSeek 调用）。
启动行为：startup 时校验 DEEPSEEK_API_KEY，缺失即报错退出（fail fast，无兜底）。
"""
import json
import logging
import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import deepseek
import prompt
import session
from kb import KB_ROOT, DIRECTIONS, MAJORS, dispatch_tool

log = logging.getLogger("compass")
logging.basicConfig(level=logging.INFO)

app = FastAPI(title="职途罗盘", version="0.1.0")


@app.on_event("startup")
def _check_env():
    deepseek.require_key()  # 缺失 → RuntimeError，服务启动失败


# ---------- 请求/响应模型 ----------


class ChatRequest(BaseModel):
    session_id: str
    message: str


class ChatResponse(BaseModel):
    reply: str
    state: dict
    tools_used: list
    error: str = None


class ToolRequest(BaseModel):
    name: str
    arguments: dict


class ResetRequest(BaseModel):
    session_id: str


class RewindRequest(BaseModel):
    session_id: str
    to_index: int


# ---------- 正式接口 ----------


def _format_reminder(st: dict) -> str:
    """本轮格式提醒（临时注入通道，不进 history）：当前已纳入值 + 末行必须重写标记行。"""
    interest = st.get("interest") or {}
    assessment = st["assessment"]["types"] if st["assessment"].get("done") else "未做"
    return (
        f"【本轮格式提醒】当前已纳入：专业={st.get('major') or 'null'}；"
        f"兴趣=正向:{interest.get('positive') or 'null'}/负向:{interest.get('negative') or 'null'}；"
        f"目标={st.get('target') or 'null'}；测评={assessment}。\n"
        "本轮回复最后一行必须重新完整输出【已纳入】行，未变化项照抄，未知项写 null。"
    )


@app.post("/api/chat")
def chat(req: ChatRequest):
    """v1.6：SSE 流式端点。事件五种：delta / tool / hitl / done / error（管理员 D1 约束 1）。

    断流必发 error（约束 5）；收尾逻辑（标记解析/降级计数/入历史）在 done 前完成。
    v1.13：测评进行中时先走状态机——作答/终止消息不进入模型。
    """
    if not req.session_id or len(req.session_id) > 64 or not req.message or len(req.message) > 4000:
        return StreamingResponse(_error_stream("bad_request"), media_type="text/event-stream")

    sess = session.get_or_create(req.session_id)

    # ---------- v1.13 测评状态机：组间零模型参与（后端出题、计分，模型只在结算时解读） ----------
    if (sess.get("quiz") or {}).get("active"):
        m = _QUIZ_ANSWER_RE.match(req.message.strip())
        if m:
            scores = _parse_quiz_answers(m.group(2))
            if scores:
                round_no = int(m.group(1))
                sess["quiz"]["rounds"][round_no] = scores
                nxt = round_no + 1
                if nxt <= 6:
                    return _quiz_card_response(req, sess, nxt)   # 直接出下一组卡，不调模型
                return _model_stream_response(req, sess, _quiz_settle(sess))  # 答满 36 题：结算后模型解读
        if "终止测评" in req.message:
            return _model_stream_response(req, sess, _quiz_settle(sess))      # 终止：结算后模型解读

    return _model_stream_response(req, sess, None)


def _model_stream_response(req: ChatRequest, sess: dict, extra_note):
    system = prompt.build_system(sess)

    # 格式提醒 + 降级注入 + 上轮候选清单（hitl 编号映射）+ v1.13 测评结算注入 拼接
    parts = []
    if extra_note:
        parts.append(extra_note)
    pending = sess.pop("pending_injection", None)
    if pending:
        parts.append(pending)
    last_hitl = sess.pop("last_hitl", None)
    if last_hitl:
        lines = ["【上一轮系统向你发起的选择（编号按此对应）】"]
        if last_hitl.get("question"):
            lines.append(f"问题：{last_hitl['question']}")
        for i, opt in enumerate(last_hitl.get("options", []), start=1):
            name = opt.get("key") or opt.get("label") or ""
            desc = opt.get("description")
            if opt.get("jd_count") is not None:
                extra = f"（{opt['jd_count']} 条）"
            elif desc:
                extra = f"（{desc}）"
            else:
                extra = ""
            lines.append(f"{i}. {name}{extra}")
        lines.append("学生可能点选编号选项（消息形如「我选择：2 <名称>」），也可能跳过（「跳过这个选择」）或自定义回答，按消息内容理解并继续流程。")
        parts.append("\n".join(lines))
    parts.append(_format_reminder(sess["state"]))
    injected_note = "\n\n".join(parts)

    def sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    def stream():
        gen = deepseek.run_turn(system, sess["history"], req.message,
                                 injected_note=injected_note)
        reply = ""
        tools_used = []
        try:
            while True:
                ev, payload = next(gen)
                if ev == "delta":
                    reply += payload
                    yield sse("delta", {"text": payload})  # 事件 data 统一为对象
                else:
                    if ev == "hitl":
                        if payload.get("kind") == "quiz":
                            # v1.13：题目后端权威化（忽略模型传的 items），并激活状态机
                            payload["items"] = quiz_round_items(max(1, int(payload.get("round_no", 1) or 1)))
                            sess.setdefault("quiz", {"active": False, "rounds": {}})["active"] = True
                        else:
                            sess["last_hitl"] = payload  # 缓存候选，下轮注入编号映射
                    yield sse(ev, payload)
        except StopIteration as e:
            reply, tools_used = e.value
        except deepseek.ChatUnavailable as e:
            log.warning("chat unavailable: %s", e)
            yield sse("error", {"error": "service_unavailable"})
            return
        except GeneratorExit:
            # v1.8 停止任务：客户端断开（点停止/关页），半截回复剥离标记后入历史，保证轮次成对
            if reply:
                try:
                    body, _ = session.parse_marker_into(sess, reply)
                    session.append_round(sess, req.message, body or "（已停止）")
                except Exception:
                    pass
            raise
        except Exception as e:  # 断流/未知异常必发 error，不卡死（约束 5）
            log.warning("chat stream error: %s", type(e).__name__)
            yield sse("error", {"error": "service_unavailable"})
            return

        body, marker_ok = session.parse_marker_into(sess, reply)
        session.append_round(sess, req.message, body)

        # §5.5 降级计数（实体轮且未调工具 → +1；调了/非实体轮 → 清零）
        if _has_entity(req.message):
            if tools_used:
                sess["no_tool_streak"] = 0
            else:
                sess["no_tool_streak"] += 1
                if sess["no_tool_streak"] >= 2:
                    summary = _entity_shard_summary(req.message)
                    if summary:
                        sess["pending_injection"] = summary
                        sess["no_tool_streak"] = 0
                        if sess["injected_once"]:
                            sess["injected_once"] = False
                        else:
                            sess["injected_once"] = True
        else:
            sess["no_tool_streak"] = 0

        state = session.view_state(req.session_id) or {}
        if not marker_ok:
            state["marker_ok"] = False
        yield sse("done", {"state": state, "tools_used": tools_used})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _error_stream(code: str):
    yield f"event: error\ndata: {json.dumps({'error': code}, ensure_ascii=False)}\n\n"


# ---------- v1.13 测评状态机辅助 ----------
import re as _re  # noqa: E402
from kb import QUIZ_TYPES, quiz_round_items  # noqa: E402

_QUIZ_ANSWER_RE = _re.compile(r"^测评第(\d+)组作答：\s*(.+)$")


def _parse_quiz_answers(s: str):
    """解析「1③ 2② 3④ …」为 [6 个 1-4 分]；格式不合法返回 None。"""
    scores = []
    for p in s.replace("，", " ").split():
        mm = _re.match(r"^([1-6])([①②③④])$", p.strip())
        if not mm:
            return None
        scores.append("①②③④".index(mm.group(2)) + 1)
    return scores if len(scores) == 6 else None


def _quiz_settle(sess: dict) -> str:
    """结算（终止或答满）：只计答满 6 题的组，按型平均，关闭状态机，返回注入文本。"""
    quiz = sess.get("quiz") or {"active": False, "rounds": {}}
    quiz["active"] = False
    full = {no: v for no, v in (quiz.get("rounds") or {}).items() if v}
    per_type = {t: [] for t in QUIZ_TYPES}
    for no, scores in sorted(full.items()):
        for i, t in enumerate(QUIZ_TYPES):
            if i < len(scores):
                per_type[t].append(scores[i])
    quiz["rounds"] = {}
    n_items = sum(len(v) for v in per_type.values())
    sess["state"]["assessment"] = {"done": True, "answered": n_items,
                                    "types": "未形成有效结果" if n_items == 0 else "结算中"}
    if n_items == 0:
        return ("【系统测评结果】无有效作答（没有任何答满 6 题的完整组）。"
                "请如实告知学生测评数据不足，回到四步流程继续。")
    avgs = {t: round(sum(v) / len(v), 2) for t, v in per_type.items() if v}
    ranked = sorted(avgs.items(), key=lambda kv: (-kv[1], kv[0]))
    main_t, sub_t = ranked[0][0], ranked[1][0]
    sess["state"]["assessment"] = {"done": True, "answered": n_items,
                                    "types": f"主{main_t}、次{sub_t}"}
    lines = ["【系统通知｜测评托管状态（v1.15）】",
             "本会话测评期间：题目卡由系统直接向学生发出、学生在卡片上作每组的作答也由系统直接接收并计分——你未参与任何组间轮次，这是正常的托管状态，**不要反问或怀疑数据**；上文历史中的「[系统]」开头的消息就是这些自动动作的记录。系统已完成计分：",
             f"有效作答：{len(full)} 组共 {n_items} 题（不足 12 题时可靠性有限，须向学生说明）。",
             "各型均分：" + "，".join(f"{t}={v}" for t, v in ranked) + "。",
             f"主类型：{main_t}（{avgs[main_t]}）；次类型：{sub_t}（{avgs[sub_t]}）。",
             "请直接基于上述结果向学生解读：主/次类型含义与对应方向（按既定映射）、下一步建议；不要重新逐题计分，不要让用户选择口径（通俗表述，禁内部术语）。"]
    return "\n".join(lines)


def _quiz_card_response(req: ChatRequest, sess: dict, round_no: int):
    """v1.13 纯卡片轮：后端直接出下一组题卡（SSE：hitl + done），不调用模型。

    v1.15：把「系统已发卡」写入 history 占位，让模型后续轮次知道测评托管动作发生过。
    """
    def sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    def stream():
        yield sse("hitl", {"kind": "quiz", "round_no": round_no,
                           "items": quiz_round_items(round_no)})
        # v1.15：作答与系统动作入历史（模型后续能看见测评轨迹，防止“只发过两组”类错位）
        try:
            session.append_round(sess, req.message, f"[系统] 已向学生发出第 {round_no} 组测评题卡（共 6 题），等待作答。")
        except Exception:
            pass
        state = session.view_state(req.session_id) or {}
        yield sse("done", {"state": state, "tools_used": ["quiz_group"]})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/session/{sid}")
def get_session(sid: str):
    state = session.view_state(sid)
    if state is None:
        raise HTTPException(status_code=404, detail="not_found")  # v1.16 对齐 spec §5.2
    sess = session.get(sid)
    turns = (len(sess["history"]) // 2) if sess else 0
    return {"state": state, "turns": turns}  # v1.17：turns 供前端对齐回退索引


@app.post("/api/reset")
def reset(req: ResetRequest):
    session.reset(req.session_id)
    return {"ok": True}


@app.post("/api/rewind")
def rewind(req: RewindRequest):
    """v1.8 对话回退：删第 to_index（0 基）条用户消息及之后全部，恢复该轮前状态快照。"""
    sess = session.get(req.session_id)
    if sess is None:
        return {"ok": False, "error": "not_found"}
    user_text = session.rewind(sess, req.to_index)
    if user_text is None:
        return {"ok": False, "error": "bad_index"}
    state = session.view_state(req.session_id) or {}
    return {"ok": True, "user_text": user_text, "state": state}


# ---------- 调试接口（spec §5 v1.4：curl 验证工具层）----------


@app.post("/api/tool")
def tool(req: ToolRequest):
    result, _hitl = dispatch_tool(req.name, json.dumps(req.arguments, ensure_ascii=False))
    return {"result": result}


# ---------- §5.5 实体判定（词表 = 89 专业名 + 47 方向名/17 门类，归一化子串） ----------

from kb import _norm  # noqa: E402

_ENTITY_WORDS = [m.norm for m in MAJORS if m.norm] + \
    [d.norm_name for d in DIRECTIONS if d.norm_name and not d.is_uncategorized] + \
    [d.norm_gate for d in DIRECTIONS if not d.is_uncategorized]
_ENTITY_MIN_LEN = 2


def _has_entity(text: str) -> bool:
    q = _norm(text)
    if len(q) < _ENTITY_MIN_LEN:
        return False
    return any(w and len(w) >= 2 and (w in q or q in w) for w in _ENTITY_WORDS)


def _entity_shard_summary(text: str):
    """第一级降级：取消息命中的专业/方向分片概况段（JD 总量、占比、抽样口径）。"""
    q = _norm(text)
    best = None
    for d in DIRECTIONS:
        if d.is_uncategorized or not os.path.exists(d.shard_path):
            continue
        if d.norm_name and len(d.norm_name) >= 2 and (d.norm_name in q or q in d.norm_name):
            if best is None or d.jd_count > best.jd_count:
                best = d
    if best is not None:
        head = _shard_head(best.shard_path)
        return f"【系统注入 · 知识库概况】{best.key}：{head}"
    for m in MAJORS:
        if m.norm and len(m.norm) >= 2 and (m.norm in q or q in m.norm):
            path = os.path.join(KB_ROOT, "kb1_专业能力库", m.path)
            if os.path.exists(path):
                return f"【系统注入 · 知识库概况】专业 {m.name}：{_shard_head(path)}"
    return None


def _shard_head(path: str, lines: int = 8) -> str:
    with open(path, encoding="utf-8") as f:
        return "\n".join(f.read().splitlines()[:lines])


# ---------- 同源静态托管（节点③：必须挂在所有 /api/* 路由定义之后，否则接口全 404）----------
from fastapi.staticfiles import StaticFiles  # noqa: E402

_FRONTEND = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend"))
app.mount("/", StaticFiles(directory=_FRONTEND, html=True), name="frontend")

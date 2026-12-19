# -*- coding: utf-8 -*-
"""职途罗盘 · FastAPI 入口（spec §5 API 规格）

正式接口：POST /api/chat、GET /api/session/{id}、POST /api/reset
调试接口：POST /api/tool —— 直接调用工具层，供 curl 验证（不依赖 DeepSeek 调用）。
启动行为：startup 时校验 DEEPSEEK_API_KEY，缺失即报错退出（fail fast，无兜底）。
"""
import copy
import json
import logging
import os
import re

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import deepseek
import prompt
import session
from kb import KB_ROOT, DIRECTIONS, MAJORS, dispatch_tool, unsupported_job_stat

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


class RestoreRequest(BaseModel):
    session_id: str
    messages: list


# ---------- 正式接口 ----------


def _format_reminder(st: dict) -> str:
    """本轮格式提醒（临时注入通道，不进 history）：当前已纳入值 + 末行必须重写标记行。"""
    interest = st.get("interest") or {}
    assessment = st["assessment"]["types"] if st["assessment"].get("done") else "未做"
    return (
        f"【本轮格式提醒】当前已纳入：专业={st.get('major') or 'null'}；"
        f"兴趣=正向:{interest.get('positive') or 'null'}/负向:{interest.get('negative') or 'null'}；"
        f"目标={st.get('target') or 'null'}；测评={assessment}。\n"
        "本轮回复最后一行必须重新完整输出【已纳入】行，未变化项写 null，明确撤回写 clear。"
        "若本轮调用 ask_user 或 quiz_group 发出卡片，卡片前正文的最后一行也必须输出【已纳入】行。"
    )


_JOB_REF = re.compile(r'(?:[-*]\s+)?【招聘统计:([^】\n]+)】')
_UNVERIFIED_JOB_TEXT = re.compile(
    r'[%％]|\d[\d,.]*\s*/\s*\d|\d[\d,.]*\s*(?:[万千百]\s*)?(?:条|份|个)?\s*(?:岗位|职位|样本|JD)'
    r'|(?:岗位|职位|样本|JD|招聘|校招|实习岗).{0,20}(?:\d[\d,.]*|[一二两三四五六七八九十百千万]+)\s*(?:条|份|万|千)'
    r'|\d{3,}\s*(?:条|份)|\d[\d,.]*\s*[万千]\s*(?:条|份)'
    r'|(?:百分之|占比|出现率|同比|环比|增速|增长最快|成(?:的|为)(?:岗位|样本))'
    r'|(?:查到|查了|查过|检索了|读了|看了|核实了|已查证).{0,24}(?:招聘|岗位|数据|原文|分片|样本|要求)'
    r'|(?:招聘|岗位|数据|原文|分片|样本|要求).{0,24}(?:查到|查了|查过|已查证)'
    r'|(?:这|两|都|已)查到了|查证结果|市场数据显示')
_UNVERIFIED_MARKET_NOTE = '（此处未展示未经核对的招聘统计或查证结论。）'
_MARKET_CONTEXT = re.compile(r'招聘|岗位|职位|样本|JD|学历|本科|硕士|出现率|占比|技能词|市场', re.I)
_MARKET_GENERALIZATION = re.compile(r'[几数十百千万]+万级.{0,8}(?:招聘|岗位)|(?:岗位|实习|招聘).{0,12}(?:标配|核实到)|(?:招聘|岗位).{0,14}核实到')


def _render_answer_line(line: str, evidence: dict) -> str:
    """模型可选引用，只有后端能输出通过核对的岗位统计。"""
    raw = line.strip()
    if raw.startswith('【已纳入】'):
        return ''
    ref = _JOB_REF.fullmatch(raw)
    if ref:
        return evidence.get(ref[1], _UNVERIFIED_MARKET_NOTE)
    if ('【招聘统计' in raw or _MARKET_GENERALIZATION.search(raw)
            or (_MARKET_CONTEXT.search(raw) and _UNVERIFIED_JOB_TEXT.search(raw))
            or re.match(r'^\s*\|.*\d\s*[%％]', raw)):
        return _UNVERIFIED_MARKET_NOTE
    return line


def _default_short_exercise(user_text: str) -> dict:
    """模型未按三字段输出时的保底练习；只给单一任务，并尊重明显的时长限制。"""
    text = user_text.lower()
    minutes = None
    match = re.search(r'(\d+)\s*(?:分钟|分)', user_text)
    if match:
        minutes = int(match[1])
    else:
        match = re.search(r'(\d+(?:\.\d+)?|一|两|二|三|四|五|六)\s*小时', user_text)
        if match:
            hours = {'一': 1, '两': 2, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6}.get(match[1])
            minutes = int((hours if hours is not None else float(match[1])) * 60)

    if 'prd' in text:
        duration = f'{minutes} 分钟内' if minutes else '一次练习内'
        return {'任务': f'{duration}为一个熟悉功能写一页 PRD，只保留一个核心场景。',
                '产出': '一页文档：目标用户、用户问题、一个核心流程和一个验收条件。',
                '验收': '逐项检查四部分是否都能用一句话说明，且核心流程没有超出一个场景。'}
    if any(word in text for word in ('数据分析', 'excel', 'sql', '数据')):
        duration = f'{minutes} 分钟内' if minutes else '用一次短练习'
        return {'任务': f'{duration}用一份公开 CSV 或现有表格做一次透视汇总，只回答一个业务问题。',
                '产出': '一张汇总表和两条结论；每条结论都注明对应的表格字段或数字。',
                '验收': '别人能根据你的汇总表复算两条结论，且你能说清使用的筛选和分组条件。'}
    if '前端' in text or 'html' in text or 'css' in text:
        return {'任务': '用现有 HTML/CSS 做一个单页信息区块，只完成一个交互或展示目标。',
                '产出': '一个可打开的 HTML 文件，包含页面结构、样式和一条使用说明。',
                '验收': '页面能在浏览器打开，目标内容可见，且你能说明每段代码对应的作用。'}
    return {'任务': '选一个与你目标方向相关的真实小问题，用已有的免费工具完成一次最小练习。',
            '产出': '一份可查看的结果和两条基于结果写出的结论。',
            '验收': '结果可以被重新打开或复核，两条结论都能指向具体产出内容。'}

def _profile_removals(before: dict, after: dict) -> str:
    """仅确认真正由有值变为空的资料，不把用户请求当成已完成。"""
    fields = [('专业', before['major'], after['major']),
              ('目标职业', before['target'], after['target'])]
    for side, label in [('positive', '正向兴趣'), ('negative', '负向兴趣')]:
        fields.append((label, before['interest'][side], after['interest'][side]))
    cleared = '、'.join(label for label, previous, current in fields if previous and current is None)
    return f'\n本次已停止纳入：{cleared}。历史对话原文未删除。\n' if cleared else ''


@app.post("/api/chat")
def chat(req: ChatRequest):
    """v1.6：SSE 流式端点。事件五种：delta / tool / hitl / done / error（管理员 D1 约束 1）。

    断流必发 error（约束 5）；收尾逻辑（标记解析/降级计数/入历史）在 done 前完成。
    v1.13：测评进行中时先走状态机——作答/终止消息不进入模型。
    """
    # v1.28：4000→32000——附件轮 3 个附件（各约 3000 字提取文本）+ 正文轻松超旧上限，
    # 超限返回 bad_request 曾被前端误显示为「服务暂时不可用」（32k 字符 ≈ 16k token，仍在模型上下文内）
    if not req.session_id or len(req.session_id) > 64 or not req.message or len(req.message) > 32000:
        return StreamingResponse(_error_stream("bad_request"), media_type="text/event-stream")

    sess = session.get_or_create(req.session_id)

    # ---------- v1.13 测评状态机：组间零模型参与（后端出题、计分，模型只在结算时解读） ----------
    if (sess.get("quiz") or {}).get("active"):
        m = _QUIZ_ANSWER_RE.search(req.message.strip())
        if m:
            scores = _parse_quiz_answers(m.group(2))
            if scores:
                g1 = m.group(1)
                round_no = _CN_NUM[g1] if g1 in _CN_NUM else int(g1)
                sess["quiz"]["rounds"][round_no] = scores
                session.persist_all()  # v1.34：作答记账后即时落盘——SSE 流中断（断连/代理掐断）不再丢作答
                nxt = round_no + 1
                if nxt <= 6:
                    return _quiz_card_response(req, sess, nxt)   # 直接出下一组卡，不调模型
                return _model_stream_response(req, sess, _quiz_settle(sess))  # 答满 36 题：结算后模型解读
        if "终止测评" in req.message:
            return _model_stream_response(req, sess, _quiz_settle(sess))      # 终止：结算后模型解读

    return _model_stream_response(req, sess, None)


def _model_stream_response(req: ChatRequest, sess: dict, extra_note):
    working = dict(sess, state=copy.deepcopy(sess['state']),
                   _withdrawn=copy.deepcopy(sess.get('_withdrawn', {})))
    explicit = session.explicit_profile_marker(working, req.message)
    if explicit:
        session.parse_marker_into(working, explicit, req.message)
    system = prompt.build_system(working)
    history = session.model_history(working)
    text_only = req.message.split('【附件：', 1)[0]
    scoped_stat = unsupported_job_stat(text_only)
    one_exercise = bool(re.search(r'只(?:要|给|说|提供).{0,8}(?:一个|一项|第一个).{0,8}练习', text_only, re.I))
    one_question = bool(re.search(r'只(?:要|问|给).{0,8}(?:一个|一条).{0,8}问题', text_only))
    confirm_only = bool(re.search(r'只(?:要)?确认|仅确认', text_only))

    # 格式提醒 + 上轮候选清单（hitl 编号映射）+ v1.13 测评结算注入 拼接
    parts = []
    if extra_note:
        parts.append(extra_note)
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
    parts.append(_format_reminder(working["state"]))
    injected_note = "\n\n".join(parts)

    def sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    def stream():
        evidence = {}
        state_before = copy.deepcopy(sess['state'])
        withdrawn_before = copy.deepcopy(sess.get('_withdrawn', {}))
        gen = deepseek.run_turn(system, history, req.message,
                                 injected_note=injected_note, evidence=evidence)
        reply = ""
        pending = ""
        shown = []
        tools_used = []
        short_fields = {}
        questions = []

        def emit(line):
            if session.mentions_withdrawn(working, line):
                return ''
            if scoped_stat or confirm_only:
                return ''
            text = _render_answer_line(line, evidence)
            if one_exercise:
                item = re.fullmatch(r'\s*(?:[-*]\s*)?(任务|产出|验收)[：:]\s*(.{1,160})', text)
                if item:
                    short_fields.setdefault(item[1], item[2])
                return ''
            if one_question:
                question = re.fullmatch(r'[^。！？!?\n]+[？?]', text.strip())
                if question and not questions:
                    questions.append(question[0])
                return ''
            if text and text.strip() == _UNVERIFIED_MARKET_NOTE and shown and shown[-1].strip() == text.strip():
                return ''
            if text or not line.strip():
                shown.append(text + '\n')
                return sse('delta', {'text': shown[-1]})
            return ''

        try:
            while True:
                ev, payload = next(gen)
                if ev == "delta":
                    reply += payload
                    pending += payload
                    lines = pending.split('\n')
                    pending = lines.pop()
                    for line in lines:
                        frame = emit(line)
                        if frame:
                            yield frame
                else:
                    if pending:
                        frame = emit(pending)
                        pending = ''
                        if frame:
                            yield frame
                    if ev == "hitl":
                        if scoped_stat or confirm_only or one_exercise or one_question:
                            if one_question and not questions and payload.get('kind') == 'question':
                                question = re.fullmatch(r'[^。！？!?\n]+[？?]', str(payload.get('question') or '').strip())
                                if question and not session.mentions_withdrawn(working, question[0]):
                                    questions.append(question[0])
                            continue
                        if payload.get("kind") == "quiz":
                            # v1.13：题目后端权威化（忽略模型传的 items），并激活状态机
                            payload["items"] = quiz_round_items(max(1, int(payload.get("round_no", 1) or 1)))
                            sess.setdefault("quiz", {"active": False, "rounds": {}})["active"] = True
                        else:
                            sess["last_hitl"] = payload  # 缓存候选，下轮注入编号映射
                    yield sse(ev, payload)
        except StopIteration as e:
            reply, tools_used = e.value
            if pending:
                frame = emit(pending)
                if frame:
                    yield frame
        except deepseek.ChatUnavailable as e:
            log.warning("chat unavailable: %s", e)
            yield sse("error", {"error": "service_unavailable"})
            return
        except GeneratorExit:
            # v1.8 停止任务：客户端断开（点停止/关页），半截回复剥离标记后入历史，保证轮次成对
            if reply:
                try:
                    session.append_round(sess, req.message, ''.join(shown).strip() or "（已停止）", state_before, withdrawn_before)
                    session.persist_all()  # v1.23 组合2：断开半截轮也要落盘
                except Exception:
                    pass
            raise
        except Exception as e:  # 断流/未知异常必发 error，不卡死（约束 5）
            log.warning("chat stream error: %s", type(e).__name__)
            yield sse("error", {"error": "service_unavailable"})
            return

        sess['state'] = working['state']
        sess['_withdrawn'] = working['_withdrawn']
        _, marker_ok = session.parse_marker_into(sess, reply, req.message)
        if not marker_ok:
            # 模型漏写/写错位置时补一次只输出标记的调用，避免状态丢失
            try:
                mline = deepseek.complete_marker(system, history, req.message,
                                                 injected_note, reply)
                _, marker_ok = session.parse_marker_into(sess, mline, req.message)
            except Exception as e:
                log.warning("marker complete failed: %s", type(e).__name__)
        removed = _profile_removals(state_before, sess['state'])
        short_reply = ''
        if scoped_stat:
            short_reply = '当前知识库没有剪辑实习岗位子集的统计，无法给出这个比例；运营·内容方向的数据不能替代。'
        elif confirm_only:
            short_reply = '已更新本次参考信息。' if state_before != sess['state'] else '本轮参考信息没有变动。'
        elif one_exercise:
            if not all(key in short_fields for key in ('任务', '产出', '验收')):
                short_fields = _default_short_exercise(text_only)
            short_reply = '\n'.join(f'{key}：{short_fields[key]}' for key in ('任务', '产出', '验收'))
        elif one_question:
            short_reply = questions[0] if questions else '你最想先弄清楚哪一点？'
        if short_reply:
            shown.append(short_reply + '\n')
        if short_reply:
            yield sse('delta', {'text': short_reply + '\n'})
        if removed:
            shown.append(removed)
        session.append_round(sess, req.message, ''.join(shown).rstrip(), state_before, withdrawn_before)
        session.persist_all()  # v1.23 组合2：每轮收尾落盘（原子写）

        if removed:
            yield sse('delta', {'text': removed})
        state = session.view_state(req.session_id) or {}
        if not marker_ok:
            state["marker_ok"] = False
        yield sse("done", {"state": state, "tools_used": tools_used})

    return StreamingResponse(_heartbeat_wrap(stream()), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _error_stream(code: str):
    yield f"event: error\ndata: {json.dumps({'error': code}, ensure_ascii=False)}\n\n"


# ---------- v1.13 测评状态机辅助 ----------
import re as _re  # noqa: E402
from kb import QUIZ_TYPES, quiz_round_items  # noqa: E402

_QUIZ_ANSWER_RE = _re.compile(r"测评第([1-6一二三四五六])组(?:作答|答题)[：:]\s*(.+)$")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6}
# v1.34：match→search（容许前后自由文本）、全/半角冒号、作答/答题、中文组号——手打变体不再漏拦进模型轮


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
            session.persist_all()  # v1.23 组合2：托管动作也落盘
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
    session.persist_all()  # v1.23 组合2：重置即落盘（磁盘上同步移除该会话）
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
    session.persist_all()  # v1.23 组合2：回退后落盘（重启不复活已回退轮次）
    state = session.view_state(req.session_id) or {}
    return {"ok": True, "user_text": user_text, "state": state}


# ---------- v1.30 档案复活（F2 记忆）：本地历史一次性回传重建服务端会话（管理员 15:26 授权推翻 v4 D3/D6 的「404 仅回看」拍板） ----------


@app.post("/api/restore")
def restore(req: RestoreRequest):
    """死会话复活：前端把本地档案原文回传，服务端重建会话上下文后可继续聊。

    与被否的 A 路线（逐轮回传历史）不同：这是一次性有界恢复（≤最近 24 轮、
    每条≤4000 字），不随常规轮次发生。四项画像不回传——下一轮【已纳入】
    标记机制会从对话内容自动重建状态。
    """
    if not req.session_id or len(req.session_id) > 64:
        return {"ok": False, "error": "bad_request"}
    existing = session.get(req.session_id)
    if existing and existing.get("history"):
        return {"ok": False, "error": "exists"}  # 服务器已有该会话数据：走常规续聊，不覆盖
    import copy as _copy  # noqa: E402
    msgs = []
    for m in (req.messages or [])[:600]:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = str(m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            msgs.append({"role": role, "content": content[:4000]})
    if not msgs:
        return {"ok": False, "error": "empty"}
    msgs = msgs[-(session.MAX_ROUNDS * 2):]  # 与滑动窗口同口径：只回建最近 24 轮
    sess = session.get_or_create(req.session_id)
    sess["history"] = msgs
    sess["snapshots"] = [_copy.deepcopy(sess["state"]) for _ in range(len(msgs) // 2)]
    session.persist_all()  # 复活结果立即落盘：重启不丢
    return {"ok": True, "turns": len(msgs) // 2, "state": session.view_state(req.session_id) or {}}


# ---------- v1.47 对话反馈（POST /api/feedback；upsert 落盘 data/feedback.json；不开放 GET——学生评论不公开暴露，运营侧直接看文件） ----------

import threading as _fb_threading  # noqa: E402
import time as _fb_time  # noqa: E402

_FB_RATINGS = {"helpful", "direction_mismatch", "skill_misjudge", "evidence_gap",
               "inaccurate", "data_mismatch", "none"}  # none=撤回（删除该条）
_FB_MAX = 5000  # 爆盘保护：先进先出（竞赛量级远达不到，防御性上限）
_FB_LOCK = _fb_threading.Lock()
_FB_ITEMS: list = []
_FB_DATA_DIR = os.environ.get("COMPASS_DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data")
_FB_PATH = os.path.join(_FB_DATA_DIR, "feedback.json")


class FeedbackRequest(BaseModel):
    session_id: str
    round: int = -1
    rating: str = ""
    reasons: list = []
    comment: str = ""
    context: dict = {}


def _fb_persist(snapshot: list):
    """原子写（对齐 session.persist_all 模式：先 .tmp 再 os.replace，防写一半留坏文件）。"""
    os.makedirs(_FB_DATA_DIR, exist_ok=True)
    tmp = _FB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "items": snapshot}, f, ensure_ascii=False)
    os.replace(tmp, _FB_PATH)


@app.on_event("startup")
def _fb_load():
    """启动读回反馈；坏文件改名 .corrupt-<时间戳> 留证、空启动不挂服务（同 sessions.json 容错口径）。"""
    if not os.path.exists(_FB_PATH):
        return
    try:
        with open(_FB_PATH, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            with _FB_LOCK:
                _FB_ITEMS[:] = [i for i in payload["items"] if isinstance(i, dict)][-_FB_MAX:]
    except Exception:
        backup = _FB_PATH + ".corrupt-" + _fb_time.strftime("%Y%m%d-%H%M%S")
        try:
            os.replace(_FB_PATH, backup)
        except Exception:
            pass


@app.post("/api/feedback")
def feedback(req: FeedbackRequest):
    """v1.47：单条回答的反馈。upsert：同 (session_id, round) 后提交覆盖先提交，rating="none" 撤回删除。

    与会话生命周期解耦：rewind 回退删除轮次时反馈记录保留（不级联删，孤儿记录利于统计）。
    """
    if not req.session_id or len(req.session_id) > 64 or req.round < 0:
        return {"ok": False, "error": "bad_request"}
    if req.rating not in _FB_RATINGS:
        return {"ok": False, "error": "bad_rating"}
    reasons = [str(r)[:40] for r in (req.reasons or [])][:6]
    comment = (req.comment or "")[:500]
    if len(req.comment or "") > 500:
        return {"ok": False, "error": "too_long"}
    ctx_raw = req.context or {}
    ctx = {"directions": [str(d)[:40] for d in (ctx_raw.get("directions") or [])][:8],
           "is_rec": bool(ctx_raw.get("is_rec"))}
    with _FB_LOCK:
        key = (req.session_id, req.round)
        keep = [i for i in _FB_ITEMS if (i.get("session_id"), i.get("round")) != key]
        if req.rating != "none":
            keep.append({"session_id": req.session_id, "round": req.round, "rating": req.rating,
                         "reasons": reasons, "comment": comment, "context": ctx,
                         "created_at": int(_fb_time.time())})
            keep = keep[-_FB_MAX:]
        _FB_ITEMS[:] = keep
        snapshot = list(_FB_ITEMS)
    _fb_persist(snapshot)
    return {"ok": True}


# ---------- 调试接口（spec §5 v1.4：curl 验证工具层）----------


@app.post("/api/tool")
def tool(req: ToolRequest):
    if not os.getenv("ENABLE_DEBUG_TOOL"):
        raise HTTPException(status_code=404, detail="not_found")
    result, _hitl = dispatch_tool(req.name, json.dumps(req.arguments, ensure_ascii=False))
    return {"result": result}


# ---------- v1.23 组合2：启动时恢复落盘会话（追加第二个 startup 事件，不动旧函数） ----------


@app.on_event("startup")
def _restore_sessions():
    n = session.load_all()
    if n >= 0:
        log.info("compass sessions restored from disk: %s", n)
    else:
        log.warning("compass sessions file corrupted -> renamed .corrupt-*, starting empty")


# ---------- v1.23 F1 附件上传（P0 文本类白名单；识图 P1 见需求文档 v4 §2.4 降级线） ----------

import io as _io  # noqa: E402
import base64 as _base64  # noqa: E402
import hashlib as _hashlib  # noqa: E402
import html as _html  # noqa: E402
import zipfile as _zipfile  # noqa: E402
from urllib.parse import unquote as _unquote  # noqa: E402
from fastapi import Request as _Request  # noqa: E402

_UPLOAD_MAX_BYTES = 2 * 1024 * 1024
_UPLOAD_MAX_CHARS = 3000
_UPLOAD_EXT_KIND = {".txt": "text", ".md": "text", ".csv": "text", ".pdf": "pdf", ".docx": "docx",
                   ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".gif": "image"}
_IMG_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}

try:
    from pypdf import PdfReader as _PdfReader  # noqa: E402
    _PDF_OK = True
except Exception:  # 轮子未装不影响启动：pdf 上传报明确错误即可
    _PDF_OK = False


def _upload_sanitize_name(raw: str) -> str:
    name = (raw or "").replace("\\", "/").split("/")[-1].strip()
    return name[:80] or "unnamed"


def _upload_decode_text(data: bytes) -> str:
    for enc in ("utf-8", "gbk"):  # 学生本地 txt 常见 GBK 编码，优先严格尝试再回退
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _upload_extract_docx(data: bytes) -> str:
    """纯内存解析（stdlib zipfile+XML，零新增依赖、不落盘）。

    说明：v4 原拟 docx2txt，但 docx2txt.process 需要文件路径→要写临时文件，
    违反 v4 自身「内存解析不落盘」；stdlib 方案同时满足两条，偏差已记录 spec。
    """
    with _zipfile.ZipFile(_io.BytesIO(data)) as z:
        xml = z.read("word/document.xml").decode("utf-8", "ignore")
    xml = xml.replace("</w:p>", "\n")
    text = _re.sub(r"<[^>]+>", "", xml)
    return _html.unescape(text)


def _upload_extract_pdf(data: bytes) -> str:
    if not _PDF_OK:
        raise RuntimeError("pypdf_not_installed")
    reader = _PdfReader(_io.BytesIO(data))
    parts = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n".join(parts)


# ---------- v1.29 扫描件 PDF 兜底：文字层为空 → 抽内嵌页面图片 → 复用视觉接口转写 ----------

_SCAN_MAX_IMAGES = 4       # 单份 PDF 最多转写的页面图片数（控成本：约 4×0.001 元）
_SCAN_MIN_BYTES = 10 * 1024  # 跳过 logo/装饰小图，扫描页通常是几百 KB 的整页 JPEG


class _ScanUnavailable(Exception):
    """扫描件兜底时视觉接口不可用（区别于 no_text，前端提示用户可截图后按图片上传）。"""


def _upload_page_jpegs(page):
    """免 Pillow 直取页面 XObject 里的 DCTDecode JPEG 原始字节（扫描件主流编码）。

    走 pypdf 低层 Resources/XObject 字典（page.images 属性依赖 Pillow，生产 venv 无 Pillow
    会 ImportError——实测验证）；非 JPEG 编码（CCITT/Flate-PNG）跳过，视觉接口只收 JPEG。
    """
    try:
        res = page.get("/Resources") or {}
        xobj = res.get_object().get("/XObject")
        if not xobj:
            return []
        xobj = xobj.get_object()
        out = []
        for name in xobj:
            try:
                obj = xobj[name].get_object()
                if obj.get("/Subtype") != "/Image" or obj.get("/Filter") not in ("/DCTDecode", ["/DCTDecode"]):
                    continue
                stream = obj.get_data()  # DCTDecode 流原样即 JPEG 文件字节
                if stream:
                    out.append(stream)
            except Exception:
                continue
        return out
    except Exception:
        return []


def _upload_pdf_scan_fallback(reader) -> str:
    """逐页抽内嵌 JPEG（免 Pillow），调视觉转写。

    已转写成功的页保留部分结果；中途视觉接口故障：有部分结果就用部分，全无则抛 _ScanUnavailable。
    """
    seen = set()
    texts = []
    for page in reader.pages:
        if len(texts) >= _SCAN_MAX_IMAGES:
            break
        for data in _upload_page_jpegs(page):
            if len(texts) >= _SCAN_MAX_IMAGES:
                break
            if not data or len(data) < _SCAN_MIN_BYTES:
                continue
            key = _hashlib.md5(data).hexdigest()
            if key in seen:  # 扫描仪常跨页复用同一张图，去重防空转
                continue
            seen.add(key)
            try:
                texts.append(deepseek.describe_image(_base64.b64encode(data).decode("ascii"), "image/jpeg"))
            except deepseek.ChatUnavailable:
                if texts:
                    break  # 已有部分转写：用部分结果
                raise
    return "\n\n".join(t for t in texts if t and t.strip())


def _upload_extract_pdf_smart(data: bytes) -> str:
    """文字层优先；提不到字（扫描件）走内嵌图片视觉转写兜底。"""
    text = _upload_extract_pdf(data)
    if text and text.strip():
        return text
    try:
        reader = _PdfReader(_io.BytesIO(data))
    except Exception:
        return text  # 兜底阶段也打不开：上层按 parse_failed 报
    try:
        scanned = _upload_pdf_scan_fallback(reader)
    except deepseek.ChatUnavailable:
        raise _ScanUnavailable() from None
    return scanned if scanned.strip() else text


@app.post("/api/upload")
async def upload_file(request: _Request):
    """v1.25 F1：原始字节上传，X-Filename 头携带文件名（免 python-multipart 新增依赖）。

    白名单 + 2MB 上限 + 纯内存解析不落盘；文本类返回提取文本、图片经 DeepSeek 视觉接口
    转为中文描述（v1.25 P1 提前落地：管理员要求粘贴图片可用）；均约 3000 字截断。
    """
    name = _upload_sanitize_name(_unquote(request.headers.get("x-filename", "")))  # 前端按 encodeURIComponent 发送
    kind = _UPLOAD_EXT_KIND.get(os.path.splitext(name)[1].lower())
    if not kind:
        return {"ok": False, "error": "unsupported_type"}
    data = await request.body()
    if not data:
        return {"ok": False, "error": "empty_file"}
    if len(data) > _UPLOAD_MAX_BYTES:
        return {"ok": False, "error": "too_large"}
    try:
        if kind == "text":
            text = _upload_decode_text(data)
        elif kind == "image":
            ext = os.path.splitext(name)[1].lower()
            text = deepseek.describe_image(_base64.b64encode(data).decode("ascii"),
                                            _IMG_MIME.get(ext) or "image/png")
        elif kind == "pdf":
            text = _upload_extract_pdf_smart(data)
        else:
            text = _upload_extract_docx(data)
    except deepseek.ChatUnavailable:
        log.warning("vision describe failed")
        return {"ok": False, "error": "vision_unavailable"}
    except _ScanUnavailable:
        log.warning("pdf scan fallback vision unavailable")
        return {"ok": False, "error": "scan_unavailable",
                "hint": "这是没有文字层的扫描件 PDF，识别服务暂不可用；可把页面截图后按图片上传"}
    except RuntimeError:
        if kind == "pdf":
            return {"ok": False, "error": "pdf_unavailable"}
        log.warning("vision key/auth failed")
        return {"ok": False, "error": "vision_unavailable"}
    except Exception:
        return {"ok": False, "error": "parse_failed"}
    if not text or not text.strip():
        hint = ("PDF 没有文字层（扫描件），也没抽到可识别的页面图；可把页面截图后按图片上传"
                if kind == "pdf" else "可能是扫描图片型文件，提取不到文字")
        return {"ok": False, "error": "no_text", "hint": hint}
    truncated = False
    if len(text) > _UPLOAD_MAX_CHARS:
        text = text[:_UPLOAD_MAX_CHARS] + "\n…（原文过长，已截断）"
        truncated = True
    return {"ok": True, "filename": name, "kind": kind, "size": len(data),
            "text": text, "truncated": truncated}


# ---------- v1.48 报告拼装接口 ----------

import report as _report_mod  # noqa: E402
from datetime import datetime as _datetime  # noqa: E402


@app.get("/api/report")
def get_report(sid: str = None):
    """返回职业定位报告 JSON。若 sid 缺失或无会话 → 404。"""
    if not sid:
        raise HTTPException(status_code=400, detail="missing session_id")
    
    try:
        report_data = _report_mod.build_report(sid)
        if "error" in report_data:
            raise HTTPException(status_code=404, detail=report_data["error"])
        
        report_data["generated_at"] = _datetime.utcnow().isoformat() + "Z"
        return report_data
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        log.exception("report build error for %s: %s", sid, e)
        raise HTTPException(status_code=500, detail="internal_error")


# ---------- 同源静态托管（节点③：必须挂在所有 /api/* 路由定义之后，否则接口全 404）----------
from fastapi.staticfiles import StaticFiles  # noqa: E402

_FRONTEND = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend"))
app.mount("/", StaticFiles(directory=_FRONTEND, html=True), name="frontend")


# ---------- v1.19 流式心跳保活（预防性加固：静默窗口防代理/网关空闲超时掐断） ----------

import queue as _queue  # noqa: E402
import threading as _threading  # noqa: E402

_HEARTBEAT_SEC = float(os.environ.get("COMPASS_HEARTBEAT_SEC", "15") or 0)
_HEARTBEAT_FRAME = ": ping\n\n"  # SSE 标准注释行：现有前端解析器 ev=data 均空、无匹配分支，零改动兼容


def _heartbeat_wrap(src_gen, interval: float = None):
    """v1.19：把同步 SSE 生成器包成带心跳的生成器（追加式，旧 stream() 逻辑一字不改）。

    - src_gen 交 worker 线程迭代，帧经无界队列转发；主泵 queue.get(timeout=interval)
      超时（静默窗口：首字延迟/工具轮间隙/marker 补全）即 yield 心跳注释行。
    - 客户端断开（GeneratorExit）：置 abort 标志，worker 在下一个安全迭代点
      close src_gen——旧 stream() 的 GeneratorExit 分支（半截回复入历史）在
      worker 线程内原样执行，入历史逻辑仍单点无双写。
    - interval<=0 时退化为直接透传（COMPASS_HEARTBEAT_SEC=0 可整体关闭）。
    """
    if interval is None:
        interval = _HEARTBEAT_SEC
    if interval <= 0:
        yield from src_gen
        return

    q = _queue.Queue()
    _done = object()
    abort = _threading.Event()

    def _worker():
        try:
            for frame in src_gen:
                if abort.is_set():
                    break
                q.put(frame)
        finally:
            if abort.is_set():  # 客户端已断开：close 触发旧生成器 GeneratorExit 分支（半截入历史）
                try:
                    src_gen.close()
                except Exception:
                    pass
            q.put(_done)  # 主泵不悬等

    _threading.Thread(target=_worker, daemon=True).start()
    try:
        while True:
            try:
                item = q.get(timeout=interval)
            except _queue.Empty:
                yield _HEARTBEAT_FRAME
                continue
            if item is _done:
                return
            yield item
    finally:
        abort.set()  # 主泵被 close（断开/停止）或正常 return：通知 worker 收尾

# -*- coding: utf-8 -*-
"""职途罗盘 · FastAPI 入口（spec §5 API 规格）

正式接口：POST /api/chat、GET /api/session/{id}、POST /api/reset
调试接口：POST /api/tool —— 直接调用工具层，供 curl 验证（不依赖 DeepSeek 调用）。
启动行为：startup 时校验 DEEPSEEK_API_KEY，缺失即报错退出（fail fast，无兜底）。
"""
import json
import logging
import os

from fastapi import FastAPI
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


@app.post("/api/chat", response_model=ChatResponse)
def chat(req: ChatRequest):
    if not req.session_id or len(req.session_id) > 64:
        return ChatResponse(reply="", state={}, tools_used=[], error="bad_request")
    if len(req.message) > 4000:
        return ChatResponse(reply="", state={}, tools_used=[], error="message_too_long")

    sess = session.get_or_create(req.session_id)
    system = prompt.build_system(sess)

    # 管理员指令（节点②复测裁决 1）：每轮临时注入格式提醒，与降级注入拼接，不进 history，零新增持久字段
    reminder = _format_reminder(sess["state"])
    pending = sess.pop("pending_injection", None)
    injected_note = "\n\n".join([p for p in (pending, reminder) if p])
    try:
        reply, tools_used = deepseek.chat_with_tools(
            system, sess["history"], req.message, injected_note=injected_note)
    except deepseek.ChatUnavailable as e:
        log.warning("chat unavailable: %s", e)
        return ChatResponse(reply="", state=session.view_state(req.session_id) or {},
                            tools_used=[], error="service_unavailable")

    body, marker_ok = session.parse_marker_into(sess, reply)
    session.append_round(sess, req.message, body)

    # §5.5 降级计数：实体轮且未调工具 → +1；调了或非实体轮 → 清零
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
                        body += "\n\n（本次未检索到知识库，结论仅供参考，请补充信息）"
                        sess["injected_once"] = False
                    else:
                        sess["injected_once"] = True
    else:
        sess["no_tool_streak"] = 0

    state = session.view_state(req.session_id)
    if state is not None and not marker_ok:
        state["marker_ok"] = False  # 前端据此隐藏状态条（不显示旧值）
    return ChatResponse(reply=body, state=state or {}, tools_used=tools_used)


@app.get("/api/session/{sid}")
def get_session(sid: str):
    state = session.view_state(sid)
    if state is None:
        return {"error": "not_found"}
    return {"state": state}


@app.post("/api/reset")
def reset(req: ResetRequest):
    session.reset(req.session_id)
    return {"ok": True}


# ---------- 调试接口（spec §5 v1.4：curl 验证工具层）----------


@app.post("/api/tool")
def tool(req: ToolRequest):
    result = dispatch_tool(req.name, json.dumps(req.arguments, ensure_ascii=False))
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

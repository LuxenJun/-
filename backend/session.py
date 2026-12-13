# -*- coding: utf-8 -*-
"""职途罗盘 · 会话管理（spec §5.4：进程内 dict + 12 轮滑动窗口 + 状态标记）"""
import re
import threading
import uuid

_SESSIONS: dict = {}
_LOCK = threading.Lock()

MAX_ROUNDS = 12  # 一问一答为 1 轮

_MARKER_RE = re.compile(r"【已纳入】(.+)")


def _new_session() -> dict:
    return {
        "state": {
            "major": None,
            "interest": {"positive": None, "negative": None},
            "target": None,
            "assessment": {"done": False, "answered": 0, "types": None},
        },
        "history": [],            # [{"role": "user"|"assistant", "content": str}]
        "no_tool_streak": 0,      # §5.5 降级计数（内部字段，不对外展示）
        "injected_once": False,   # §5.5 第一级降级是否已注入过
        "pending_injection": None,  # 待注入下一轮上下文的分片摘要（system 消息）
    }


def exists(session_id: str) -> bool:
    with _LOCK:
        return session_id in _SESSIONS


def create() -> str:
    sid = str(uuid.uuid4())
    with _LOCK:
        _SESSIONS[sid] = _new_session()
    return sid


def get_or_create(session_id: str):
    with _LOCK:
        if session_id not in _SESSIONS:
            _SESSIONS[session_id] = _new_session()
        return _SESSIONS[session_id]


def reset(session_id: str) -> bool:
    with _LOCK:
        return _SESSIONS.pop(session_id, None) is not None


def view_state(session_id: str):
    """GET /api/session/{id} 展示层：只返回对外字段。"""
    with _LOCK:
        s = _SESSIONS.get(session_id)
        return dict(s["state"]) if s else None


def append_round(session: dict, user_text: str, reply_text: str):
    """追加一问一答并维持 12 轮滑动窗口。"""
    session["history"].append({"role": "user", "content": user_text})
    session["history"].append({"role": "assistant", "content": reply_text})
    while len(session["history"]) > MAX_ROUNDS * 2:
        session["history"] = session["history"][2:]


def parse_marker_into(session: dict, reply: str):
    """解析模型回复末尾【已纳入】标记行并写入 session['state']；返回剥离后的正文。

    解析失败时 State 保持原值不动（前端将隐藏状态条，不显示旧值——由 /api/session
    响应中的 marker_ok 字段控制）。
    """
    lines = reply.rstrip().splitlines()
    if not lines:
        return reply, False
    m = _MARKER_RE.search(lines[-1])
    if not m:
        return reply, False
    body = "\n".join(lines[:-1]).rstrip()
    state = session["state"]
    ok = False
    for pair in m.group(1).split("；"):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        k, v = k.strip(), v.strip()
        if v in ("", "null", "无", "未做"):
            continue
        ok = True
        if k == "专业":
            state["major"] = v
        elif k.startswith("兴趣"):
            val = v.split(":", 1)[-1] if ":" in v else v
            if "负" in k:
                state["interest"]["negative"] = val
            else:
                state["interest"]["positive"] = val
        elif k == "目标":
            state["target"] = v
        elif k == "测评":
            state["assessment"] = {"done": True, "answered": 0, "types": v}
    return body, ok

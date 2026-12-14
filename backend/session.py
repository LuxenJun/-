# -*- coding: utf-8 -*-
"""职途罗盘 · 会话管理（spec §5.4：进程内 dict + 12 轮滑动窗口 + 状态标记；v1.8 快照与回退）"""
import copy
import re
import threading
import uuid

_SESSIONS: dict = {}
_LOCK = threading.Lock()

MAX_ROUNDS = 12  # 一问一答为 1 轮

_MARKER_RE = re.compile(r"【已纳入】(.+)")
_MARKER_LINE_RE = re.compile(r"(?:<span[^>]*>\s*)?【已纳入】(.*)$")

# 兴趣复合值解析辅助（管理员指令 · 节点② P3 修复）
_INTEREST_EMPTY = ("", "null", "无", "未做")


def _clean_interest(s: str) -> str:
    """剥掉前导冒号与「正向:」「负向:」前缀（含全角变体）。"""
    s = s.strip().lstrip(":：").strip()
    for pref in ("正向:", "正向：", "负向:", "负向："):
        if s.startswith(pref):
            return s[len(pref):].strip()
    return s


def _set_interest(state: dict, side: str, raw: str):
    """空值（空串/null/无/未做）不入库，保留旧值。"""
    val = _clean_interest(raw)
    if val not in _INTEREST_EMPTY:
        state["interest"][side] = val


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
        "snapshots": [],          # v1.8 回退：第 k 条用户消息发出前的 state 深拷贝
        "quiz": {"active": False, "rounds": {}},  # v1.13 测评状态机：active + 各组作分（None=未满组作废）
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


def get(session_id: str):
    """取会话，不存在返回 None（不创建）。"""
    with _LOCK:
        return _SESSIONS.get(session_id)


def reset(session_id: str) -> bool:
    with _LOCK:
        return _SESSIONS.pop(session_id, None) is not None


def view_state(session_id: str):
    """GET /api/session/{id} 展示层：只返回对外字段。"""
    with _LOCK:
        s = _SESSIONS.get(session_id)
        if not s:
            return None
        st = dict(s["state"])
        if s.get("marker_ok") is False:
            st["marker_ok"] = False
        return st


def append_round(session: dict, user_text: str, reply_text: str):
    """追加一问一答并维持 12 轮滑动窗口；v1.8：发出前存 state 快照（回退用）。"""
    session["snapshots"].append(copy.deepcopy(session["state"]))
    session["history"].append({"role": "user", "content": user_text})
    session["history"].append({"role": "assistant", "content": reply_text})
    while len(session["history"]) > MAX_ROUNDS * 2:
        session["history"] = session["history"][2:]
        session["snapshots"] = session["snapshots"][1:]


def rewind(session: dict, to_index: int):
    """v1.8 回退：删掉第 to_index（0 基）条用户消息及其后全部轮次，恢复对应快照。

    返回被删除的该条用户消息原文（预填输入框用）；越界返回 None。
    v1.13：回退同时重置测评状态机（回到该轮前的答题状态）。
    """
    total = len(session["history"]) // 2
    if to_index < 0 or to_index >= total:
        return None
    user_text = session["history"][to_index * 2]["content"]
    session["history"] = session["history"][:to_index * 2]
    if to_index < len(session["snapshots"]):
        session["state"] = copy.deepcopy(session["snapshots"][to_index])
    session["snapshots"] = session["snapshots"][:to_index]
    session["quiz"] = {"active": False, "rounds": {}}
    session["no_tool_streak"] = 0
    session["injected_once"] = False
    session["pending_injection"] = None
    return user_text


def parse_marker_into(session: dict, reply: str):
    """解析模型回复末尾【已纳入】标记行并写入 session['state']；返回剥离后的正文。

    解析失败时 State 保持原值不动（前端将隐藏状态条，不显示旧值——由 /api/session
    响应中的 marker_ok 字段控制）。
    """
    lines = reply.rstrip().splitlines()
    if not lines:
        session["marker_ok"] = False
        return reply, False
    # 标记可能在文本任意位置（多轮工具调用时模型会在工具前写一次）：取最后一次出现，兼容 <span> 包装
    idx = None
    for i in range(len(lines) - 1, -1, -1):
        if "【已纳入】" in lines[i] and "=" in lines[i]:
            idx = i
            break
    if idx is None:
        session["marker_ok"] = False
        return reply, False
    m = _MARKER_LINE_RE.search(lines[idx])
    if m is None:
        session["marker_ok"] = False
        return reply, False
    payload = re.sub(r"</span>\s*$", "", m.group(1))
    new_lines = list(lines)
    cleaned = lines[idx][:m.start()].rstrip()
    if cleaned:
        new_lines[idx] = cleaned  # 标记与同句正文同行时保留前文
    else:
        del new_lines[idx]
    body = "\n".join(new_lines).rstrip()  # 剥离标记，其余保留；末尾多余空行去掉
    state = session["state"]
    ok = True  # 标记行存在即合规（寒暄轮全 null 也为合法标记，state 不变）
    for pair in payload.split("；"):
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
            v = v.replace("／", "/")  # 全角斜杠归一（管理员指令）
            if "负" in k:
                _set_interest(state, "negative", v)
            elif "/负向" in v:
                pos_raw, _, neg_raw = v.partition("/负向")
                _set_interest(state, "positive", pos_raw)
                _set_interest(state, "negative", neg_raw)
            else:
                _set_interest(state, "positive", v)
        elif k == "目标":
            state["target"] = v
        elif k == "测评":
            prev = state.get("assessment") or {}
            if prev.get("done") and prev.get("answered"):
                continue  # 后端已结算：保留 answered 与规范 types，不被模型标记覆盖
            state["assessment"] = {"done": True, "answered": prev.get("answered", 0), "types": v}
    session["marker_ok"] = ok
    return body, ok

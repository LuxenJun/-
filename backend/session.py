# -*- coding: utf-8 -*-
"""职途罗盘 · 会话管理（spec §5.4：进程内 dict + 24 轮滑动窗口 + 状态标记；v1.8 快照与回退）"""
import copy
import re
import threading
import uuid

_SESSIONS: dict = {}
_LOCK = threading.Lock()

MAX_ROUNDS = 24  # 一问一答为 1 轮（v1.21：12→24，管理员拍板 2026-12-17）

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
    if val == "clear":
        state["interest"][side] = None
    elif val not in _INTEREST_EMPTY:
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


def append_round(session: dict, user_text: str, reply_text: str, state_before=None, withdrawn_before=None):
    """追加一问一答并维持 24 轮滑动窗口；v1.8：发出前存 state 快照（回退用）。"""
    snapshot = copy.deepcopy(session["state"] if state_before is None else state_before)
    snapshot['_withdrawn'] = copy.deepcopy(session.get('_withdrawn', {}) if withdrawn_before is None else withdrawn_before)
    session["snapshots"].append(snapshot)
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
        session['_withdrawn'] = session['state'].pop('_withdrawn', {})
    session["snapshots"] = session["snapshots"][:to_index]
    session["quiz"] = {"active": False, "rounds": {}}
    session["no_tool_streak"] = 0
    session["injected_once"] = False
    session["pending_injection"] = None
    return user_text


def _profile_values(state):
    return {'major': state['major'], 'target': state['target'], **state['interest']}


def _contains_fact(text, fact):
    normalize = lambda value: re.sub(r'[\W_]+', '', value).casefold()
    needle = normalize(fact)
    return bool(needle) and needle in normalize(text)


def model_history(session):
    """保留历史结构，但遮蔽已撤回事实，避免整轮比较结论一起丢失。

    撤回某个兴趣或经历后，原轮次中可能还包含有价值的比较维度、市场依据和
    待验证项。整轮删除会让下一轮误以为从未分析过；只遮蔽具体事实，模型仍能
    看到上下文，同时由提示词要求它对依赖已撤回事实的结论重新计算。
    """
    facts = sorted(
        {str(fact).strip() for values in session.get('_withdrawn', {}).values() for fact in values
         if str(fact).strip()},
        key=len,
        reverse=True,
    )
    if not facts:
        return list(session['history'])

    def redact(value):
        result = str(value)
        for fact in facts:
            result = result.replace(fact, '【已撤回信息】')
        return result

    return [dict(msg, content=redact(msg.get('content', ''))) for msg in session['history']]


def mentions_withdrawn(session, text):
    return any(_contains_fact(text, fact) for values in session.get('_withdrawn', {}).values() for fact in values)


def restore_requested(text):
    return bool(re.search(r'(?:重新|恢复|再次)(?:纳入|参考|使用)', text)
                and not re.search(r'不要|不用|别再|不再|撤回|清空|删除', text))


def explicit_profile_marker(session, text):
    """仅处理明确的撤回/恢复措辞；不从模型正文推断用户决定。"""
    values = _profile_values(session['state'])
    labels = {'major': '专业', 'target': '目标', 'positive': '兴趣正向', 'negative': '兴趣负向'}
    fields = []
    for field, old in values.items():
        if restore_requested(text):
            items = [fact for fact in session.get('_withdrawn', {}).get(field, [])
                     if _contains_fact(text, fact)]
            if items:
                fields.append(f'{labels[field]}=' + '、'.join(dict.fromkeys(([old] if old else []) + items)))
        elif old and re.search(r'不要再参考|别再参考|不再纳入|不要纳入|撤回|去掉|清空', text):
            clauses = re.split(r'[，。；,;\n]', text)
            active = [c for c in clauses if re.search(r'不要再参考|别再参考|不再纳入|不要纳入|撤回|去掉|清空', c)]
            parts = re.split(r'[、，,；;]', old)
            remaining = [part for part in parts if not any(_contains_fact(c, part) for c in active)]
            if len(remaining) != len(parts):
                fields.append(f'{labels[field]}=' + ('、'.join(remaining) or 'clear'))
    return '【已纳入】' + '；'.join(fields) if fields else ''


def parse_marker_into(session: dict, reply: str, user_text=''):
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
    before = _profile_values(state)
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
            state["major"] = None if v == "clear" else v
        elif k.startswith("兴趣"):
            v = v.replace("／", "/")  # 全角斜杠归一（管理员指令）
            if k == "兴趣" and v == "clear":
                state["interest"].update(positive=None, negative=None)
            elif "负" in k:
                _set_interest(state, "negative", v)
            elif "/负向" in v:
                pos_raw, _, neg_raw = v.partition("/负向")
                _set_interest(state, "positive", pos_raw)
                _set_interest(state, "negative", neg_raw)
            else:
                _set_interest(state, "positive", v)
        elif k == "目标":
            state["target"] = None if v == "clear" else v
        elif k == "测评":
            if v == "clear" or (session.get("quiz") or {}).get("active"):
                continue  # v1.34：测评进行中——assessment 由状态机托管，模型标记「测评=已做…」不得覆盖（防已做污染把状态锁死）
            prev = state.get("assessment") or {}
            if prev.get("done") and prev.get("answered"):
                continue  # 后端已结算：保留 answered 与规范 types，不被模型标记覆盖
            state["assessment"] = {"done": True, "answered": prev.get("answered", 0), "types": v}
    withdrawn = session.setdefault('_withdrawn', {})
    def store(field, value):
        owner = state['interest'] if field in ('positive', 'negative') else state
        owner[field] = value
    for field, current in _profile_values(state).items():
        old = before[field]
        blocked = withdrawn.setdefault(field, [])
        if current and any(_contains_fact(current, fact) for fact in blocked):
            # 重新纳入必须来自本轮明确恢复，而不是模型复述历史。
            restore = restore_requested(user_text)
            if not restore or not all(_contains_fact(user_text, fact) for fact in blocked if _contains_fact(current, fact)):
                store(field, old)
                continue
            blocked[:] = [fact for fact in blocked if not _contains_fact(current, fact)]
        if old and old != current and (current is None or re.search(r'不要|不用|别再|不再|撤回|清空|删除|去掉', user_text)):
            for fact in re.split(r'[、，,；;]', old):
                fact = fact.strip()
                if fact and not _contains_fact(current or '', fact) and fact not in blocked:
                    blocked.append(fact)
    session["marker_ok"] = ok
    return body, ok


# ---------- v1.23 组合 2：会话落盘（跨重启续聊；磁盘是内存底稿，仅重启时读回） ----------

import json as _json  # noqa: E402
import os as _os  # noqa: E402
import time as _time  # noqa: E402

# COMPASS_DATA_DIR 可覆盖数据目录（部署/自检隔离用）；默认 backend/data
_DATA_DIR = _os.environ.get("COMPASS_DATA_DIR") or _os.path.join(
    _os.path.dirname(_os.path.abspath(__file__)), "data")
_PERSIST_PATH = _os.path.join(_DATA_DIR, "sessions.json")
_PERSIST_VERSION = 1


def persist_all():
    """v1.23：把 _SESSIONS 全量落盘（原子写）。任何会话变更入口的收尾处调用。

    - 锁内深拷贝快照、锁外写文件：写盘不占 _LOCK；append_round 等无锁路径的
      并发变更最多让快照相差半轮（低流量可接受，v4 §5 已知限制）。
    - 原子写：先写 .tmp 再 os.replace（Windows 原子覆盖）——防写一半断电留坏文件。
    """
    _os.makedirs(_DATA_DIR, exist_ok=True)
    with _LOCK:
        snapshot = copy.deepcopy(_SESSIONS)
    tmp = _PERSIST_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        _json.dump({"version": _PERSIST_VERSION, "sessions": snapshot}, f, ensure_ascii=False)
    _os.replace(tmp, _PERSIST_PATH)


def load_all():
    """v1.23：启动时读回落盘会话。返回恢复的会话数；文件损坏/版本不符返回 -1。

    容错策略：坏文件改名 .corrupt-<时间戳> 留证、服务从空启动——
    绝不让历史数据问题阻止服务起来。单会话缺关键字段的跳过不拖垮整体。
    """
    if not _os.path.exists(_PERSIST_PATH):
        return 0
    try:
        with open(_PERSIST_PATH, "r", encoding="utf-8") as f:
            payload = _json.load(f)
        if (not isinstance(payload, dict)
                or payload.get("version") != _PERSIST_VERSION
                or not isinstance(payload.get("sessions"), dict)):
            raise ValueError("unsupported persist layout")
        recovered = 0
        with _LOCK:
            _SESSIONS.clear()
            for sid, sess in payload["sessions"].items():
                if isinstance(sess, dict) and "state" in sess and "history" in sess:
                    _SESSIONS[sid] = sess
                    recovered += 1
        return recovered
    except Exception:
        backup = _PERSIST_PATH + ".corrupt-" + _time.strftime("%Y%m%d-%H%M%S")
        try:
            _os.replace(_PERSIST_PATH, backup)
        except Exception:
            pass
        return -1

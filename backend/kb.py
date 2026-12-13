# -*- coding: utf-8 -*-
"""职途罗盘 · 知识库工具层（spec §4 数据契约 / §4.3 三级反查链 v1.3）"""
import csv
import json
import os
import re

_SEP = re.compile(r"[·/／_\-—\s]")


def _norm(s: str) -> str:
    """归一化：半角括号转全角 + 去除等价分隔符（· / ／ _ - — 空格）+ 去首尾空白。"""
    s = str(s).strip().replace("(", "（").replace(")", "）")
    return _SEP.sub("", s)


def _find_kb_root() -> str:
    env = os.environ.get("KB_ROOT")
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = []
    if env:
        candidates.append(env)
    candidates.append(os.path.join(here, "..", "kb_upload"))        # 部署：/opt/compass/backend/../kb_upload
    candidates.append(os.path.join(here, "..", "..", "kb_upload"))  # 本地：职途罗盘/backend/../../kb_upload
    for p in candidates:
        if p and os.path.isdir(p):
            return os.path.abspath(p)
    raise RuntimeError("kb_upload 目录未找到：请设置 KB_ROOT（部署时 /opt/compass/kb_upload）")


KB_ROOT = _find_kb_root()

# ---------- 启动时加载索引 ----------


class _Major:
    __slots__ = ("name", "path", "norm")

    def __init__(self, name, path):
        self.name = name
        self.path = path
        self.norm = _norm(name)


class _Direction:
    __slots__ = ("gate", "name", "jd_count", "pct", "idx", "shard_path", "key",
                 "norm_key", "norm_name", "norm_gate", "is_uncategorized")

    def __init__(self, gate, name, jd_count, pct, idx):
        self.gate = gate
        self.name = name
        self.jd_count = jd_count
        self.pct = pct
        self.idx = idx
        self.key = f"{gate}/{name}"
        fname = f"库2_{idx:02d}_{gate}-{name.replace('/', '_')}.md"
        self.shard_path = os.path.join(KB_ROOT, "kb2_岗位需求库", fname)
        self.norm_key = _norm(self.key)
        self.norm_name = _norm(name)
        self.norm_gate = _norm(gate)
        self.is_uncategorized = (gate == "其他" and name == "未分类")


MAJORS: list = []
_MAJOR_BY_NORM: dict = {}

DIRECTIONS: list = []
_DIRECTION_BY_NORMKEY: dict = {}


def _load():
    global MAJORS, DIRECTIONS
    with open(os.path.join(KB_ROOT, "kb1_专业能力库", "专业索引.csv"), encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if not row.get("专业名称"):
                continue
            m = _Major(row["专业名称"], row["文件路径"])
            MAJORS.append(m)
            _MAJOR_BY_NORM.setdefault(m.norm, m)
    with open(os.path.join(KB_ROOT, "kb2_岗位需求库", "方向分布.csv"), encoding="utf-8-sig", newline="") as f:
        for i, row in enumerate(csv.DictReader(f), start=1):
            if not row.get("门类"):
                continue
            d = _Direction(row["门类"], row["方向"], int(row["JD数量"]), row.get("占比%", ""),
                           i)  # 行序即分片编号 01–48（已对账验证）
            DIRECTIONS.append(d)
            _DIRECTION_BY_NORMKEY.setdefault(d.norm_key, d)


_load()

assert len(MAJORS) == 89, f"专业索引应为 89 行，实际 {len(MAJORS)}"
assert len(DIRECTIONS) == 48, f"方向分布应为 48 行（47 方向 + 未分类），实际 {len(DIRECTIONS)}"

NO_SHARD = [d for d in DIRECTIONS if not d.is_uncategorized and not os.path.exists(d.shard_path)]
assert len(NO_SHARD) == 7, f"无分片方向应为 7 个，实际 {len(NO_SHARD)}：{[d.key for d in NO_SHARD]}"


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---------- read_major（spec §4.2）----------

MAJOR_MISS = "当前专业库未覆盖（89 个专业清单见系统提示词）。请让学生自述已修课程，不要编造课程。"


def read_major(major_name: str) -> str:
    raw = str(major_name).strip()
    q = _norm(raw)
    # 1. 原词精确 / 2. 归一化精确
    hit = _MAJOR_BY_NORM.get(q)
    if hit:
        prefix = ""
        if raw != hit.name:
            prefix = f"（已按索引〈{hit.name}〉检索；查询原值：{raw}）\n"
        return prefix + _read(os.path.join(KB_ROOT, "kb1_专业能力库", hit.path))
    # 3. 子串候选（双向）
    candidates = [m for m in MAJORS if (m.norm and m.norm in q) or (q and q in m.norm)]
    if len(candidates) == 1:
        m = candidates[0]
        return f"（已按索引〈{m.name}〉检索；查询原值：{raw}）\n" + \
            _read(os.path.join(KB_ROOT, "kb1_专业能力库", m.path))
    if len(candidates) >= 2:
        names = "、".join(m.name for m in candidates[:8])
        return f"多个专业匹配「{raw}」，请先向学生确认后重试：{names}"
    return MAJOR_MISS


# ---------- read_direction（spec §4.3 三级反查链）----------


def _nearby(q_norm: str, top: int = 5) -> list:
    """miss 时的近似候选：字符集重叠数优先，并列按 JD 量降序。"""
    qs = set(q_norm)
    if not qs:
        return []
    scored = []
    for d in DIRECTIONS:
        if d.is_uncategorized:
            continue
        ov = len(qs & set(d.norm_key))
        if ov > 0:
            scored.append((ov, d.jd_count, d))
    scored.sort(key=lambda t: (-t[0], -t[1]))
    return [d for _, _, d in scored[:top]]


def _candidates_json(matches: list, raw: str) -> str:
    ordered = sorted(matches, key=lambda d: -d.jd_count)[:5]
    payload = {
        "ok": False, "ambiguous": True, "query": raw,
        "candidates": [{"key": d.key, "jd_count": d.jd_count} for d in ordered],
        "hint": "多个方向匹配，请确认后重新调用 read_direction",
    }
    return json.dumps(payload, ensure_ascii=False)


def _shard_text(d: _Direction, raw: str, aligned: bool) -> str:
    if not os.path.exists(d.shard_path):
        return json.dumps(
            {"ok": False, "jd_count": d.jd_count,
             "reason": f"该方向仅 {d.jd_count} 条，无独立分片，样本偏薄"},
            ensure_ascii=False)
    body = _read(d.shard_path)
    if d.is_uncategorized:
        return "（该分类无方向信息，不进入推荐池，仅作背景说明；不得用其词频概括具体方向）\n" + body
    if aligned:
        return json.dumps({"aligned_from": raw, "aligned_to": d.key}, ensure_ascii=False) + "\n" + body
    return body


def read_direction(direction_key: str) -> str:
    raw = str(direction_key).strip()
    q = _norm(raw)
    # 第 1 级：精确键（归一化全等）
    hit = _DIRECTION_BY_NORMKEY.get(q)
    if hit:
        return _shard_text(hit, raw, aligned=False)
    # 第 2 级：软匹配——先方向名（双向子串），无果再门类
    if q:
        name_matches = [d for d in DIRECTIONS
                        if not d.is_uncategorized and d.norm_name
                        and (d.norm_name in q or q in d.norm_name)]
        if len(name_matches) == 1:
            return _shard_text(name_matches[0], raw, aligned=True)
        if len(name_matches) >= 2:
            return _candidates_json(name_matches, raw)
        gate_matches = [d for d in DIRECTIONS
                        if not d.is_uncategorized
                        and (d.norm_gate == q or d.norm_gate in q or q in d.norm_gate)]
        if len(gate_matches) == 1:
            return _shard_text(gate_matches[0], raw, aligned=True)
        if len(gate_matches) >= 2:
            return _candidates_json(gate_matches, raw)
    # 第 3 级：全部 miss → ok:false + 近似候选（按 JD 量降序，最多 5 个）
    near = _nearby(q)
    payload = {
        "ok": False, "matched": False, "query": raw,
        "reason": "岗位库无该方向分片",
        "candidates": [{"key": d.key, "jd_count": d.jd_count} for d in near],
        "hint": "未找到该方向，以下为相近方向，确认后重新调用 read_direction；可用方向见系统提示词方向分布",
    }
    return json.dumps(payload, ensure_ascii=False)


TOOLS = [
    {"type": "function", "function": {
        "name": "read_major",
        "description": "查询某本科专业的课程清单与培养信息（覆盖 89 个专业）。",
        "parameters": {"type": "object", "properties": {
            "major_name": {"type": "string", "description": "专业名，尽量使用专业索引中的标准名称"}},
            "required": ["major_name"]}}},
    {"type": "function", "function": {
        "name": "read_direction",
        "description": "查询某岗位方向的 JD 量级、学历门槛、高频技能与任职要求原文。"
                       "47 个方向以系统提示词中的方向分布为准（40 个有独立分片 + 7 个仅统计无分片）。",
        "parameters": {"type": "object", "properties": {
            "direction_key": {"type": "string", "description": "方向键，格式为 门类/方向，例如 技术/算法、工程制造/工艺/设备"}},
            "required": ["direction_key"]}}},
]


def dispatch_tool(name: str, arguments: str) -> str:
    """工具分发入口（/api/chat 工具循环与 /api/tool 调试端点共用）。"""
    try:
        args = json.loads(arguments) if arguments else {}
    except json.JSONDecodeError:
        return f"工具参数不是合法 JSON：{arguments[:100]}"
    try:
        if name == "read_major":
            return read_major(args["major_name"])
        if name == "read_direction":
            return read_direction(args["direction_key"])
    except KeyError as e:
        return f"缺少必填参数 {e}"
    return f"未知工具 {name}，可用：read_major / read_direction"

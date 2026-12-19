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

NO_SHARD = []
_missing_shards = []
for d in DIRECTIONS:
    if os.path.isfile(d.shard_path):
        continue
    if d.is_uncategorized or d.jd_count >= 200:  # 按分布表的原始 JD 数量核对成片规则
        _missing_shards.append(f"{d.key}（{os.path.basename(d.shard_path)}）")
    else:
        NO_SHARD.append(d)
if _missing_shards:
    raise RuntimeError(f"知识库缺少应有分片：{'、'.join(_missing_shards)}")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def _snapshot_date() -> str:
    """从库2使用说明读取招聘快照日期，避免证据出处与当前资料脱节。"""
    usage = _read(os.path.join(KB_ROOT, "kb2_岗位需求库", "00_使用说明.md"))
    match = re.search(r"截至\s+(\d{4}-\d{2}-\d{2})\s+的[^\n]*?招聘快照", usage)
    return match.group(1) if match else "未标注日期"


KB2_SNAPSHOT_DATE = _snapshot_date()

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
        # v1.6：多候选返回结构化 JSON（与 read_direction 同构），供 hitl 候选卡使用（spec §4.2）
        payload = {
            "ok": False, "ambiguous": True, "query": raw,
            "candidates": [{"key": m.name, "name": m.name} for m in candidates[:8]],
            "hint": "多个专业匹配，请确认后重新调用 read_major",
        }
        return json.dumps(payload, ensure_ascii=False)
    return MAJOR_MISS


# ---------- v1.13 测评题库（后端权威出题，模型零参与组间循环） ----------

QUIZ_TYPES = ["R", "I", "A", "S", "E", "C"]
_QUIZ_ITEMS: dict = {}  # {(类型字母, 题号1-6): 题干原文}


def _load_quiz():
    md = _read(os.path.join(KB_ROOT, "kb3_兴趣映射库", "RIASEC映射与题库.md"))
    for m in re.finditer(r"^\|\s*([RIASEC])([1-6])\s*\|\s*([^|]+?)\s*\|", md, re.M):
        key = (m.group(1), int(m.group(2)))
        if key not in _QUIZ_ITEMS:
            _QUIZ_ITEMS[key] = m.group(3)


_load_quiz()
assert len(_QUIZ_ITEMS) == 36, f"题库应解析出 36 题，实际 {len(_QUIZ_ITEMS)}"


def quiz_round_items(round_no: int) -> list:
    """第 N 组 6 题原文：R/I/A/S/E/C 各型第 N 题（题干题库原文，由后端直接读出）。"""
    return [_QUIZ_ITEMS[(t, round_no)] for t in QUIZ_TYPES if (t, round_no) in _QUIZ_ITEMS]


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


def unsupported_job_stat(user_text: str) -> bool:
    """已知未覆盖的剪辑实习子集；不把方向词频当作岗位子集统计。"""
    return bool(re.search(r'剪辑.{0,6}实习|实习.{0,6}剪辑', user_text)
                and re.search(r'比例|占比|百分|多少|几成|出现率', user_text)
                and re.search(r'剪映|要求|岗位|子集', user_text))


def direction_evidence(result: str) -> dict:
    """从本轮实际读到的方向正文生成可引用的数据；不接受候选或未分类。"""
    lines = result.splitlines()
    if lines and lines[0].startswith('{"aligned_from":'):
        lines = lines[1:]
    if not lines or not lines[0].startswith('# '):
        return {}
    header = '\n'.join(lines[:10])
    gate = re.search(r'^- 所属门类：(.+)$', header, re.M)
    name = re.search(r'^- 岗位方向：(.+)$', header, re.M)
    if not gate or not name:
        return {}
    key = f'{gate[1]}/{name[1]}'
    direction = _DIRECTION_BY_NORMKEY.get(_norm(key))
    if not direction or direction.is_uncategorized:
        return {}
    source = f'来源：招聘快照 {KB2_SNAPSHOT_DATE} · {key} · {os.path.basename(direction.shard_path)}'
    refs = {}
    total = re.search(r'^- 校招/实习 JD 总量：(\d+) 条（全库占比 ([\d.]+%)）', header, re.M)
    if total:
        refs['总量'] = f'校招/实习岗位共 {int(total[1]):,} 条，占全库 {total[2]}。'
    degree_base = re.search(r'学历分布口径：基于去重后全部 (\d+) 条', header)
    section = ''
    for line in lines:
        if line.startswith('## '):
            section = line[3:].strip()
        if section == '学历要求分布' and degree_base:
            degree = re.fullmatch(r'- ([^：]+)：(\d+) 条（([\d.]+%)）', line)
            if degree:
                refs[f'学历:{degree[1]}'] = (
                    f'学历要求为「{degree[1]}」的有 {degree[2]}/{degree_base[1]} 条（{degree[3]}）；'
                    '分母为该方向去重后的全部岗位。')
        elif section == '高频技能要求' and line.startswith('**'):
            for item in line.partition('**：')[2].split('、'):
                skill = re.fullmatch(r'(.+?)（(\d+)/(\d+)，([\d.]+%)）', item.strip())
                if skill:
                    refs[f'技能:{skill[1]}'] = (
                        f'「{skill[1]}」出现于 {skill[2]}/{skill[3]} 条（{skill[4]}）；'
                        '分母为该方向去重后的达标正文（任职要求优先、岗位描述兜底），不是某个细分岗位的比例。')
    return {f'{key}|{label}': f'- **{key}**：{fact}（{source}）' for label, fact in refs.items()}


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
                       "方向是否有独立分片以当前知识库的方向分布和分片完整性检查为准；无分片方向只返回样本偏薄提示。",
        "parameters": {"type": "object", "properties": {
            "direction_key": {"type": "string", "description": "方向键，格式为 门类/方向，例如 技术/算法、工程制造/工艺/设备"}},
            "required": ["direction_key"]}}},
    {"type": "function", "function": {
        "name": "ask_user",
        "description": "向学生发起提问卡（HITL）：在需要学生做选择或提供信息时调用"
                       "（如排除法类别、方向确认、测评邀请、是否继续、报专业/报目标）。调用后"
                       "本轮对话结束，等待学生在卡片上点选或自定义回答。开放式的长自述"
                       "（如详述兴趣爱好）不要用它，继续用文字。",
        "parameters": {"type": "object", "properties": {
            "question": {"type": "string", "description": "问题标题，一句话"},
            "options": {"type": "array", "description": "2–6 个选项；收集信息时按上下文列出高概率候选（如可能的专业/方向名）", "items": {"type": "object",
                "properties": {
                    "label": {"type": "string", "description": "选项短标题（≤10 字）"},
                    "description": {"type": "string", "description": "选项补充说明（可选，≤30 字）"}},
                "required": ["label"]}},
            "input_hint": {"type": "string", "description": "自定义输入框的浅色提示词（可选，≤30 字），如“直接输入专业全称，如：市场营销”"},
            "multi": {"type": "boolean", "description": "是否允许多选（可选，默认单选）。多选场景必传 true：如“哪几类你不想干”“你愿意做哪几类事情”。"}},
            "required": ["question", "options"]}}},
    {"type": "function", "function": {
        "name": "quiz_group",
        "description": "兴趣测评出题卡：发起一组 6 道题的测评（①完全不想做 ②不太想 "
                       "③比较想 ④很想做 由系统固定渲染）。学生答完后由后端自动解析并计分，"
                       "组间循环与计分不需要你参与。调用后本轮对话结束。",
        "parameters": {"type": "object", "properties": {
            "round_no": {"type": "integer", "description": "第几组，从 1 开始"},
            "items": {"type": "array", "description": "留空即可：题干原文由后端自动填入", "items": {"type": "object",
                "properties": {"text": {"type": "string", "description": "留空即可：题干原文由后端自动填入"}},
                "required": ["text"]}}},
            "required": ["round_no", "items"]}}},
]

ASK_USER_TOOL = TOOLS[2]


def dispatch_tool(name: str, arguments: str):
    """工具分发入口（/api/chat 工具循环与 /api/tool 调试端点共用）。

    v1.6：返回 (text, hitl) 二元组。hitl 非 None 时表示需要学生选择（候选卡），
    由调用方缓存 session 并向前端发 hitl 事件——不依赖模型转述候选格式。
    """
    try:
        args = json.loads(arguments) if arguments else {}
    except json.JSONDecodeError:
        return f"工具参数不是合法 JSON：{arguments[:100]}", None
    try:
        if name == "read_major":
            text = read_major(args["major_name"])
            return text, _extract_hitl(text, "专业")
        if name == "read_direction":
            text = read_direction(args["direction_key"])
            return text, _extract_hitl(text, "方向")
    except KeyError as e:
        return f"缺少必填参数 {e}", None
    return f"未知工具 {name}，可用：read_major / read_direction", None


def _extract_hitl(text: str, label: str):
    """候选工具返回体 → hitl 事件载荷 {kind, label, title, options}。无候选时返回 None。"""
    s = text.lstrip()
    if not s.startswith("{"):
        return None
    try:
        payload = json.loads(s)
    except json.JSONDecodeError:
        return None
    if not (payload.get("ok") is False and payload.get("ambiguous") and payload.get("candidates")):
        return None
    options = []
    for c in payload["candidates"]:
        opt = {"key": c.get("key", ""), "name": c.get("name") or c.get("key", "")}
        if c.get("jd_count") is not None:
            opt["jd_count"] = c["jd_count"]
        options.append(opt)
    return {
        "kind": "choice",
        "label": label,
        "title": f"请选择{label}",
        "query": payload.get("query", ""),
        "options": options,
    }

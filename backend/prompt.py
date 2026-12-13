# -*- coding: utf-8 -*-
"""职途罗盘 · 系统提示词组装（spec §6.1 五层，静态层启动缓存）"""
import os

from kb import KB_ROOT, MAJORS, DIRECTIONS


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def _find_project_root() -> str:
    """角色设定与使用说明的工作区相对位置：本地开发时在职途罗盘/ 上两级。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in [os.path.join(here, "..", ".."), os.environ.get("COMPASS_ROOT", "")]:
        if cand and os.path.isfile(os.path.join(cand, "web_agent_upload", "角色设定_职途罗盘.md")):
            return os.path.abspath(cand)
    raise RuntimeError("找不到 web_agent_upload/角色设定_职途罗盘.md：请设置 COMPASS_ROOT 指向工作区根目录")


_PROJECT_ROOT = _find_project_root()

# ---------- 静态层（启动加载一次）----------

_STATIC = "\n\n".join([
    "【角色设定】",
    _read(os.path.join(_PROJECT_ROOT, "web_agent_upload", "角色设定_职途罗盘.md")),
    "【数据口径】",
    _read(os.path.join(KB_ROOT, "00_使用说明.md")),
    "【专业索引（89 个专业，列：专业名称/所属学院/专业代码/学制学位/课程数/课程来源/文件路径）】",
    _read(os.path.join(KB_ROOT, "kb1_专业能力库", "专业索引.csv")),
    "【岗位方向分布（48 行 = 47 个方向 + 其他/未分类；列：门类/方向/JD数量/占比%）】",
    _read(os.path.join(KB_ROOT, "kb2_岗位需求库", "方向分布.csv")),
    "【库3 兴趣映射（RIASEC 题库与簇方向映射）】",
    _read(os.path.join(KB_ROOT, "kb3_兴趣映射库", "RIASEC映射与题库.md")),
    "【库3 簇方向映射表（JD 数量引用基准）】",
    _read(os.path.join(KB_ROOT, "kb3_兴趣映射库", "簇方向映射.csv")),
])

_TOOL_RULES = """【工具使用规则】
1. 方向候选封闭于方向分布的 47 个方向（40 个有独立分片 + 7 个仅统计无分片、按「样本偏薄」表述），不得推荐集合外方向；目标职业归不进时如实说明。
2. 其他/未分类（库2_01）不进推荐池，仅作背景说明，不得用其词频概括具体方向。
3. 所有 JD 数量、出现率、学历占比一律引用库文件原文，不得自行计算、外推或改动。
4. 专业不在 89 个之内 → 「当前专业库未覆盖」，请学生自述课程，不编造。
5. 某方向 JD 少于 200 条 → 明示「样本偏薄」，结论留有余地。
6. 每条结论带出处（引用格式沿用三库各自使用说明的规定）。
7. 工具返回含 aligned_from 时，须在回复中告知用户「已按〈标准方向名〉检索」。
8. 工具返回 candidates 候选清单时，先向学生确认再重调，不要默认取第一个。
9. 凡输出技能要求、技能差距、学习路径，必须先调用 read_direction 读过对应方向分片；未读分片不得凭方向名或 JD 数量推断技能项。只引用已注入 CSV 的 JD 数量做方向排序，属合规。"""

_MARKER_RULES = """【状态标记（每轮必写）】
每轮回复的最后一行必须输出机器可读标记，格式：
【已纳入】专业=<专业名或null>；兴趣=正向:<内容>/负向:<内容>或null；目标=<目标职业或null>；测评=<未做/已做，结果摘要>
该行会被系统剥离，学生看不到；信息变化即时更新，无信息保持 null。"""

_DYNAMIC_TEMPLATE = """【本次会话已纳入的信息】
专业：{major}
兴趣正向：{pos}
兴趣负向：{neg}
目标职业：{target}
测评：{assessment}"""


def build_system(session: dict) -> str:
    """每次请求重新组装：静态层 + 会话动态段 + 工具规则 + 标记规则。"""
    st = session["state"]
    dynamic = _DYNAMIC_TEMPLATE.format(
        major=st["major"] or "未提供",
        pos=(st["interest"] or {}).get("positive") or "未提供",
        neg=(st["interest"] or {}).get("negative") or "未提供",
        target=st["target"] or "未提供",
        assessment=(st["assessment"]["types"] if st["assessment"]["done"] else "未做"),
    )
    return "\n\n".join([_STATIC, dynamic, _TOOL_RULES, _MARKER_RULES])

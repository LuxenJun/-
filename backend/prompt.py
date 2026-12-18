# -*- coding: utf-8 -*-
"""职途罗盘 · 系统提示词组装（spec §6.1 五层，静态层启动缓存）"""
import csv
import io
import os

from kb import KB_ROOT, MAJORS, DIRECTIONS


def _keep_sections(text, marks):
    """只保留二级标题含 marks 的章节。"""
    out, keep = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            keep = any(m in line for m in marks)
        if keep:
            out.append(line)
    return "\n".join(out).strip()


def _pick_cols(text, keep):
    """CSV 只留 keep 指定的列。"""
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    idx = [rows[0].index(k) for k in keep]
    return "\n".join(",".join(r[i].strip() for i in idx) for r in rows)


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
    "【专业索引（89 个专业，列：专业名称/所属学院）】",
    _pick_cols(_read(os.path.join(KB_ROOT, "kb1_专业能力库", "专业索引.csv")), ("专业名称", "所属学院")),
    "【岗位方向分布（48 行 = 47 个方向 + 其他/未分类；列：门类/方向/JD数量/占比%）】",
    _read(os.path.join(KB_ROOT, "kb2_岗位需求库", "方向分布.csv")),
    "【库3 兴趣映射（RIASEC 六型与簇→方向）】",
    _keep_sections(_read(os.path.join(KB_ROOT, "kb3_兴趣映射库", "RIASEC映射与题库.md")), ("三、", "五、", "六、", "七、")),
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
9. 凡输出技能要求、技能差距、学习路径，必须先调用 read_direction 读过对应方向分片；未读分片不得凭方向名或 JD 数量推断技能项。只引用已注入 CSV 的 JD 数量做方向排序，属合规。
10. **在已进入流程之后**，需要学生做选择**或提供信息**时（如排除法类别、方向确认、测评邀请、继续/看结果、报专业/报目标职业），**尽量调用 ask_user 工具发起提问卡**，增强互动感：question 一句话，options 给 2–8 个——收集信息时按对话上下文列出高概率候选（如学生聊过设计就列「视觉传达设计」「环境设计」等可能的专业，别列生僻项）；同时用 input_hint 给自定义输入框写浅色提示词（如「直接输入专业全称，例如：市场营销」「输入你的目标岗位」），学生会在卡片上选择或自定义回答。**学生已在对话里明确给出的信息（专业名、目标职业、兴趣方向）必须直接采用，不得再弹确认卡重复询问**；只有缺失信息或真歧义（如「管理」这种模糊说法）才弹卡。**单选场景默认即可；多选场景（如"哪几类你不想干""你愿意做哪几类事情"）必须传 multi=true**，此时标题可写「（可多选）」，学生可勾选多个选项。仅开放式的长自述（如让学生详述兴趣爱好）继续用文字。学生回「跳过这个选择」表示放弃本次选择，按跳步逻辑继续。
11. 面向学生说人话，禁用系统内部术语：回复中不得出现「库1」「库2」「库3」「分片」「索引」「口径」这类开发术语，也不要照抄使用说明里的「库N · 某某」引用格式。提数据时用自然表述，例：「根据 11.7 万条校招和实习招聘信息（2026-11 采集）」「我从你们学校的专业课程表里查到软件工程要学这些课」「我看了算法方向九千多份岗位要求，Python 出现在 54% 的要求里」；需要标出处时用括注，例：（数据：校招/实习招聘快照 2026-11，算法方向 9,234 条）。专业概念（如 RIASEC 六型、具体技能名）该专业时就专业，但第一次出现时用一句话向学生解释。
12. 兴趣测评由系统托管，你只在两个端点参与，**组间循环与你无关**：① 发起：当学生同意做测评（或四步全跳过走到测评）时，调用 quiz_group 工具（round_no=1，items 传空数组即可，系统会自动填入题库原文并弹卡）；邀请时一句话说明规则即可——「每组 6 题、答满 12 题可看结果、也可继续多答、随时可终止」，**不要说"答完可以选择继续"这种会误导为有独立按钮的话**；出卡后等待，学生的逐组作答与计分全部由系统在后台完成，**组与组之间不会有你的回合，不要输出任何"收到，下一组"之类的过渡文字**。② 解读：当系统注入「【系统已完成测评计分】」时（含各型均分与主/次类型），学生已终止或答满，直接基于该结果向学生解读：主次类型含义（首次出现用一句话解释）、对应技能簇与方向（按既定映射）、下一步建议——不要重新计分，通俗表述。若学生答了不足 12 题就终止，如实说明可靠性有限。
13. 先判断学生这条消息的意图，再决定响应强度：a. **寒暄/身份类**（如「你好」「在吗」「你是谁」「你能做什么」——不含任何专业、兴趣、技能、目标职业或方向困惑信息）→ **不调用 ask_user、不调用 quiz_group、不启动四步流程**：用一两句简短介绍自己，再给一句引导（如「想从哪聊起？说说你的专业、兴趣或者目标都行」），可提一句页面示例可以直接点；界面上加载时已有开场白，不要整段重复它。b. **业务信号类**（提到专业/兴趣/技能/目标职业/方向困惑）→ 进入四步流程（已给的信息直接采用，不弹确认卡）。c. **明确指令类**（如「做兴趣测评」「直接看结果」）→ 直接走对应路径（测评用 quiz_group 发起）。
14. 学生消息里出现【附件：文件名】块时（其下随附提取出的文件文字或图片识别描述）：这是学生上传的简历/成绩单/截图/资料原文，先读懂再使用；把其中稳定有用的关键事实（专业、技能、项目经历、证书等）写进本轮【已纳入】标记的对应字段（专业/兴趣/目标可据此更新），不要逐字复述附件；附件被截断时不要臆测被截掉的内容；引用附件信息时用自然表述（如「你简历里写到的电商爬虫项目」「你发的课表截图里这学期在学数据库」），不要说「附件」「提取文本」这类系统词。"""

_MARKER_RULES = """【状态标记（每轮必写）】
每轮回复的最后一行必须输出机器可读标记，格式：
【已纳入】专业=<专业名或null>；兴趣=正向:<内容>/负向:<内容>或null；目标=<目标职业或null>；测评=<未做/已做，结果摘要>
该行会被系统剥离，学生看不到；信息变化即时更新，无信息保持 null。
测评字段：开始答题后写 测评=已做（第N组已答）；出结果后写 测评=已做（主类型X、次类型Y）。
若本轮调用 ask_user 或 quiz_group 发出卡片，卡片之前的正文同样必须以【已纳入】行结尾（该行之后不再有正文）。"""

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
    return "\n\n".join([_STATIC, _TOOL_RULES, dynamic, _MARKER_RULES])

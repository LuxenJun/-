# -*- coding: utf-8 -*-
"""职途罗盘 · 报告拼装（非持久化，每次请求重算；数字全部来自原文）"""
import csv
import json
import os
import re
from collections import defaultdict

import kb
import session as sess_mod

_SEP = re.compile(r"[·/／_\-—\s（）()、，,；;：:·.。]+")


def norm(s: str) -> str:
    """同 kb._norm"""
    return _SEP.sub("", str(s)).casefold()


# ---------- 加载别名表 ----------
_ALIAS = {}  # (course_kw, skill) -> (tier, note)
_ALIAS_COURSES = defaultdict(list)  # course_kw -> [skills]
_REPORT_DIR = os.path.dirname(os.path.abspath(__file__))
_ALIAS_FILE = os.path.join(_REPORT_DIR, "course_skill_alias.csv")

if os.path.exists(_ALIAS_FILE):
    with open(_ALIAS_FILE, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            course_kw, skill, tier, note = row["课程关键词"], row["技能"], row["层级"], row["备注"]
            _ALIAS[(course_kw, skill)] = (tier, note)
            _ALIAS_COURSES[course_kw].append(skill)


def _match_skill_via_course(course: str, all_skills: list) -> dict:
    """返回 {skill: (tier, note), ...}，基于课程名与 all_skills 的匹配"""
    ret = {}
    cn = norm(course)
    
    # 1. 字面匹配：course_norm 与 skill_norm 互含
    for skill in all_skills:
        sn = norm(skill)
        if len(sn) >= 2 and len(cn) >= 2 and ((sn in cn) or (cn in sn)):
            ret[skill] = ("have", "")
    
    # 2. 别名匹配：course 包含某个别名关键词
    for course_kw, skills in _ALIAS_COURSES.items():
        if course_kw.lower() in course.lower():  # 简化：直接字符串匹配
            for skill in skills:
                if skill in all_skills and skill not in ret:
                    tier, note = _ALIAS[(course_kw, skill)]
                    ret[skill] = (tier, note)
    
    return ret


def _load_shard(direction_name: str):
    """读方向分片正文；软匹配命中时 read_direction 返回首行 aligned_from JSON + 正文，先剥掉。
    成功返回以「# 」开头的 markdown，失败返回 None（与 kb.direction_evidence 同口径）。"""
    if not direction_name:
        return None
    result = kb.read_direction(direction_name)
    if not isinstance(result, str):
        return None
    lines = result.splitlines()
    if lines and lines[0].startswith('{"aligned_from":'):
        lines = lines[1:]
    body = "\n".join(lines).lstrip()
    return body if body.startswith("# ") else None


def _pct_num(p):
    """'12%' -> 12.0，解析失败按 0 处理（用于排序）。"""
    try:
        return float(str(p).replace("%", "").strip())
    except (TypeError, ValueError):
        return 0.0


def build_report(session_id: str) -> dict:
    """构建报告 JSON。返回 {"sid": ..., "completeness": ..., "directions": [...], ...}"""
    
    # 读会话
    state = sess_mod.view_state(session_id)
    if not state:
        return {"error": "session not found"}
    
    hist = sess_mod.model_history(sess_mod.get(session_id))  # 用户消息
    user_texts = " ".join(h.get("content", "") for h in hist if h.get("role") == "user")
    
    # ========== 判断完成度 & 阶段 ==========
    major = state.get("major")
    interest_pos = state.get("interest", {}).get("positive", "")
    interest_neg = state.get("interest", {}).get("negative", "")
    target = state.get("target")
    assess_done = state.get("assessment", {}).get("done", False)
    assess_types = state.get("assessment", {}).get("types", "")
    assess_answered = state.get("assessment", {}).get("answered", 0)
    
    has_major = bool(major and major.strip())
    has_interest = bool((interest_pos and interest_pos.strip()) or (interest_neg and interest_neg.strip()))
    has_target = bool(target and target.strip())
    has_assess = assess_done

    # 修复：原写法把空值拼成字符串 "None（负）"
    interest_pair = " / ".join(p for p in (
        f"{interest_pos}（正）" if interest_pos and str(interest_pos) != "None" else "",
        f"{interest_neg}（负）" if interest_neg and str(interest_neg) != "None" else "",
    ) if p)
    
    done_count = sum([has_major, has_interest, has_target, has_assess])
    missing = []
    if not has_major:
        missing.append("专业")
    if not has_interest:
        missing.append("兴趣")
    if not has_target:
        missing.append("目标")
    if not has_assess:
        missing.append("测评")
    
    # 阶段判定（机械规则）
    if has_target:
        stage = "P4" if done_count == 4 else "P3"
    elif has_assess:
        stage = "P3" if done_count >= 3 else "P2"
    elif has_major:
        stage = "P2"
    else:
        stage = "P1"
    
    # ========== 确定主方向 ==========
    primary_direction = None
    direction_why = ""
    
    shard_text = None
    # 优先1: target（修复：软匹配命中时 read_direction 返回 aligned JSON 首行 + 正文，
    # 原判定 startswith("# ") 恒失败 → 产品经理/软件开发等目标全部落到"待定"）
    if has_target:
        shard_text = _load_shard(target)
        if shard_text:
            primary_direction = target
            direction_why = f"你指定了目标岗位：{target}"
        else:
            direction_why = f"未能匹配目标岗位 {target}"
    
    # 优先2: assessment 主类型
    if not primary_direction and has_assess and assess_types:
        m = re.search(r"主\s*([RIASEC])", assess_types)
        if m:
            main_type = m.group(1)
            # 查 簇方向映射.csv 该主类型的第一个方向（最大 JD 数）
            # 先硬编码一个示例（实际应读文件）
            cluster_map = {
                "I": "技术/算法",
                "R": "工程制造/工艺_设备",
                "A": "产品/产品经理",
                "S": "教育培训/教师",
                "E": "市场销售/销售",
                "C": "职能/财务审计",
            }
            if main_type in cluster_map:
                cand = cluster_map[main_type]
                shard_text = _load_shard(cand)
                if shard_text:
                    primary_direction = cand
                    direction_why = f"根据你的兴趣测评（主类型 {main_type}）推荐"
    
    # ========== 读方向分片（若有主方向）==========
    direction_skills = {}  # {skill: (num, den, pct, category)}
    direction_jd = 0
    direction_jd_pct = "0%"
    direction_degrees = []
    
    if primary_direction:
        if not shard_text:
            shard_text = _load_shard(primary_direction)  # 兜底：优先1/2 未读时补读（正常路径已读）
        if shard_text:
            # 解析 JD 总量、学历、技能
            # JD 总量：第 5 行 `- 校招/实习 JD 总量：9616 条（全库占比 7.9%）`
            # 修复：库原文用全角括号（），原正则半角括号恒不匹配 → jd 恒 0
            m = re.search(r"JD\s*总量[：:]\s*(\d+)\s*条[^(（]*[（(]\s*全库占比\s*([\d.]+%)[）)]", shard_text)
            if m:
                direction_jd = int(m.group(1))
                direction_jd_pct = m.group(2)
            
            # 学历分布（## 学历要求分布 后的列表）
            m = re.search(r"##\s*学历要求分布\s*\n(.*?)(?=\n##|\Z)", shard_text, re.S)
            if m:
                for line in m.group(1).splitlines():
                    dm = re.match(r"^\s*-?\s*(.+?)[：:]\s*(\d+)\s*条[^((（]*[((（]\s*([\d.]+%)", line)
                    if dm:
                        direction_degrees.append({
                            "name": dm.group(1).strip(),
                            "count": int(dm.group(2)),
                            "pct": dm.group(3)
                        })
            
            # 高频技能要求（## 高频技能要求 后，每行类目 + 技能列表）
            m = re.search(r"##\s*高频技能要求\s*\n(.*?)(?=\n##|\Z)", shard_text, re.S)
            if m:
                for line in m.group(1).splitlines():
                    if line.startswith("**") and "**：" in line:
                        category = line[2:line.index("**：")].strip()
                        body = line[line.index("**：") + 3:].strip()
                        
                        for item in body.split("、"):
                            item = item.strip()
                            # 格式: 技能（num/den，pct）
                            sm = re.fullmatch(r"(.+?)（(\d+)/(\d+)，([\d.]+%)）", item)
                            if sm:
                                skill_name = sm.group(1)
                                direction_skills[skill_name] = (
                                    int(sm.group(2)),  # num
                                    int(sm.group(3)),  # den
                                    sm.group(4),       # pct
                                    category
                                )
    
    # ========== 解析专业课程（若有专业）==========
    major_courses = []
    if has_major:
        major_result = kb.read_major(major)
        if isinstance(major_result, str) and major_result.startswith("# "):
            m = re.search(r"##\s*主要课程\s*\n(.*?)(?=\n##|\Z)", major_result, re.S)
            if m:
                for line in m.group(1).splitlines():
                    cm = re.match(r"\s*\d+[.、]\s*(.+)$", line.strip())
                    if cm:
                        major_courses.append(cm.group(1).strip())
    
    # ========== 计算技能差距（三层）==========
    have_skills = {}  # {skill: {via: source, note: ...}}
    partial_skills = {}
    miss_skills = {}
    
    if primary_direction and direction_skills:
        # 排除通用素质类
        tech_skills = {s: v for s, v in direction_skills.items() if v[3] != "通用素质"}
        
        # 课程匹配（only if 有专业）
        course_matches = {}
        if major_courses:
            for course in major_courses:
                matches = _match_skill_via_course(course, list(tech_skills.keys()))
                for skill, (tier, note) in matches.items():
                    if skill not in course_matches:
                        course_matches[skill] = []
                    course_matches[skill].append((course, tier, note))
        
        # 分类（修复：have/partial 附带提及率 pct，前端按文档模块 B 展示「技能 + 百分比」）
        for skill, (num, den, pct, cat) in tech_skills.items():
            if skill in course_matches:
                # 有课程匹配
                tiers = {t for _, t, _ in course_matches[skill]}
                if "have" in tiers:
                    have_skills[skill] = {"via": "课程", "note": course_matches[skill][0][2], "pct": pct}
                else:  # partial
                    partial_skills[skill] = {"via": "课程相关", "note": course_matches[skill][0][2], "pct": pct}
            else:
                # 无匹配
                miss_skills[skill] = {"pct": pct}
        
        # 也检查用户文本中的技能提及（L2 自述）
        for skill in tech_skills:
            if skill not in have_skills and norm(skill) in norm(user_texts):
                have_skills[skill] = {"via": "你提到过", "note": "", "pct": tech_skills[skill][2]}
    elif major_courses and not primary_direction:
        # TC2（P2 方向未定）：按课程名推「已具备 / 部分具备」层；无方向对照故不列 miss
        # （别名表 42 行均为 partial 层，原写法只收 have 恒为空）
        alias_all = sorted({s for skills in _ALIAS_COURSES.values() for s in skills})
        for course in major_courses:
            matches = _match_skill_via_course(course, alias_all)
            for skill, (tier, note) in matches.items():
                if tier == "have" and skill not in have_skills:
                    have_skills[skill] = {"via": "课程", "note": note, "pct": ""}
                elif tier == "partial" and skill not in partial_skills:
                    partial_skills[skill] = {"via": "课程相关", "note": note, "pct": ""}
    
    # ========== 利息模块（测评）==========
    interest_module = None
    if has_assess:
        m = re.search(r"主\s*([RIASEC]).*?次\s*([RIASEC])", assess_types)
        if m:
            main_t, sub_t = m.group(1), m.group(2)
            精度_档 = "高精度" if assess_answered >= 30 else "较稳定" if assess_answered >= 18 else "基础" if assess_answered >= 12 else "有限"
            interest_module = {
                "done": True,
                "main_type": main_t,
                "sub_type": sub_t,
                "answered": assess_answered,
                "precision": 精度_档,
                "note": f"你完成了 {assess_answered} 题（{精度_档})"
            }
    
    # ========== 构建 JSON ==========
    report = {
        "sid": session_id,
        "generated_at": "",  # 由路由层添加
        "completeness": {
            "done": done_count,
            "total": 4,
            "missing": missing
        },
        "stage": {
            "code": stage,
            "label": f"第 {['①', '②', '③', '④'][['P1', 'P2', 'P3', 'P4'].index(stage)]} 阶段",
            "gap_to_next": "补齐 " + "、".join(missing) if missing else "方向已定、能力可核"
        },
        "profile": {
            "major": major or None,
            "interest": interest_pair or None,
            "target": target or None,
            "assessment": assess_types if has_assess else None
        },
        "primary_direction": {
            "name": primary_direction or "待定",
            "jd": direction_jd,
            "jd_pct": direction_jd_pct,
            "why": direction_why,
            "degrees": direction_degrees
        },
        "gap": {
            "have": have_skills,
            "partial": partial_skills,
            "miss": {s: v for s, v in sorted(miss_skills.items(), key=lambda kv: -_pct_num(kv[1].get("pct")))[:8]}  # 修复：按提及率降序只展前 8
        },
        "interest": interest_module,
        "actions": [
            {"when": "W1–4", "what": "补齐基础信息：专业/目标/测评"},
            {"when": "W5–8", "what": "按目标方向补实操证明：项目或实习"}
        ] if stage in ["P1", "P2"] else [
            {"when": "W1–4", "what": "报一门实际用过的语言或框架"}
        ] if stage == "P3" else [
            {"when": "W1–4", "what": "补充 Top 1 高频技能的项目案例"}
        ],
        "footer": {
            "scope": f"121,898 条校招/实习 JD、47 个方向、89 个专业",
            "disclaimer": "方向参考，不构成就业承诺；数字取库文件原文"
        }
    }
    
    return report


if __name__ == "__main__":
    # 测试
    import sys
    if len(sys.argv) < 2:
        print("用法: python report.py <session_id>")
        sys.exit(1)
    
    sid = sys.argv[1]
    report = build_report(sid)
    print(json.dumps(report, ensure_ascii=False, indent=2))

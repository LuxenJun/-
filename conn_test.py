# -*- coding: utf-8 -*-
"""职途罗盘 · 连通性测试（spec §8.3 节点⓪）
验证 deepseek-chat 收到口语化提问时会不会主动调用 read_major / read_direction。
Key 只从环境变量 DEEPSEEK_API_KEY 读取，绝不落盘。零第三方依赖。"""
import os, sys, json, urllib.request

URL = "https://api.deepseek.com/chat/completions"
SYS = ("你是大学生职业方向定位助手，有两个工具可查真实知识库（89 个本科专业的课程、47 个岗位方向的 JD 数据）。"
       "凡涉及具体专业或岗位方向的问题，必须先用工具查证再回答，不得凭训练记忆编造数字。")
TOOLS = [
    {"type": "function", "function": {"name": "read_major",
        "description": "查询某本科专业的课程清单与培养信息（覆盖 89 个专业）。",
        "parameters": {"type": "object", "properties": {"major_name": {"type": "string"}},
                       "required": ["major_name"]}}},
    {"type": "function", "function": {"name": "read_direction",
        "description": "查询某岗位方向的 JD 量级、学历门槛、高频技能（覆盖 47 个方向）。",
        "parameters": {"type": "object", "properties": {"direction_key": {"type": "string"}},
                       "required": ["direction_key"]}}},
]
CASES = [
    ("专业", "我是学软件工程的，以后能做什么"),
    ("专业", "我读的是会计学"),
    ("专业", "帮我看看电气工程及其自动化这个专业学什么"),
    ("专业", "土木工程的学生毕业都去干嘛"),
    ("专业", "我是视觉传达设计专业的"),
    ("方向", "我想做产品经理，需要准备什么"),
    ("方向", "前端开发的前景怎么样"),
    ("方向", "算法岗的学历要求高吗"),
    ("方向", "市场销售方向值得去吗"),
    ("方向", "当老师的话有多少岗位可以选"),
]

def ask(msg):
    payload = {"model": "deepseek-chat", "messages": [
        {"role": "system", "content": SYS}, {"role": "user", "content": msg}], "tools": TOOLS}
    req = urllib.request.Request(URL, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + os.environ["DEEPSEEK_API_KEY"]})
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.loads(r.read().decode("utf-8"))["choices"][0]["message"]


def marker_selftest():
    """P3 修复自检（管理员指令，节点②补裁）：5 条断言 + 全局不变量，不调 API。"""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend"))
    import session as S

    def fresh():
        return {"state": {"major": None,
                          "interest": {"positive": None, "negative": None},
                          "target": None,
                          "assessment": {"done": False, "answered": 0, "types": None}}}

    def dirty(v):
        return isinstance(v, str) and ("null" in v or "负向:" in v or "/负向" in v)

    states = []

    # a. 复合兴趣拆分
    s = fresh()
    _, ok = S.parse_marker_into(s, "好的。\n【已纳入】专业=软件工程；兴趣=正向:写代码/负向:纯算法；目标=null；测评=未做")
    assert ok and s["state"]["major"] == "软件工程" \
        and s["state"]["interest"]["positive"] == "写代码" \
        and s["state"]["interest"]["negative"] == "纯算法", s["state"]
    states.append(s)

    # b. 全 null：不入库、无脏值字符串
    s = fresh()
    _, ok = S.parse_marker_into(s, "好的。\n【已纳入】兴趣=正向:null/负向:null；目标=null；测评=未做")
    assert s["state"]["interest"]["positive"] is None \
        and s["state"]["interest"]["negative"] is None, s["state"]
    states.append(s)

    # c. 老格式（分号分两个键）
    s = fresh()
    _, ok = S.parse_marker_into(s, "嗯。\n【已纳入】兴趣正向=喜欢；兴趣负向=不想")
    assert s["state"]["interest"]["positive"] == "喜欢" \
        and s["state"]["interest"]["negative"] == "不想", s["state"]
    states.append(s)

    # d. 标记行在倒数第 2 行（容错回看验证）：解析成功且末行文案保留
    s = fresh()
    body, ok = S.parse_marker_into(s, "回复正文。\n【已纳入】专业=软件工程；目标=null；测评=未做\n祝你顺利")
    assert ok and "祝你顺利" in body and "【已纳入】" not in body \
        and s["state"]["major"] == "软件工程", (body, s["state"])
    states.append(s)

    # e. 完全无标记：ok=False，state 不变
    s = fresh()
    before = json.dumps(s["state"], ensure_ascii=False)
    body, ok = S.parse_marker_into(s, "没有标记的普通回复。")
    assert ok is False and body == "没有标记的普通回复。" \
        and json.dumps(s["state"], ensure_ascii=False) == before, (body, ok)
    states.append(s)

    # 全局不变量：入库字符串值不得含 null / 负向: 脏值（None 字段保持 None，序列化为 null 属正常）
    for st in states:
        t = st["state"]
        for v in (t["major"], t["interest"]["positive"], t["interest"]["negative"], t["target"]):
            assert not dirty(v), v
    print("marker selftest: 5/5 通过，全局不变量通过")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "marker":
        marker_selftest()
    else:
        hit = 0
        for kind, msg in CASES:
            m = ask(msg)
            calls = m.get("tool_calls") or []
            hit += bool(calls)
            detail = "; ".join("%s(%s)" % (c["function"]["name"], c["function"]["arguments"]) for c in calls) \
                     or "未调用工具"
            print("[%s] %s | %s -> %s" % ("调用" if calls else "未调", kind, msg, detail))
        print("主动调用率: %d/%d" % (hit, len(CASES)))

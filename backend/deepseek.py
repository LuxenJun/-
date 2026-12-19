# -*- coding: utf-8 -*-
"""职途罗盘 · DeepSeek 客户端与工具循环（spec §3.5 / §5.1）

Key 管理约定（管理员指令 2026-12-12）：只按标准方式读取
os.environ["DEEPSEEK_API_KEY"]；缺失时启动即报明确错误，不做任何前缀补齐或静默兜底。
"""
import json
import os

import httpx

from kb import TOOLS, direction_evidence, dispatch_tool

API_URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-chat"
MAX_TOOL_ROUNDS = 4  # spec §5.1：工具循环上限 4 轮


class ChatUnavailable(Exception):
    """DeepSeek 超时 / 5xx → 前端统一提示，后端记日志，不暴露原始报错。"""


def require_key() -> str:
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise RuntimeError("DEEPSEEK_API_KEY 未设置：请在部署环境（systemd EnvironmentFile 或终端）配置后再启动")
    return key


def _post(messages: list, tools=None) -> dict:
    payload = {"model": MODEL, "messages": messages}
    if tools:
        payload["tools"] = tools
    try:
        resp = httpx.post(API_URL, json=payload,
                          headers={"Authorization": f"Bearer {require_key()}"},
                          timeout=httpx.Timeout(90.0))
    except (httpx.TimeoutException, httpx.TransportError) as e:
        raise ChatUnavailable(f"deepseek request failed: {type(e).__name__}") from e
    if resp.status_code >= 500:
        raise ChatUnavailable(f"deepseek {resp.status_code}")
    if resp.status_code == 401:
        raise RuntimeError("DEEPSEEK_API_KEY 无效或未授权（HTTP 401）")
    resp.raise_for_status()
    return resp.json()


def chat_with_tools(system: str, history: list, user_text: str, injected_note: str = None):
    """一轮对话：组装消息 → DeepSeek → 工具循环（≤4 轮）→ 返回 (回复正文, 本轮使用的工具名列表)。"""
    messages = [{"role": "system", "content": system}]
    if injected_note:
        messages.append({"role": "system", "content": injected_note})
    messages += history
    messages.append({"role": "user", "content": user_text})

    tools_used = []
    for _ in range(MAX_TOOL_ROUNDS):
        data = _post(messages, tools=TOOLS)
        msg = data["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            return msg.get("content", ""), tools_used
        messages.append({"role": "assistant", "content": msg.get("content") or "",
                         "tool_calls": calls})
        for c in calls:
            fn = c["function"]
            tools_used.append(fn["name"])
            result, _hitl = dispatch_tool(fn["name"], fn.get("arguments") or "{}")
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
    # 循环超限：强制收尾（spec §5.1）
    messages.append({"role": "system", "content": "工具循环已达上限，请基于已读内容直接回答，不要再调用工具。"})
    data = _post(messages, tools=None)
    return data["choices"][0]["message"].get("content", ""), tools_used


# ---------- v1.6 流式管线（管理员裁决 D1：协议统一 SSE，后端保留不流式回退路径） ----------

import json as _json  # noqa: E402


def _sse_stream_call(messages: list, tools=None):
    """DeepSeek stream=true 调用：yield ("delta", text)；return (content, tool_calls)。

    tool_calls 分片按 index 聚合；学生看到的增量只含 content。
    """
    payload = {"model": MODEL, "messages": messages, "stream": True}
    if tools:
        payload["tools"] = tools
    content_parts = []
    calls = {}
    headers = {"Authorization": f"Bearer {require_key()}", "Accept": "text/event-stream"}
    try:
        with httpx.stream("POST", API_URL, json=payload, headers=headers,
                          timeout=httpx.Timeout(90.0)) as resp:
            if resp.status_code != 200:
                detail = ""
                try:
                    detail = resp.read().decode("utf-8", "ignore")[:200]
                except Exception:
                    pass
                if resp.status_code == 401:
                    raise RuntimeError("DEEPSEEK_API_KEY 无效或未授权（HTTP 401）")
                raise ChatUnavailable(f"deepseek {resp.status_code} {detail}")
            for line in resp.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if chunk == "[DONE]":
                    break
                try:
                    obj = _json.loads(chunk)
                except _json.JSONDecodeError:
                    continue
                for choice in obj.get("choices", []):
                    delta = choice.get("delta") or {}
                    text = delta.get("content")
                    if text:
                        content_parts.append(text)
                        yield ("delta", text)
                    for tc in delta.get("tool_calls") or []:
                        idx = tc.get("index", 0)
                        slot = calls.setdefault(idx, {"id": "", "name": "", "args": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] = fn["name"]
                        if fn.get("arguments"):
                            slot["args"] += fn["arguments"]
    except (httpx.TimeoutException, httpx.TransportError) as e:
        raise ChatUnavailable(f"deepseek stream failed: {type(e).__name__}") from e
    ordered = [calls[i] for i in sorted(calls)]
    tool_calls = [{"id": c["id"] or f"call_{i}", "type": "function",
                   "function": {"name": c["name"], "arguments": c["args"]}}
                  for i, c in enumerate(ordered)] if ordered else []
    return "".join(content_parts), tool_calls


def run_turn(system: str, history: list, user_text: str, injected_note: str = None,
             mode: str = None, evidence: dict = None):
    """v1.6 统一工具循环生成器：yield ("delta"|"tool"|"hitl", payload)；return (全文, tools_used)。

    - mode="stream"：DeepSeek 流式，delta 逐块；工具执行前 yield ("tool", {tool, arg})；
      dispatch_tool 检出候选时 yield ("hitl", 载荷)。
    - mode="plain"（回退）：一次性调用，整段文本作为单个 ("delta", 全文) 发出——
      前端协议不变（管理员 D1 约束 4）。
    模式开关由 main.py 传入（环境变量 COMPASS_CHAT_MODE，默认 stream）。
    """
    if mode is None:
        mode = os.environ.get("COMPASS_CHAT_MODE", "stream")
    messages = [{"role": "system", "content": system}]
    if injected_note:
        messages.append({"role": "system", "content": injected_note})
    messages += history
    messages.append({"role": "user", "content": user_text})

    tools_used = []
    full_text = ""
    for _ in range(MAX_TOOL_ROUNDS):
        if mode == "stream":
            content, calls = yield from _sse_stream_call(messages, tools=TOOLS)
        else:
            data = _post(messages, tools=TOOLS)
            msg = data["choices"][0]["message"]
            content, calls = msg.get("content", ""), (msg.get("tool_calls") or [])
            if content:
                yield ("delta", content)
        full_text += content or ""  # 累计各轮正文：历史/解析与流式展示保持一致
        if not calls:
            break
        messages.append({"role": "assistant", "content": content or "", "tool_calls": calls})
        for c in calls:
            fn = c["function"]
            arg = fn.get("arguments") or "{}"
            if fn["name"] == "ask_user":
                # HITL 提问工具（v1.7，Trae 形态）：转 hitl 事件并终止本轮，等学生在卡片上回答
                tools_used.append("ask_user")
                try:
                    q = _json.loads(arg)
                except _json.JSONDecodeError:
                    q = {}
                payload = {
                    "kind": "question",
                    "question": str(q.get("question", ""))[:120],
                    "options": [{"label": str(o.get("label", ""))[:40],
                                 "description": (str(o.get("description", ""))[:80] or None)}
                                for o in q.get("options", []) if isinstance(o, dict)][:8],
                    "allow_custom": True,
                    "input_hint": (str(q.get("input_hint", ""))[:60] or None),
                    "multi": bool(q.get("multi", False)),
                }
                yield ("hitl", payload)
                return full_text, tools_used
            if fn["name"] == "quiz_group":
                # v1.10 测评出题卡：转 quiz hitl 并终止本轮，等学生整组作答
                tools_used.append("quiz_group")
                try:
                    q = _json.loads(arg)
                except _json.JSONDecodeError:
                    q = {}
                payload = {
                    "kind": "quiz",
                    "round_no": int(q.get("round_no", 1)),
                    "items": [str(it.get("text", ""))[:60] for it in q.get("items", [])
                              if isinstance(it, dict)][:6],
                }
                yield ("hitl", payload)
                return full_text, tools_used
            try:
                arg_shown = _json.loads(arg)
                arg_shown = arg_shown.get("major_name") or arg_shown.get("direction_key") or arg
            except Exception:
                arg_shown = arg
            yield ("tool", {"tool": fn["name"], "arg": str(arg_shown)})
            tools_used.append(fn["name"])
            result, hitl = dispatch_tool(fn["name"], arg)
            if evidence is not None and fn["name"] == "read_direction":
                refs = direction_evidence(result)
                evidence.update(refs)
                if refs:
                    result += "\n\n可展示的统计引用（仅可独立成行使用下列标记，服务端会替换）：\n"
                    result += "\n".join(f"【招聘统计:{key}】" for key in refs)
            if hitl:
                yield ("hitl", hitl)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
    else:
        messages.append({"role": "system",
                         "content": "工具循环已达上限，请基于已读内容直接回答，不要再调用工具。"})
        if mode == "stream":
            tail, _ = yield from _sse_stream_call(messages, tools=None)
        else:
            data = _post(messages, tools=None)
            tail = data["choices"][0]["message"].get("content", "")
            yield ("delta", tail)
        full_text += tail or ""
    return full_text, tools_used


def complete_marker(system: str, history: list, user_text: str, injected_note: str,
                    draft: str) -> str:
    """出卡轮（ask_user/quiz_group）正文漏写状态标记时的补全调用：只要求模型补一行【已纳入】。"""
    messages = [{"role": "system", "content": system}]
    if injected_note:
        messages.append({"role": "system", "content": injected_note})
    messages += history
    messages.append({"role": "user", "content": user_text})
    if draft:
        messages.append({"role": "assistant", "content": draft})
    messages.append({"role": "user", "content": (
        "上面这段回复末尾漏了状态标记行。请只输出这一行，不要输出其他任何内容，格式："
        "【已纳入】专业=<专业名或null>；兴趣=正向:<内容>/负向:<内容>或null；目标=<目标职业或null>；测评=<未做/已做，结果摘要>。"
        "按系统规则处理学生明确撤回：对应字段写 clear，只撤部分则写剩余的有效内容；不要用 null 表示撤回。"
    )})
    data = _post(messages, tools=None)
    return (data["choices"][0]["message"].get("content") or "").strip()


# ---------- v1.25 P1 识图（需求文档 v4 §2.4；调用格式按官方 API Reference 核实 2026-12-17） ----------

_VISION_MODEL = os.environ.get("COMPASS_VISION_MODEL", "deepseek-flash")


def describe_image(b64: str, mime: str) -> str:
    """单次调用把图片转为中文文字描述（非流式、关思考：预处理用途，快且省）。

    格式依据官方 Chat Completions API：user content 为分段数组，image_url.url 支持
    data:image/...;base64,...（JPEG/PNG/GIF/WebP）；模型 deepseek-flash——实验视觉名
    deepseek-v4-flash-vision-exp 已退役、由 flash 承接（官方文档原文口径）。
    """
    payload = {
        "model": _VISION_MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                {"type": "text", "text": "请用中文客观描述这张图片的内容：若含文字（如课程表、成绩单、"
                                        "证书、聊天截图、海报），逐段转写出来；若是场景照片，说明主体与场景；"
                                        "只输出描述本身，不要寒暄、不要复述指令。"},
            ],
        }],
        "thinking": {"type": "disabled"},
        "max_tokens": 2000,
    }
    try:
        resp = httpx.post(API_URL, json=payload,
                          headers={"Authorization": f"Bearer {require_key()}"},
                          timeout=httpx.Timeout(90.0))
    except (httpx.TimeoutException, httpx.TransportError) as e:
        raise ChatUnavailable(f"deepseek vision failed: {type(e).__name__}") from e
    if resp.status_code >= 500:
        raise ChatUnavailable(f"deepseek vision {resp.status_code}")
    if resp.status_code == 401:
        raise RuntimeError("DEEPSEEK_API_KEY 无效或未授权（HTTP 401）")
    resp.raise_for_status()
    msg = ((resp.json().get("choices") or [{}])[0].get("message") or {})
    if msg.get("refusal"):  # 官方字段：图片未过内容安全时点名拒绝
        raise ChatUnavailable("image refused by content filter")
    return msg.get("content") or ""

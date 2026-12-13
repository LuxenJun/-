# -*- coding: utf-8 -*-
"""职途罗盘 · DeepSeek 客户端与工具循环（spec §3.5 / §5.1）

Key 管理约定（管理员指令 2026-12-12）：只按标准方式读取
os.environ["DEEPSEEK_API_KEY"]；缺失时启动即报明确错误，不做任何前缀补齐或静默兜底。
"""
import json
import os

import httpx

from kb import TOOLS, dispatch_tool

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
            result = dispatch_tool(fn["name"], fn.get("arguments") or "{}")
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
    # 循环超限：强制收尾（spec §5.1）
    messages.append({"role": "system", "content": "工具循环已达上限，请基于已读内容直接回答，不要再调用工具。"})
    data = _post(messages, tools=None)
    return data["choices"][0]["message"].get("content", ""), tools_used

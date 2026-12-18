# -*- coding: utf-8 -*-
"""职途罗盘 · FastAPI 入口（spec §5 API 规格）

正式接口：POST /api/chat、GET /api/session/{id}、POST /api/reset
调试接口：POST /api/tool —— 直接调用工具层，供 curl 验证（不依赖 DeepSeek 调用）。
启动行为：startup 时校验 DEEPSEEK_API_KEY，缺失即报错退出（fail fast，无兜底）。
"""
import json
import logging
import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import deepseek
import prompt
import session
from kb import KB_ROOT, DIRECTIONS, MAJORS, dispatch_tool

log = logging.getLogger("compass")
logging.basicConfig(level=logging.INFO)

app = FastAPI(title="职途罗盘", version="0.1.0")


@app.on_event("startup")
def _check_env():
    deepseek.require_key()  # 缺失 → RuntimeError，服务启动失败


# ---------- 请求/响应模型 ----------


class ChatRequest(BaseModel):
    session_id: str
    message: str


class ChatResponse(BaseModel):
    reply: str
    state: dict
    tools_used: list
    error: str = None


class ToolRequest(BaseModel):
    name: str
    arguments: dict


class ResetRequest(BaseModel):
    session_id: str


class RewindRequest(BaseModel):
    session_id: str
    to_index: int


class RestoreRequest(BaseModel):
    session_id: str
    messages: list


# ---------- 正式接口 ----------


def _format_reminder(st: dict) -> str:
    """本轮格式提醒（临时注入通道，不进 history）：当前已纳入值 + 末行必须重写标记行。"""
    interest = st.get("interest") or {}
    assessment = st["assessment"]["types"] if st["assessment"].get("done") else "未做"
    return (
        f"【本轮格式提醒】当前已纳入：专业={st.get('major') or 'null'}；"
        f"兴趣=正向:{interest.get('positive') or 'null'}/负向:{interest.get('negative') or 'null'}；"
        f"目标={st.get('target') or 'null'}；测评={assessment}。\n"
        "本轮回复最后一行必须重新完整输出【已纳入】行，未变化项照抄，未知项写 null。"
        "若本轮调用 ask_user 或 quiz_group 发出卡片，卡片前正文的最后一行也必须输出【已纳入】行。"
    )


@app.post("/api/chat")
def chat(req: ChatRequest):
    """v1.6：SSE 流式端点。事件五种：delta / tool / hitl / done / error（管理员 D1 约束 1）。

    断流必发 error（约束 5）；收尾逻辑（标记解析/降级计数/入历史）在 done 前完成。
    v1.13：测评进行中时先走状态机——作答/终止消息不进入模型。
    """
    # v1.28：4000→32000——附件轮 3 个附件（各约 3000 字提取文本）+ 正文轻松超旧上限，
    # 超限返回 bad_request 曾被前端误显示为「服务暂时不可用」（32k 字符 ≈ 16k token，仍在模型上下文内）
    if not req.session_id or len(req.session_id) > 64 or not req.message or len(req.message) > 32000:
        return StreamingResponse(_error_stream("bad_request"), media_type="text/event-stream")

    sess = session.get_or_create(req.session_id)

    # ---------- v1.13 测评状态机：组间零模型参与（后端出题、计分，模型只在结算时解读） ----------
    if (sess.get("quiz") or {}).get("active"):
        m = _QUIZ_ANSWER_RE.search(req.message.strip())
        if m:
            scores = _parse_quiz_answers(m.group(2))
            if scores:
                g1 = m.group(1)
                round_no = _CN_NUM[g1] if g1 in _CN_NUM else int(g1)
                sess["quiz"]["rounds"][round_no] = scores
                session.persist_all()  # v1.34：作答记账后即时落盘——SSE 流中断（断连/代理掐断）不再丢作答
                nxt = round_no + 1
                if nxt <= 6:
                    return _quiz_card_response(req, sess, nxt)   # 直接出下一组卡，不调模型
                return _model_stream_response(req, sess, _quiz_settle(sess))  # 答满 36 题：结算后模型解读
        if "终止测评" in req.message:
            return _model_stream_response(req, sess, _quiz_settle(sess))      # 终止：结算后模型解读

    return _model_stream_response(req, sess, None)


def _model_stream_response(req: ChatRequest, sess: dict, extra_note):
    system = prompt.build_system(sess)

    # 格式提醒 + 上轮候选清单（hitl 编号映射）+ v1.13 测评结算注入 拼接
    parts = []
    if extra_note:
        parts.append(extra_note)
    last_hitl = sess.pop("last_hitl", None)
    if last_hitl:
        lines = ["【上一轮系统向你发起的选择（编号按此对应）】"]
        if last_hitl.get("question"):
            lines.append(f"问题：{last_hitl['question']}")
        for i, opt in enumerate(last_hitl.get("options", []), start=1):
            name = opt.get("key") or opt.get("label") or ""
            desc = opt.get("description")
            if opt.get("jd_count") is not None:
                extra = f"（{opt['jd_count']} 条）"
            elif desc:
                extra = f"（{desc}）"
            else:
                extra = ""
            lines.append(f"{i}. {name}{extra}")
        lines.append("学生可能点选编号选项（消息形如「我选择：2 <名称>」），也可能跳过（「跳过这个选择」）或自定义回答，按消息内容理解并继续流程。")
        parts.append("\n".join(lines))
    parts.append(_format_reminder(sess["state"]))
    injected_note = "\n\n".join(parts)

    def sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    def stream():
        gen = deepseek.run_turn(system, sess["history"], req.message,
                                 injected_note=injected_note)
        reply = ""
        tools_used = []
        try:
            while True:
                ev, payload = next(gen)
                if ev == "delta":
                    reply += payload
                    yield sse("delta", {"text": payload})  # 事件 data 统一为对象
                else:
                    if ev == "hitl":
                        if payload.get("kind") == "quiz":
                            # v1.13：题目后端权威化（忽略模型传的 items），并激活状态机
                            payload["items"] = quiz_round_items(max(1, int(payload.get("round_no", 1) or 1)))
                            sess.setdefault("quiz", {"active": False, "rounds": {}})["active"] = True
                        else:
                            sess["last_hitl"] = payload  # 缓存候选，下轮注入编号映射
                    yield sse(ev, payload)
        except StopIteration as e:
            reply, tools_used = e.value
        except deepseek.ChatUnavailable as e:
            log.warning("chat unavailable: %s", e)
            yield sse("error", {"error": "service_unavailable"})
            return
        except GeneratorExit:
            # v1.8 停止任务：客户端断开（点停止/关页），半截回复剥离标记后入历史，保证轮次成对
            if reply:
                try:
                    body, _ = session.parse_marker_into(sess, reply)
                    session.append_round(sess, req.message, body or "（已停止）")
                    session.persist_all()  # v1.23 组合2：断开半截轮也要落盘
                except Exception:
                    pass
            raise
        except Exception as e:  # 断流/未知异常必发 error，不卡死（约束 5）
            log.warning("chat stream error: %s", type(e).__name__)
            yield sse("error", {"error": "service_unavailable"})
            return

        body, marker_ok = session.parse_marker_into(sess, reply)
        if not marker_ok:
            # 模型漏写/写错位置时补一次只输出标记的调用，避免状态丢失
            try:
                mline = deepseek.complete_marker(system, sess["history"], req.message,
                                                 injected_note, reply)
                _, marker_ok = session.parse_marker_into(sess, mline)
            except Exception as e:
                log.warning("marker complete failed: %s", type(e).__name__)
        session.append_round(sess, req.message, body)
        session.persist_all()  # v1.23 组合2：每轮收尾落盘（原子写）

        state = session.view_state(req.session_id) or {}
        if not marker_ok:
            state["marker_ok"] = False
        yield sse("done", {"state": state, "tools_used": tools_used})

    return StreamingResponse(_heartbeat_wrap(stream()), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _error_stream(code: str):
    yield f"event: error\ndata: {json.dumps({'error': code}, ensure_ascii=False)}\n\n"


# ---------- v1.13 测评状态机辅助 ----------
import re as _re  # noqa: E402
from kb import QUIZ_TYPES, quiz_round_items  # noqa: E402

_QUIZ_ANSWER_RE = _re.compile(r"测评第([1-6一二三四五六])组(?:作答|答题)[：:]\s*(.+)$")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6}
# v1.34：match→search（容许前后自由文本）、全/半角冒号、作答/答题、中文组号——手打变体不再漏拦进模型轮


def _parse_quiz_answers(s: str):
    """解析「1③ 2② 3④ …」为 [6 个 1-4 分]；格式不合法返回 None。"""
    scores = []
    for p in s.replace("，", " ").split():
        mm = _re.match(r"^([1-6])([①②③④])$", p.strip())
        if not mm:
            return None
        scores.append("①②③④".index(mm.group(2)) + 1)
    return scores if len(scores) == 6 else None


def _quiz_settle(sess: dict) -> str:
    """结算（终止或答满）：只计答满 6 题的组，按型平均，关闭状态机，返回注入文本。"""
    quiz = sess.get("quiz") or {"active": False, "rounds": {}}
    quiz["active"] = False
    full = {no: v for no, v in (quiz.get("rounds") or {}).items() if v}
    per_type = {t: [] for t in QUIZ_TYPES}
    for no, scores in sorted(full.items()):
        for i, t in enumerate(QUIZ_TYPES):
            if i < len(scores):
                per_type[t].append(scores[i])
    quiz["rounds"] = {}
    n_items = sum(len(v) for v in per_type.values())
    sess["state"]["assessment"] = {"done": True, "answered": n_items,
                                    "types": "未形成有效结果" if n_items == 0 else "结算中"}
    if n_items == 0:
        return ("【系统测评结果】无有效作答（没有任何答满 6 题的完整组）。"
                "请如实告知学生测评数据不足，回到四步流程继续。")
    avgs = {t: round(sum(v) / len(v), 2) for t, v in per_type.items() if v}
    ranked = sorted(avgs.items(), key=lambda kv: (-kv[1], kv[0]))
    main_t, sub_t = ranked[0][0], ranked[1][0]
    sess["state"]["assessment"] = {"done": True, "answered": n_items,
                                    "types": f"主{main_t}、次{sub_t}"}
    lines = ["【系统通知｜测评托管状态（v1.15）】",
             "本会话测评期间：题目卡由系统直接向学生发出、学生在卡片上作每组的作答也由系统直接接收并计分——你未参与任何组间轮次，这是正常的托管状态，**不要反问或怀疑数据**；上文历史中的「[系统]」开头的消息就是这些自动动作的记录。系统已完成计分：",
             f"有效作答：{len(full)} 组共 {n_items} 题（不足 12 题时可靠性有限，须向学生说明）。",
             "各型均分：" + "，".join(f"{t}={v}" for t, v in ranked) + "。",
             f"主类型：{main_t}（{avgs[main_t]}）；次类型：{sub_t}（{avgs[sub_t]}）。",
             "请直接基于上述结果向学生解读：主/次类型含义与对应方向（按既定映射）、下一步建议；不要重新逐题计分，不要让用户选择口径（通俗表述，禁内部术语）。"]
    return "\n".join(lines)


def _quiz_card_response(req: ChatRequest, sess: dict, round_no: int):
    """v1.13 纯卡片轮：后端直接出下一组题卡（SSE：hitl + done），不调用模型。

    v1.15：把「系统已发卡」写入 history 占位，让模型后续轮次知道测评托管动作发生过。
    """
    def sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    def stream():
        yield sse("hitl", {"kind": "quiz", "round_no": round_no,
                           "items": quiz_round_items(round_no)})
        # v1.15：作答与系统动作入历史（模型后续能看见测评轨迹，防止“只发过两组”类错位）
        try:
            session.append_round(sess, req.message, f"[系统] 已向学生发出第 {round_no} 组测评题卡（共 6 题），等待作答。")
            session.persist_all()  # v1.23 组合2：托管动作也落盘
        except Exception:
            pass
        state = session.view_state(req.session_id) or {}
        yield sse("done", {"state": state, "tools_used": ["quiz_group"]})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/session/{sid}")
def get_session(sid: str):
    state = session.view_state(sid)
    if state is None:
        raise HTTPException(status_code=404, detail="not_found")  # v1.16 对齐 spec §5.2
    sess = session.get(sid)
    turns = (len(sess["history"]) // 2) if sess else 0
    return {"state": state, "turns": turns}  # v1.17：turns 供前端对齐回退索引


@app.post("/api/reset")
def reset(req: ResetRequest):
    session.reset(req.session_id)
    session.persist_all()  # v1.23 组合2：重置即落盘（磁盘上同步移除该会话）
    return {"ok": True}


@app.post("/api/rewind")
def rewind(req: RewindRequest):
    """v1.8 对话回退：删第 to_index（0 基）条用户消息及之后全部，恢复该轮前状态快照。"""
    sess = session.get(req.session_id)
    if sess is None:
        return {"ok": False, "error": "not_found"}
    user_text = session.rewind(sess, req.to_index)
    if user_text is None:
        return {"ok": False, "error": "bad_index"}
    session.persist_all()  # v1.23 组合2：回退后落盘（重启不复活已回退轮次）
    state = session.view_state(req.session_id) or {}
    return {"ok": True, "user_text": user_text, "state": state}


# ---------- v1.30 档案复活（F2 记忆）：本地历史一次性回传重建服务端会话（管理员 15:26 授权推翻 v4 D3/D6 的「404 仅回看」拍板） ----------


@app.post("/api/restore")
def restore(req: RestoreRequest):
    """死会话复活：前端把本地档案原文回传，服务端重建会话上下文后可继续聊。

    与被否的 A 路线（逐轮回传历史）不同：这是一次性有界恢复（≤最近 24 轮、
    每条≤4000 字），不随常规轮次发生。四项画像不回传——下一轮【已纳入】
    标记机制会从对话内容自动重建状态。
    """
    if not req.session_id or len(req.session_id) > 64:
        return {"ok": False, "error": "bad_request"}
    existing = session.get(req.session_id)
    if existing and existing.get("history"):
        return {"ok": False, "error": "exists"}  # 服务器已有该会话数据：走常规续聊，不覆盖
    import copy as _copy  # noqa: E402
    msgs = []
    for m in (req.messages or [])[:600]:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = str(m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            msgs.append({"role": role, "content": content[:4000]})
    if not msgs:
        return {"ok": False, "error": "empty"}
    msgs = msgs[-(session.MAX_ROUNDS * 2):]  # 与滑动窗口同口径：只回建最近 24 轮
    sess = session.get_or_create(req.session_id)
    sess["history"] = msgs
    sess["snapshots"] = [_copy.deepcopy(sess["state"]) for _ in range(len(msgs) // 2)]
    session.persist_all()  # 复活结果立即落盘：重启不丢
    return {"ok": True, "turns": len(msgs) // 2, "state": session.view_state(req.session_id) or {}}


# ---------- 调试接口（spec §5 v1.4：curl 验证工具层）----------


@app.post("/api/tool")
def tool(req: ToolRequest):
    if not os.getenv("ENABLE_DEBUG_TOOL"):
        raise HTTPException(status_code=404, detail="not_found")
    result, _hitl = dispatch_tool(req.name, json.dumps(req.arguments, ensure_ascii=False))
    return {"result": result}


# ---------- v1.23 组合2：启动时恢复落盘会话（追加第二个 startup 事件，不动旧函数） ----------


@app.on_event("startup")
def _restore_sessions():
    n = session.load_all()
    if n >= 0:
        log.info("compass sessions restored from disk: %s", n)
    else:
        log.warning("compass sessions file corrupted -> renamed .corrupt-*, starting empty")


# ---------- v1.23 F1 附件上传（P0 文本类白名单；识图 P1 见需求文档 v4 §2.4 降级线） ----------

import io as _io  # noqa: E402
import base64 as _base64  # noqa: E402
import hashlib as _hashlib  # noqa: E402
import html as _html  # noqa: E402
import zipfile as _zipfile  # noqa: E402
from urllib.parse import unquote as _unquote  # noqa: E402
from fastapi import Request as _Request  # noqa: E402

_UPLOAD_MAX_BYTES = 2 * 1024 * 1024
_UPLOAD_MAX_CHARS = 3000
_UPLOAD_EXT_KIND = {".txt": "text", ".md": "text", ".csv": "text", ".pdf": "pdf", ".docx": "docx",
                   ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".gif": "image"}
_IMG_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}

try:
    from pypdf import PdfReader as _PdfReader  # noqa: E402
    _PDF_OK = True
except Exception:  # 轮子未装不影响启动：pdf 上传报明确错误即可
    _PDF_OK = False


def _upload_sanitize_name(raw: str) -> str:
    name = (raw or "").replace("\\", "/").split("/")[-1].strip()
    return name[:80] or "unnamed"


def _upload_decode_text(data: bytes) -> str:
    for enc in ("utf-8", "gbk"):  # 学生本地 txt 常见 GBK 编码，优先严格尝试再回退
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _upload_extract_docx(data: bytes) -> str:
    """纯内存解析（stdlib zipfile+XML，零新增依赖、不落盘）。

    说明：v4 原拟 docx2txt，但 docx2txt.process 需要文件路径→要写临时文件，
    违反 v4 自身「内存解析不落盘」；stdlib 方案同时满足两条，偏差已记录 spec。
    """
    with _zipfile.ZipFile(_io.BytesIO(data)) as z:
        xml = z.read("word/document.xml").decode("utf-8", "ignore")
    xml = xml.replace("</w:p>", "\n")
    text = _re.sub(r"<[^>]+>", "", xml)
    return _html.unescape(text)


def _upload_extract_pdf(data: bytes) -> str:
    if not _PDF_OK:
        raise RuntimeError("pypdf_not_installed")
    reader = _PdfReader(_io.BytesIO(data))
    parts = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n".join(parts)


# ---------- v1.29 扫描件 PDF 兜底：文字层为空 → 抽内嵌页面图片 → 复用视觉接口转写 ----------

_SCAN_MAX_IMAGES = 4       # 单份 PDF 最多转写的页面图片数（控成本：约 4×0.001 元）
_SCAN_MIN_BYTES = 10 * 1024  # 跳过 logo/装饰小图，扫描页通常是几百 KB 的整页 JPEG


class _ScanUnavailable(Exception):
    """扫描件兜底时视觉接口不可用（区别于 no_text，前端提示用户可截图后按图片上传）。"""


def _upload_page_jpegs(page):
    """免 Pillow 直取页面 XObject 里的 DCTDecode JPEG 原始字节（扫描件主流编码）。

    走 pypdf 低层 Resources/XObject 字典（page.images 属性依赖 Pillow，生产 venv 无 Pillow
    会 ImportError——实测验证）；非 JPEG 编码（CCITT/Flate-PNG）跳过，视觉接口只收 JPEG。
    """
    try:
        res = page.get("/Resources") or {}
        xobj = res.get_object().get("/XObject")
        if not xobj:
            return []
        xobj = xobj.get_object()
        out = []
        for name in xobj:
            try:
                obj = xobj[name].get_object()
                if obj.get("/Subtype") != "/Image" or obj.get("/Filter") not in ("/DCTDecode", ["/DCTDecode"]):
                    continue
                stream = obj.get_data()  # DCTDecode 流原样即 JPEG 文件字节
                if stream:
                    out.append(stream)
            except Exception:
                continue
        return out
    except Exception:
        return []


def _upload_pdf_scan_fallback(reader) -> str:
    """逐页抽内嵌 JPEG（免 Pillow），调视觉转写。

    已转写成功的页保留部分结果；中途视觉接口故障：有部分结果就用部分，全无则抛 _ScanUnavailable。
    """
    seen = set()
    texts = []
    for page in reader.pages:
        if len(texts) >= _SCAN_MAX_IMAGES:
            break
        for data in _upload_page_jpegs(page):
            if len(texts) >= _SCAN_MAX_IMAGES:
                break
            if not data or len(data) < _SCAN_MIN_BYTES:
                continue
            key = _hashlib.md5(data).hexdigest()
            if key in seen:  # 扫描仪常跨页复用同一张图，去重防空转
                continue
            seen.add(key)
            try:
                texts.append(deepseek.describe_image(_base64.b64encode(data).decode("ascii"), "image/jpeg"))
            except deepseek.ChatUnavailable:
                if texts:
                    break  # 已有部分转写：用部分结果
                raise
    return "\n\n".join(t for t in texts if t and t.strip())


def _upload_extract_pdf_smart(data: bytes) -> str:
    """文字层优先；提不到字（扫描件）走内嵌图片视觉转写兜底。"""
    text = _upload_extract_pdf(data)
    if text and text.strip():
        return text
    try:
        reader = _PdfReader(_io.BytesIO(data))
    except Exception:
        return text  # 兜底阶段也打不开：上层按 parse_failed 报
    try:
        scanned = _upload_pdf_scan_fallback(reader)
    except deepseek.ChatUnavailable:
        raise _ScanUnavailable() from None
    return scanned if scanned.strip() else text


@app.post("/api/upload")
async def upload_file(request: _Request):
    """v1.25 F1：原始字节上传，X-Filename 头携带文件名（免 python-multipart 新增依赖）。

    白名单 + 2MB 上限 + 纯内存解析不落盘；文本类返回提取文本、图片经 DeepSeek 视觉接口
    转为中文描述（v1.25 P1 提前落地：管理员要求粘贴图片可用）；均约 3000 字截断。
    """
    name = _upload_sanitize_name(_unquote(request.headers.get("x-filename", "")))  # 前端按 encodeURIComponent 发送
    kind = _UPLOAD_EXT_KIND.get(os.path.splitext(name)[1].lower())
    if not kind:
        return {"ok": False, "error": "unsupported_type"}
    data = await request.body()
    if not data:
        return {"ok": False, "error": "empty_file"}
    if len(data) > _UPLOAD_MAX_BYTES:
        return {"ok": False, "error": "too_large"}
    try:
        if kind == "text":
            text = _upload_decode_text(data)
        elif kind == "image":
            ext = os.path.splitext(name)[1].lower()
            text = deepseek.describe_image(_base64.b64encode(data).decode("ascii"),
                                            _IMG_MIME.get(ext) or "image/png")
        elif kind == "pdf":
            text = _upload_extract_pdf_smart(data)
        else:
            text = _upload_extract_docx(data)
    except deepseek.ChatUnavailable:
        log.warning("vision describe failed")
        return {"ok": False, "error": "vision_unavailable"}
    except _ScanUnavailable:
        log.warning("pdf scan fallback vision unavailable")
        return {"ok": False, "error": "scan_unavailable",
                "hint": "这是没有文字层的扫描件 PDF，识别服务暂不可用；可把页面截图后按图片上传"}
    except RuntimeError:
        if kind == "pdf":
            return {"ok": False, "error": "pdf_unavailable"}
        log.warning("vision key/auth failed")
        return {"ok": False, "error": "vision_unavailable"}
    except Exception:
        return {"ok": False, "error": "parse_failed"}
    if not text or not text.strip():
        hint = ("PDF 没有文字层（扫描件），也没抽到可识别的页面图；可把页面截图后按图片上传"
                if kind == "pdf" else "可能是扫描图片型文件，提取不到文字")
        return {"ok": False, "error": "no_text", "hint": hint}
    truncated = False
    if len(text) > _UPLOAD_MAX_CHARS:
        text = text[:_UPLOAD_MAX_CHARS] + "\n…（原文过长，已截断）"
        truncated = True
    return {"ok": True, "filename": name, "kind": kind, "size": len(data),
            "text": text, "truncated": truncated}


# ---------- 同源静态托管（节点③：必须挂在所有 /api/* 路由定义之后，否则接口全 404）----------
from fastapi.staticfiles import StaticFiles  # noqa: E402

_FRONTEND = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend"))
app.mount("/", StaticFiles(directory=_FRONTEND, html=True), name="frontend")


# ---------- v1.19 流式心跳保活（预防性加固：静默窗口防代理/网关空闲超时掐断） ----------

import queue as _queue  # noqa: E402
import threading as _threading  # noqa: E402

_HEARTBEAT_SEC = float(os.environ.get("COMPASS_HEARTBEAT_SEC", "15") or 0)
_HEARTBEAT_FRAME = ": ping\n\n"  # SSE 标准注释行：现有前端解析器 ev=data 均空、无匹配分支，零改动兼容


def _heartbeat_wrap(src_gen, interval: float = None):
    """v1.19：把同步 SSE 生成器包成带心跳的生成器（追加式，旧 stream() 逻辑一字不改）。

    - src_gen 交 worker 线程迭代，帧经无界队列转发；主泵 queue.get(timeout=interval)
      超时（静默窗口：首字延迟/工具轮间隙/marker 补全）即 yield 心跳注释行。
    - 客户端断开（GeneratorExit）：置 abort 标志，worker 在下一个安全迭代点
      close src_gen——旧 stream() 的 GeneratorExit 分支（半截回复入历史）在
      worker 线程内原样执行，入历史逻辑仍单点无双写。
    - interval<=0 时退化为直接透传（COMPASS_HEARTBEAT_SEC=0 可整体关闭）。
    """
    if interval is None:
        interval = _HEARTBEAT_SEC
    if interval <= 0:
        yield from src_gen
        return

    q = _queue.Queue()
    _done = object()
    abort = _threading.Event()

    def _worker():
        try:
            for frame in src_gen:
                if abort.is_set():
                    break
                q.put(frame)
        finally:
            if abort.is_set():  # 客户端已断开：close 触发旧生成器 GeneratorExit 分支（半截入历史）
                try:
                    src_gen.close()
                except Exception:
                    pass
            q.put(_done)  # 主泵不悬等

    _threading.Thread(target=_worker, daemon=True).start()
    try:
        while True:
            try:
                item = q.get(timeout=interval)
            except _queue.Empty:
                yield _HEARTBEAT_FRAME
                continue
            if item is _done:
                return
            yield item
    finally:
        abort.set()  # 主泵被 close（断开/停止）或正常 return：通知 worker 收尾

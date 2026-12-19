# 职途罗盘 Career Compass

> 面向大学生的职业方向定位智能体：把「学校教了什么」「市场要什么」「你想做什么」三件事对齐，给出可解释的职业方向、技能差距与学习路径。

参赛项目：2026 湖南工业大学 TeleAgent 人工智能创新大赛 · 学生通用赛道（编号 TY2026-031）

> 实现基线：前端工作区 v1.46（含 Esc 停止生成）。工作区后端另有未提交的招聘统计核验和参考信息撤回逻辑，不代表线上已部署。

---

## 它解决什么问题

大学生常见的困境不是「不努力」，而是「不知道该往哪努力」：学了一堆课，不知道能对应什么岗位；看到招聘要求，不知道自己差在哪。

职途罗盘用一条公式来回答：

```
库1 学校教了什么  ×  库2 市场要什么  ×  库3 学生想做什么  →  可解释的职业方向
```

三库交集之外的部分，就是技能差距；补齐差距的步骤，就是学习路径。

## 主要能力

- **对话式引导**：通过自然对话逐步收集专业、兴趣、目标，不填长表单；状态条只显示已提供的字段
- **RIASEC 兴趣测评**：6 组共 36 题，后端状态机托管出题与计分（12 题起步、可继续到 36 题），模型只负责结果解读
- **方向匹配**：47 个职业方向（40 个带独立数据分片），每条结论可溯源到具体 JD
- **技能差距与学习路径**：对照目标方向的真实岗位要求，列出待补能力
- **附件解析**：支持 txt / md / csv / pdf / docx 与图片（png / jpg / jpeg / webp / gif）；无文字层的扫描件 PDF 会抽取页面图片转写；单件 2MB、每轮最多 3 件、每件约 3000 字截断，纯内存解析不落盘
- **会话记忆**：后端把会话落盘到 `data/sessions.json`（重启不丢），浏览器另有本地档案用于回看与「恢复上下文」；对话页左栏常驻会话列表，右侧提供话题导航
- **数据可查**：内置数据样例页（含三库原始文件预览与知识库下载），结论可逐条核对出处

会话边界：档案支持保存、回看和恢复上下文，但没有档案导出按钮或 API；复制单条消息和下载知识库 ZIP 均不是档案导出。

## 技术栈

| 层 | 选型 |
|---|---|
| 前端 | 纯 HTML / CSS / JavaScript，无框架、无构建步骤 |
| 后端 | Python 3.12 + FastAPI + uvicorn |
| 模型 | DeepSeek Chat API（流式 SSE）+ DeepSeek 视觉接口（附件图片/扫描件转写，默认 `deepseek-flash`） |
| 知识库 | 本地 Markdown / CSV 分片，启动时建索引，无向量库 |
| 会话存储 | 进程内状态 + `backend/data/sessions.json` 原子落盘（可由 `COMPASS_DATA_DIR` 改目录） |
| 部署 | Nginx 静态托管 + 反向代理，systemd 守护 |

刻意不引入向量库、本地模型与重型依赖——在 2 核 2G 的机器上，这套方案内存占用可控且行为可解释。

## 目录结构

```
career-compass/
├── frontend/              # 静态页面，由 Nginx 直接托管
│   ├── index.html         # 首页（含新手引导轮播，?tour=1 触发）
│   ├── chat.html          # 对话页（左栏会话列表 + 话题导航 + 附件 + 复制）
│   ├── about.html         # 数据口径与边界说明
│   ├── preview.html       # 数据样例（三库节选 + 明细预览 + 下载）
│   ├── assets/            # 样式、图片、samples.js（示例提问单一数据源）
│   ├── data/              # 前端读取的统计表
│   └── download/          # 知识库下载包
├── backend/
│   ├── main.py            # FastAPI 入口，SSE / 上传 / 恢复 / 回退等接口
│   ├── prompt.py          # 系统提示词组装
│   ├── deepseek.py        # 模型调用与工具协议（含视觉接口）
│   ├── kb.py              # 知识库索引与三级反查、工具 schema
│   ├── session.py         # 会话状态、24 轮窗口、落盘与恢复
│   ├── data/              # 运行时会话落盘（git 忽略）
│   └── requirements.txt
├── kb_upload/             # 知识库原始分片（只读）
└── spec.md                # 实现规格与演进记录
```

## 本地运行

**启动前**：`prompt.py` 导入时读取外部 `web_agent_upload/角色设定_职途罗盘.md`，没有内嵌副本；先查源码上两级，再查 `COMPASS_ROOT`（含 `web_agent_upload/` 的目录）。默认工作区缺少该文件，启动前须准备原稿或指向已有副本。

```bash
# 1. 准备环境
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r backend/requirements.txt
pip install pypdf               # PDF 附件解析用；未安装时 PDF 上传返回 pdf_unavailable

# 2. 配置密钥
export DEEPSEEK_API_KEY=你的密钥   # Windows: set DEEPSEEK_API_KEY=...

# 3. 启动
cd backend && uvicorn main:app --host 127.0.0.1 --port 8000
```

打开 `http://127.0.0.1:8000` 即可。`main.py` 末尾挂载了 `frontend/`，本地开发时前后端同源，无需额外配置 CORS。

**环境变量**：

| 变量 | 作用 | 默认 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 模型调用密钥，缺失即启动失败 | 无（必填） |
| `KB_ROOT` | 知识库根目录 | 依次探测 `backend/../kb_upload`、`backend/../../kb_upload` |
| `COMPASS_ROOT` | 含 `web_agent_upload/` 的根目录 | 源码上两级缺少角色文件时尝试此变量 |
| `COMPASS_DATA_DIR` | 会话落盘目录 | `backend/data` |
| `COMPASS_CHAT_MODE` | `stream`（SSE）/ `plain`（整段回退） | `stream` |
| `COMPASS_VISION_MODEL` | 附件图片/扫描件的视觉模型 | `deepseek-flash` |
| `COMPASS_HEARTBEAT_SEC` | SSE 心跳间隔秒数，0 关闭 | 15 |

**知识库路径**：默认探测 `backend/../kb_upload` 和 `backend/../../kb_upload`，也可用 `KB_ROOT` 指定：

```bash
export KB_ROOT=/path/to/kb_upload
```

密钥缺失时服务会直接启动失败，这是刻意的设计——不做静默降级。

## 部署结构

```
/opt/compass/
├── frontend/        # Nginx 静态根目录
├── backend/         # uvicorn 工作目录
├── kb_upload/       # 知识库
└── venv/            # 虚拟环境，不随代码更新
```

Nginx 负责两件事：直接发静态文件，把 `/api/` 反向代理到 `127.0.0.1:8000`。流式接口必须关闭代理缓冲（`proxy_buffering off`），否则前端会「卡住后一次性吐出」。`backend/data/` 需可写，会话才能跨重启保留。

## 数据说明

- 校招 / 实习 JD 总量：121,898 条（仅校招与实习，不含社招）
- 去重前达标正文：117,557 条（96.4%，任职要求优先、岗位描述兜底）；实际参与技能匹配：116,694 条
- 已归类原始记录：104,903 条（86.1%，不等于可推荐）
- 无方向信息、不进推荐池：16,995 条（13.9%）
- 方向库：47 个方向，41 个带独立分片（另有 6 个仅统计、1 个「其他/未分类」分片）
- 专业课程库：89 个专业、868 门去重课程（71 个专业课程来自官网，18 个标注「国标参考」）
- 兴趣题库：36 题（RIASEC 六型各 6 题），12 题起步可出初步结果

数据经过脱敏：分片保留原始岗位名以便溯源，统计口径基于任职要求正文，不含企业名。详细口径见站内「数据与边界」页。

## 说明

本项目为个人非经营性作品，不提供付费服务。模型回答基于公开岗位数据与用户输入，结论供参考，不构成职业决策建议。

**线上版本说明**：历史记录中的 `http://60.204.150.32` 未在本次核对中访问；工作区功能不代表该地址已部署。

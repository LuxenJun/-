# 职途罗盘 Career Compass

> 面向大学生的职业方向定位智能体：把「学校教了什么」「市场要什么」「你想做什么」三件事对齐，给出可解释的职业方向、技能差距与学习路径。

参赛项目：2026 湖南工业大学 TeleAgent 人工智能创新大赛 · 学生通用赛道（编号 TY2026-031）

---

## 它解决什么问题

大学生常见的困境不是「不努力」，而是「不知道该往哪努力」：学了一堆课，不知道能对应什么岗位；看到招聘要求，不知道自己差在哪。

职途罗盘用一条公式来回答：

```
库1 学校教了什么  ×  库2 市场要什么  ×  库3 学生想做什么  →  可解释的职业方向
```

三库交集之外的部分，就是技能差距；补齐差距的步骤，就是学习路径。

## 主要能力

- **对话式引导**：通过自然对话逐步收集专业、兴趣、目标，不填长表单
- **RIASEC 兴趣测评**：6 组共 36 题，后端状态机托管出题与计分，模型只负责结果解读
- **方向匹配**：47 个职业方向（40 个带独立数据分片），每条结论可溯源到具体 JD
- **技能差距与学习路径**：对照目标方向的真实岗位要求，列出待补能力
- **数据可查**：内置数据样例页，结论可逐条核对出处

## 技术栈

| 层 | 选型 |
|---|---|
| 前端 | 纯 HTML / CSS / JavaScript，无框架、无构建步骤 |
| 后端 | Python 3.12 + FastAPI + uvicorn |
| 模型 | DeepSeek Chat API（流式 SSE） |
| 知识库 | 本地 Markdown / CSV 分片，启动时建索引，无向量库 |
| 部署 | Nginx 静态托管 + 反向代理，systemd 守护 |

刻意不引入向量库、本地模型与重型依赖——在 2 核 2G 的机器上，这套方案内存占用可控且行为可解释。

## 目录结构

```
career-compass/
├── frontend/              # 静态页面，由 Nginx 直接托管
│   ├── index.html         # 首页
│   ├── chat.html          # 对话页
│   ├── about.html         # 数据口径与边界说明
│   ├── preview.html       # 数据样例
│   ├── assets/            # 样式、脚本、图片
│   └── data/              # 前端读取的统计表
├── backend/
│   ├── main.py            # FastAPI 入口，SSE 流式接口
│   ├── prompt.py          # 系统提示词组装
│   ├── deepseek.py        # 模型调用与工具协议
│   ├── kb.py              # 知识库索引与三级反查
│   ├── session.py         # 会话状态、轮次窗口、落盘
│   └── requirements.txt
├── kb_upload/             # 知识库原始分片（只读）
└── spec.md                # 实现规格与演进记录
```

## 本地运行

```bash
# 1. 准备环境
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r backend/requirements.txt

# 2. 配置密钥
export DEEPSEEK_API_KEY=你的密钥   # Windows: set DEEPSEEK_API_KEY=...

# 3. 启动
cd backend && uvicorn main:app --host 127.0.0.1 --port 8000
```

打开 `http://127.0.0.1:8000` 即可。`main.py` 末尾挂载了 `frontend/`，本地开发时前后端同源，无需额外配置 CORS。

**知识库路径**：默认从 `backend/../kb_upload` 读取；不在该位置时用环境变量指定：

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

Nginx 负责两件事：直接发静态文件，把 `/api/` 反向代理到 `127.0.0.1:8000`。流式接口必须关闭代理缓冲（`proxy_buffering off`），否则前端会「卡住后一次性吐出」。

## 数据说明

- 岗位样本：约 11.3 万条已归类的校招 / 实习 JD
- 方向库：47 个方向，40 个带独立分片
- 专业课程库：89 个专业

数据经过脱敏：分片保留原始岗位名以便溯源，统计口径基于任职要求正文，不含企业名。详细口径见站内「数据与边界」页。

## 说明

本项目为个人非经营性作品，不提供付费服务。模型回答基于公开岗位数据与用户输入，结论供参考，不构成职业决策建议。

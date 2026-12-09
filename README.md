# AI Agent 实战仓库（按章节组织）

本仓库按课程章节组织实战项目，每个章节目录都可以独立运行、独立验收。

| 章节 | 主题 | 目录 | 状态 |
| --- | --- | --- | --- |
| 第一章 | LLM 统一协议网关 | [`chapter-01/`](chapter-01/README.md) | ✅ 真实 DeepSeek API 验收 15/15 检查通过 |
| 第二章 | 工具治理与权限状态机（转账工具） | [`chapter-02/`](chapter-02/README.md) | ✅ 5 项验收 / 14 条用例全部通过 |

## 目录结构

```
.
├── chapter-01/                 # 第一章：LLM Protocol Gateway
│   ├── app/                    # FastAPI 网关：路由、适配器、限流、重试、可观测性
│   ├── mock/                   # 协议级 mock 上游（仅用于验证重试/限流）
│   ├── scripts/verify.py       # 端到端验收脚本
│   ├── tests/                  # 离线单元测试
│   ├── evidence/               # 验收证据（JSON / Markdown / 日志）
│   ├── config.yaml             # 生产配置
│   ├── config.test.yaml        # 验收配置
│   ├── run.ps1 / run.sh
│   ├── requirements.txt
│   └── README.md               # 第一章完整说明
├── chapter-02/                 # 第二章：工具治理与权限状态机
│   ├── tool_governance_demo.py # 治理框架 + transfer 工具
│   ├── tests/                  # 验收测试
│   └── README.md               # 第二章完整说明
└── README.md
```

## 快速开始

### 第一章：LLM Protocol Gateway

```bash
cd chapter-01
py -m pip install -r requirements.txt
cp .env.example .env          # 填入 DEEPSEEK_API_KEY
py -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

端到端验收（自动起停 mock 上游 + 网关，真实调用 DeepSeek）：

```bash
cd chapter-01
py scripts/verify.py          # 产出 evidence/verification-*.md / .json
py -m pytest -q               # 离线单元测试
```

### 第二章：工具治理与权限状态机

离线运行，不依赖网络与 API Key：

```bash
cd chapter-02
py tool_governance_demo.py    # 打印治理链路演示（含 CONFIRM、审批、脱敏、审计）
py -m pytest tests/test_tool_governance.py -v -k "transfer"
```

## 章节概览

### 第一章 · LLM Protocol Gateway

统一封装 **OpenAI Responses API** 与 **Anthropic Messages API** 的模型调用服务：统一入口 `POST /v1/chat`，由 `model` 字段动态路由；流式 SSE、结构化输出、提示词版本管理、Token 可观测性、指数退避重试与按模型独立限流全部收口在网关内部。详见 [chapter-01/README.md](chapter-01/README.md) 与 [验证明细](chapter-01/evidence/latest.md)。

### 第二章 · 工具治理与权限状态机

在 Pydantic 参数校验 → 三态权限状态机 → 一次性审批 → 超时恢复 → 结果脱敏 → 审计追踪这条固定链路上，接入一个 `transfer` 转账工具：余额预检、审批参数绑定、超时点在扣款之前、账号脱敏（`ACC-A-****3456`）。详见 [chapter-02/README.md](chapter-02/README.md)。

## 说明

- 两个章节互不依赖，可分别独立运行。
- `.env`、数据库、日志等运行产物均已在 `.gitignore` 中忽略，请勿提交真实 Key。
- 第一章的验收证据来自真实 DeepSeek API 调用，只包含模型输出与统计，不包含 API Key。

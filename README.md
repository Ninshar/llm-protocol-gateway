# AI Agent 实战仓库（按章节组织）

本仓库按课程章节组织实战项目，每个章节目录都可以独立运行、独立验收。

| 章节 | 主题 | 目录 | 状态 |
| --- | --- | --- | --- |
| 第一章 | LLM 统一协议网关 | [`chapter-01/`](chapter-01/README.md) | ✅ 真实 DeepSeek API 验收 15/15 检查通过 |
| 第二章 | 工具治理与权限状态机（转账工具） | [`chapter-02/`](chapter-02/README.md) | ✅ 5 项验收 / 14 条用例全部通过 |
| 第三章 | 基于 smolagents 的 Guarded Coding Harness | [`chapter-03/`](chapter-03/README.md) | ✅ 32 项离线测试通过；DeepSeek 真实跑通代码理解与测试修复 |
| 第四章 | 项目长期记忆与 LlamaIndex 混合检索 RAG | [`chapter-04/`](chapter-04/README.md) | ✅ SQLite 记忆三阶段跑通；BGE + BM25 + RRF 真实检索与 DeepSeek 回答通过 |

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
├── chapter-03/                 # 第三章：Guarded Coding Harness（基于 smolagents）
│   ├── gate.py                 # 所有 Tool Call 的唯一入口
│   ├── sandbox.py              # 路径/命令/超时/环境/输出边界
│   ├── state_store.py          # Run/计划/步骤/证据/预算/审批/停止原因
│   ├── checkpoint.py           # 安全步骤边界保存与恢复
│   ├── audit.py                # append-only 哈希链审计
│   ├── harness.py              # 组装与运行循环 + 最终验收
│   ├── tools.py / agent.py     # smolagents 适配（不修改核心）
│   ├── fake_model.py / demo.py # 离线演示与 Fake Model
│   ├── demo_repo/              # 有缺陷的 MiniBank 演示仓库
│   ├── scripts/run_live.py     # 真实模型运行入口
│   ├── tests/                  # 6 个验收测试文件，32 项测试
│   ├── evidence/               # pytest 输出/完整运行/审计/恢复记录
│   └── README.md               # 第三章完整说明
├── chapter-04/                 # 第四章：项目长期记忆 + RAG
│   ├── project_memory/         # SQLite 记忆存储与 JSON CLI
│   ├── login_demo/             # 课程登录项目 + 会话测试
│   ├── rag_lab/                # 资料副本、LlamaIndex 索引与生成
│   ├── scripts/                # 两题演示与截图渲染
│   ├── rag_storage/            # 持久化向量与 BM25 索引
│   ├── evidence/               # 日志、JSON 证据、六张截图
│   └── README.md               # 第四章完整说明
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

### 第三章：Guarded Coding Harness（smolagents）

```bash
cd chapter-03
py -m pip install -r requirements.txt

# 离线 Fake Model 验收（无需 API Key）：32 passed
py -m pytest -q

# 离线演示并生成 evidence（完整运行 + Checkpoint 恢复 + 代码理解）
py demo.py

# 真实模型运行（可选，需要 DEEPSEEK_API_KEY 或 ../chapter-01/.env）
py scripts/run_live.py --mode fix_tests --model deepseek-flash
py scripts/run_live.py --mode understand --model deepseek-flash
```

### 第四章：项目长期记忆与混合检索 RAG

```bash
cd chapter-04
py -m pip install -r requirements.txt
npm --prefix login_demo install
cp .env.example .env          # 填入 DEEPSEEK_API_KEY

py scripts/q1_memory_demo.py  # 写入记忆 → 新进程读取 → 迁移测试并更新
py scripts/q2_rag_demo.py     # BGE/BM25/RRF 建库 → 查询对比 → 改 20 分钟后重建
py -m pytest -q
```

## 章节概览

### 第一章 · LLM Protocol Gateway

统一封装 **OpenAI Responses API** 与 **Anthropic Messages API** 的模型调用服务：统一入口 `POST /v1/chat`，由 `model` 字段动态路由；流式 SSE、结构化输出、提示词版本管理、Token 可观测性、指数退避重试与按模型独立限流全部收口在网关内部。详见 [chapter-01/README.md](chapter-01/README.md) 与 [验证明细](chapter-01/evidence/latest.md)。

### 第二章 · 工具治理与权限状态机

在 Pydantic 参数校验 → 三态权限状态机 → 一次性审批 → 超时恢复 → 结果脱敏 → 审计追踪这条固定链路上，接入一个 `transfer` 转账工具：余额预检、审批参数绑定、超时点在扣款之前、账号脱敏（`ACC-A-****3456`）。详见 [chapter-02/README.md](chapter-02/README.md)。

### 第三章 · Guarded Coding Harness（基于 smolagents）

不修改 smolagents 核心，通过继承 `ToolCallingAgent` + 自定义 `Tool` + `step_callbacks` + `final_answer_checks` 加入程序化的门禁、沙箱、一次性审批、预算、哈希链审计、Checkpoint 恢复与最终验收。模型负责决策，程序负责边界与证据；支持“测试修复（`fix_tests`）”和“代码理解（`understand`）”两类仓库任务。详见 [chapter-03/README.md](chapter-03/README.md) 与 [evidence/](chapter-03/evidence/)。

### 第四章 · 项目长期记忆与 LlamaIndex 混合检索 RAG

第一题实现按项目路径隔离的 SQLite 长期记忆（写入、查找读取、更新、删除、来源与修订历史），用三个独立进程演示“写入 → 重启读取 → 测试迁移后更新”。第二题基于课程登录会话资料副本，用 LlamaIndex 对同一批节点建立真实 BGE 向量索引与 BM25 索引，比较向量、BM25、RRF 三路检索，并调用真实 DeepSeek 生成带编号引用的回答；资料改为 20 分钟后同步重建两路索引，旧分块退出当前检索。详见 [chapter-04/README.md](chapter-04/README.md)。

## 说明

- 四个章节互不依赖，可分别独立运行。
- `.env`、数据库、日志等运行产物均已在 `.gitignore` 中忽略，请勿提交真实 Key。
- 第一章的验收证据来自真实 DeepSeek API 调用，只包含模型输出与统计，不包含 API Key。
- 第三章的 `evidence/live_*` 来自真实 DeepSeek（`deepseek-flash`）调用，证据中不包含 API Key；离线演示与测试不依赖网络。
- 第四章的证据同样来自真实 BGE 模型与 DeepSeek 调用，运行日志不包含 API Key；截图和原始日志见 [chapter-04/evidence/](chapter-04/evidence/)。

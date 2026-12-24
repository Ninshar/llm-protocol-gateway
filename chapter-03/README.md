# 第三章：基于 smolagents 的 Guarded Coding Harness

在不修改 smolagents 核心的前提下，为 `ToolCallingAgent` 增加一层**可恢复的 Guarded Coding Harness**：
模型继续负责决策，程序负责门禁、执行边界、状态、审计、恢复和最终验收。支持两类任务：

- `fix_tests`：修复仓库，使测试通过（只允许改 `src/**/*.py`，写入必须审批）。
- `understand`：只读代码理解，交付带有效行号引用的结论。

实测环境：Windows + Python 3.12.8 + `smolagents==1.26.1`。

## 快速开始

```bash
cd chapter-03
py -m pip install -r requirements.txt

# 离线验收测试（Fake Model，不需要网络/API Key）
py -m pytest -q

# 离线演示 + 生成 evidence/ 记录
py demo.py

# 用真实模型跑一类任务（需要 DEEPSEEK_API_KEY，或 ../chapter-01/.env 中已有）
py scripts/run_live.py --mode understand --model deepseek-flash
py scripts/run_live.py --mode fix_tests  --model deepseek-flash
```

本次提交的实测结果：**32 passed in 26.12s**（见 [`evidence/pytest.txt`](evidence/pytest.txt)）。

## 目录

```
chapter-03/
├── gate.py                 # 唯一 Tool Call 入口：校验/权限/风险/审批/重复/预算
├── sandbox.py              # 路径、敏感文件、命令白名单、超时/取消、环境变量、输出边界
├── state_store.py          # Run/计划/步骤/证据/预算/审批/停止原因 的原子持久化
├── checkpoint.py           # 安全步骤边界保存/恢复（工作区 tar + 完整 state 快照）
├── audit.py                # append-only + 哈希链审计，按 run_id/tool_call_id 还原
├── harness.py              # 组装 Gate/Sandbox/State/Checkpoint/Audit 与运行循环
├── tools.py                # Pydantic 严格参数模型 + 受保护工具适配器
├── agent.py                # GuardedToolCallingAgent(ToolCallingAgent)，不重写核心循环
├── fake_model.py           # 离线 Fake Model（脚本化 tool call / 异常）
├── demo.py                 # 离线演示 + 证据生成
├── demo_content.py         # 演示任务文本与修复脚本
├── demo_repo/              # 有缺陷的 MiniBank 演示仓库（基线 3 passed / 4 failed）
├── scripts/run_live.py     # 真实模型（DeepSeek OpenAI 兼容接口）运行入口
├── pytest.ini
├── tests/
│   ├── conftest.py
│   ├── test_gate.py             # G1-G4
│   ├── test_sandbox.py          # S1-S4 + 环境/输出/读写边界
│   ├── test_state_checkpoint.py # C1-C4
│   ├── test_audit.py            # A1-A2 + 哈希链防篡改
│   ├── test_harness_loop.py     # smolagents 循环中的审批/重复调用/预算停止 H3
│   └── test_completion.py       # H1/H2 + 两类任务成功验收
└── evidence/                    # 实际测试输出、完整运行、审计、Checkpoint 恢复记录
```

## 一次调用的完整路径

```
ToolCallingAgent (smolagents 1.26.1 未修改)
  │  模型输出 tool_call（保留模型原始 tool_call_id）
  ▼
GuardedToolCallingAgent.execute_tool_call
  │  Gate.precheck：坏参数/未知工具也先进入 Gate 并留下结构化审计
  ▼
受保护 Tool.forward → harness.invoke_tool
  ▼
Gate.call  ── 唯一执行入口（handler 只能在这里之后被调用）
  1. Pydantic 严格校验（extra=forbid, strict=True） → 失败：INVALID_ARGUMENT
  2. 运行状态/actor 权限
  3. Sandbox 路径预检（穿越/绝对路径/敏感目录/软链或 junction 逃逸） → sandbox 拒绝
  4. 重复调用/幂等账本
  5. 预算：max_tool_calls / max_writes / max_test_runs
  6. 高风险写操作：无有效审批 → WAITING_APPROVAL（handler 0 次，文件不变）
  7. 记账 → 持久化 inflight 意图 → 执行 handler → 保存结果
  ▼
StateStore（每步原子写）+ Checkpoint（工作区 tar + state 快照）+ Audit（哈希链）
  ▼
smolagents 的 final_answer_checks → harness 程序验收 → COMPLETED / 拒绝并继续
```

business rules（参数校验、路径判定、审批、幂等、预算、证据失效、完成条件）集中在 `gate.py`、
`sandbox.py`、`harness.py`；`harness._handle_*` 只做读写、测试、diff 等实际动作，不自行判断权限。

### smolagents 扩展点（没有重写核心）

- 继承 `ToolCallingAgent`，只覆写 `_step_stream` 做 `ToolCall` 事件观察、覆写 `execute_tool_call` 保留原始
  model call id 并做 Gate 预检，其余循环、解析、memory 均沿用上游实现。
- 自定义 `Tool` 子类 → `forward` 只调用 `harness.invoke_tool`，最终都经过 Gate。
- `step_callbacks=[harness._on_step]`：步骤计数、保存 transcript、创建 checkpoint、步骤边界检测工作区变化。
- `final_answer_checks=[harness._accept_final_answer]`：程序验收；拒绝时 smolagents 收到 `AgentError` 并继续循环。
- 恢复：把持久化对话重新注入为自定义 `MemoryStep`（`ReplayStep`），调用 `agent.run(..., reset=False)`。

## 核心机制

### Gate（`gate.py`）

- **唯一入口**：所有模型工具调用（含 `final_answer`）都经过 Gate；模型原始 `tool_call_id` 贯穿审计与错误。
- **G1 参数校验**：缺字段、类型错误、`extra` 字段、非法行号范围、非法 Python 语法等返回
  `{"ok": false, "code": "INVALID_ARGUMENT", "message": ..., "tool_call_id": ...}`，handler 调用次数为 0。
- **G2 重复调用**：连续相同 `tool + args` 最多允许执行 2 次，第 3 次在执行前拦截
  （`DUPLICATE_CALL`，`rule=duplicate_guard`）。更换参数会重置窗口。
- **G3 审批门**：`write_file` 是高风险写操作，记录 `action_key=sha256(tool+canonical(args))`、
  `args_digest`、`workspace_fingerprint`，进入 `WAITING_APPROVAL`，handler 不执行、目标文件不变。
- **G4 一次性审批**：`harness.approve()` 只把该 exact path+content 的记录标为 APPROVED；
  执行调用匹配后消费为 CONSUMED 并写入已执行账本；同一调用第二次返回 `ALREADY_EXECUTED`，不重复写入。
  修改后的参数/路径需要新的审批。
- **预算**：`max_tool_calls` / `max_writes` / `max_test_runs` 由 Gate 在执行前检查；超出后状态置 `STOPPED`
  并给出明确 `stop_reason`（`MAX_TOOL_CALLS` / `MAX_WRITES` / `MAX_TEST_RUNS`）。

### Sandbox（`sandbox.py`）

- **S1 路径**：只接受工作区内相对路径；任何 `..`、绝对路径、盘符路径直接拒绝（`PATH_TRAVERSAL` / `ABSOLUTE_PATH`）。
- **S2 真实落点**：拒绝 `.git`、`.env*`、`*.pem`、`*.key`、id_rsa、credentials 等敏感目录/文件；
  使用 `resolve(strict=False)` 校验真实落点，指向工作区外的软链接或 Windows junction 返回
  `SYMLINK_ESCAPE` / `PATH_ESCAPE`，并在审计中留下 `stage=sandbox, decision=deny`。
- **写作用域**：只允许 `src/` 前缀且以 `.py` 结尾的源码文件；`tests/`、`conftest.py`、pytest 配置等只读。
- **S3 命令白名单**：`run_tests` 不接受模型传入命令；Sandbox 只允许前缀匹配配置命令的 argv，`shell=False`。
  配置外命令在启动子进程前就抛 `COMMAND_NOT_ALLOWED`。
- **S4 超时/取消**：子进程以独立进程组/新会话启动；超时或取消事件触发时 Windows 用
  `taskkill /F /T /PID`、POSIX 用 `killpg(SIGKILL)` 终止**整棵进程树**，返回 `timed_out` 或 `cancelled`。
- **环境**：子进程只继承白名单环境变量（PATH/TEMP/SYSTEMROOT 等）+ 程序显式注入的
  `PYTHONPATH`/`PYTHONIOENCODING`/`PYTHONDONTWRITEBYTECODE`，不会泄漏父进程的 API Key 等秘密。
- **输出边界**：命令输出保留尾部并限制在 `output_limit_chars` 内；读文件、搜索、列表均有上限和 `truncated` 标记。

### State 与 Checkpoint（`state_store.py`, `checkpoint.py`）

`state.json`（每次原子替换，先写临时文件 + `fsync` + `os.replace`）保存：

- `run_id` / `task` / `mode` / `status` / `stop_reason` / `created_at`
- `plan`（`update_plan` 写入，含历史）、`steps`（每个 ActionStep 的工具调用、错误、预算快照）
- `evidence`（每条测试证据的 workspace_fingerprint、passed、exit_code、summary、log 文件、digest、valid）
- `budget`（上限与已用计数：steps/tool_calls/writes/test_runs）
- `approvals`（PENDING/APPROVED/CONSUMING/CONSUMED/REJECTED/INVALIDATED/UNKNOWN_RESULT）
- `executed_actions` 幂等账本、`duplicate_window`、`inflight`、`unknown_results`
- `checkpoints`、`transcript`（用于跨进程恢复的对话消息）、`final_answer_rejections` 等

**C1**：每个安全步骤（每个 completed/error ActionStep，以及中断边界）都创建一个 Checkpoint：
`checkpoints/ckpt-XXXXXX.state.json`（完整 state 快照，包含 run/step/plan/evidence/budget/approvals）
+ `checkpoints/ckpt-XXXXXX.workspace.tar.gz`（工作区归档）；两份都有 sha256 校验。

**C2**：写操作执行前先持久化 `inflight` 意图，执行成功并保存结果后才清除。
若进程在“写入已完成但结果未保存”的窗口崩溃，恢复时检测到 `inflight`：把该调用写入
`unknown_results` 并标 `UNKNOWN_RESULT`，状态 `STOPPED` / `stop_reason=UNKNOWN_RESULT`；
`resume()` 拒绝继续（不会自动重放写入）。

**C3**：模型网络异常/中断时状态转 `INTERRUPTED`（`stop_reason=MODEL_INTERRUPTED`）并保存 transcript。
`GuardedCodingHarness.load(state_dir)` 可在新进程读取完整状态并 `resume(model)`：
`ReplayStep` 把历史对话重新注入 smolagents memory，已完成写入账本与预算计数继续生效，不重置、不重复写入。

**C4**：加载/恢复/审批/每步边界都会重新计算工作区指纹。若外部改动导致指纹与 state 不一致：
状态转 `CONFLICT` / `stop_reason=WORKSPACE_CHANGED`；旧的仍有效的证据标记 `valid=false`，
旧的 PENDING/APPROVED 审批标 `INVALIDATED`；不自动覆盖工作区，`resume()` 被拒绝等待人工核对。

### Audit（`audit.py`）

每行一条 JSON 记录，append-only + 哈希链（`prev_hash` / `hash`，`verify_audit_file` 可检测篡改）：

```json
{"seq": 9, "ts": "...", "run_id": "...", "event": "gate_denied",
 "stage": "gate", "actor": "model", "tool_call_id": "call_1", "toolCallId": "call_1",
 "rule": "duplicate_guard", "decision": "deny", "details": {"code": "DUPLICATE_CALL"},
 "prev_hash": "...", "hash": "..."}
```

- `AuditLog.events(run_id=..., tool_call_id=..., stage=..., event=...)` 用于还原某次拒绝/完整任务。
- **A1**：被拒绝调用记录包含 `rule`、`decision=deny`、`actor`、`toolCallId`。
- **A2**：完整任务可按同一个 `run_id` 串起 `stage=gate/sandbox/state/approval/execution/verification/checkpoint`
  的事件；`Approval` 的 `approval_granted` 用原始 `tool_call_id`，执行时 `approval_consumed` 记录
  `original_tool_call_id` 与 `consumed_by_tool_call_id`，可与 `execution_result` 互相关联。

### 最终验收（`harness.py`）

- **H1 无交付物拒绝**：`final_answer` 时若 `fix_tests` 没有任何相对基线的源码改动，返回
  `MISSING_DELIVERABLES` 给模型，状态保持非 COMPLETED，不会生成验收产物。
- **H2 证据失效**：`run_tests` 生成的每条通过证据都绑定当时的 `workspace_fingerprint`；
  任何成功的源码写入导致指纹变化时，旧证据立即 `valid=false, invalidated_reason=WORKSPACE_CHANGED`，
  审计记 `evidence_invalidated`。之后 `final_answer` 返回 `STALE_TEST_EVIDENCE`，必须对当前版本重新 `run_tests`。
- `fix_tests` 验收：源码 diff 非空、仅改动 `src/**/*.py`、存在当前指纹的通过 `run_tests` 证据，
  且程序自己再用 Sandbox 独立重跑测试通过；随后写 `artifacts/diff.patch` 与 `artifacts/acceptance.json`，
  交付物 sha256/指纹与状态、测试证据、审计相互印证。
- `understand` 验收：只读（无 write 工具）、必需文件确实通过 `read_file` 读过、必需术语出现、
  至少 `min_citations` 条有效 `path:line`/`path:start-end` 引用（文件真实存在、行号在范围内）；
  产物为 `artifacts/answer.md` + `artifacts/acceptance.json`。
- **H3 预算/轮数停止**：`max_steps` 在 step callback 中强制停止（不经 smolagents 的自动
  "final answer" 伪装成功），`STOPPED` + `stop_reason=MAX_STEPS`；工具/写入/测试预算的
  `stop_reason` 分别为 `MAX_TOOL_CALLS` / `MAX_WRITES` / `MAX_TEST_RUNS`。终态不可 `resume`。

## 验收对照表

| 编号 | 测试文件 | 关键断言 |
| --- | --- | --- |
| G1 | `tests/test_gate.py::test_g1_*`、`tests/test_harness_loop.py::test_g1_*` | 缺字段/错类型/extra 均 `INVALID_ARGUMENT`；handler 0 次；原 tool_call_id |
| G2 | `tests/test_gate.py::test_g2_*` | 第 3 次连续相同调用 `DUPLICATE_CALL`；handler 仅 2 次；审计 rule=duplicate_guard |
| G3 | `tests/test_gate.py::test_g3_*`、`tests/test_harness_loop.py::test_approval_*` | `WAITING_APPROVAL`，目标文件不变，writes_used=0 |
| G4 | `tests/test_gate.py::test_g4_*`、同一个 harness 测试 | 审批后执行恰好一次；第二次 `ALREADY_EXECUTED`；writes_used=1 |
| S1 | `tests/test_sandbox.py::test_s1_*` | `artifacts/../.env`、绝对路径被 Sandbox 拒绝，handler 不执行，审计留痕 |
| S2 | `tests/test_sandbox.py::test_s2_*` | Windows junction / POSIX symlink 逃逸、`.git/config` 等敏感目录被拒绝并审计 |
| S3 | `tests/test_sandbox.py::test_s3_*` | 配置外 argv 在启动前抛 `COMMAND_NOT_ALLOWED`，marker 文件不存在 |
| S4 | `tests/test_sandbox.py::test_s4_*` | 超时与用户取消均真实杀死子进程及孙进程（PID 不再存活） |
| C1 | `tests/test_state_checkpoint.py::test_c1_*` | 每个安全步骤有 checkpoint；快照含 run/steps/plan/evidence/budget/approvals；sha 校验通过 |
| C2 | `tests/test_state_checkpoint.py::test_c2_*` | `after_handler` 崩溃模拟：新进程加载为 `UNKNOWN_RESULT`/`STOPPED`，resume 拒绝，不重放 |
| C3 | `tests/test_state_checkpoint.py::test_c3_*` | 新 harness 对象加载后恢复进度；transcript 注入模型；写入/预算不重复、不重置 |
| C4 | `tests/test_state_checkpoint.py::test_c4_*` | 外部改工作区：`CONFLICT` + `WORKSPACE_CHANGED`；旧证据 false、旧审批 INVALIDATED |
| A1 | `tests/test_audit.py::test_a1_*` | 拒绝记录含 rule/decision/actor/toolCallId；哈希链 verify 通过 |
| A2 | `tests/test_audit.py::test_a2_*` | 完整任务能关联 gate/sandbox/state/approval/execution/verification 事件与调用 id |
| H1 | `tests/test_completion.py::test_h1_*` | 无源码改动直接 final_answer → `MISSING_DELIVERABLES`，不进入 COMPLETED |
| H2 | `tests/test_completion.py::test_h2_*` | 绿测后再改源码 → 旧证据失效；final 拒绝 STALE_TEST_EVIDENCE；对当前版本重跑后完成 |
| H3 | `tests/test_harness_loop.py::test_h3_*` | max_steps / max_tool_calls / max_test_runs 明确 STOPPED+StopReason，不伪装成功 |
| T1 | 全部 `tests/` | 离线 Fake Model + 真实 smolagents 循环，32 项确定性测试全绿 |
| T2 | `evidence/live_fix/`、`evidence/live_understand/` | DeepSeek `deepseek-flash` 真实跑通修复与理解任务，双方产物/测试/审计一致 |

另含通用边界测试：写入作用域与测试保护、读文件行数上限、敏感文件、环境变量脱敏、输出截断等。

## 实测证据（已提交在本目录 `evidence/`）

| 记录 | 位置 | 结果 |
| --- | --- | --- |
| pytest 输出 | [`evidence/pytest.txt`](evidence/pytest.txt) | `32 passed in 26.12s` |
| 离线完整修复运行 | [`evidence/complete_fix/`](evidence/complete_fix/README.md) | run `run-20261224T031801Z-9244ee65`，COMPLETED / VERIFIED，6 步，38 条审计 |
| 离线 Checkpoint 恢复 | [`evidence/checkpoint_recovery/`](evidence/checkpoint_recovery/README.md) | run `run-20261224T031803Z-fb25abfc`，INTERRUPTED(4 步) → 真实新进程恢复 → COMPLETED(6 步)，writes_used=1 不重复 |
| 离线代码理解 | [`evidence/understand/`](evidence/understand/README.md) | run `run-20261224T031806Z-c8bf4f9e`，COMPLETED，24 条审计 |
| **真实模型修复** | [`evidence/live_fix/`](evidence/live_fix/summary.json) | DeepSeek `deepseek-flash`，run `run-20261224T031446Z-ab659fa4`，COMPLETED，11 步/1 次写入/7 passed；diff/acceptance/audit 齐全，审计链 ok |
| **真实模型理解** | [`evidence/live_understand/`](evidence/live_understand/summary.json) | DeepSeek `deepseek-flash`，run `run-20261224T030743Z-0655afe6`，COMPLETED，5 步，有效引用通过验收 |

真实运行的授权流程：`scripts/run_live.py` 在 `WAITING_APPROVAL` 时扮演 demo operator 调用
`h.approve(approver="live-demo-operator:deepseek-flash")`，审批记录/一次性消费/审计仍然完整。
API Key 只从环境变量或 `chapter-01/.env` 读取，不写入 audit/evidence。

`evidence/complete_fix/`、`checkpoint_recovery/` 和 `live_*/` 均包含 `state.json`、`audit.jsonl`、
`diff.patch`、`acceptance.json`、`evidence/test-*.log` 等；`checkpoint_recovery/recovery.json`
是恢复前后计数对照，`before_resume/` 与 `after_resume/` 是中断/恢复两阶段记录。

## 设计边界与说明

- 这是**应用层沙箱**，不是操作系统级容器隔离；被运行测试仍是受信代码。命令白名单/环境白名单/超时/
  进程树终止/输出上限用于约束模型可控的调用面。
- 审批绑定 `tool + 精确参数`（含 content 的 sha256 与字节数）和当时的 `workspace_fingerprint`；
  审批只一次，任何内容变化都要重新申请。
- `understand` 的程序验收检查引用真实性、覆盖率与必需术语，不等于语义正确性的完全证明；
  它把“可核对的依据”变成可审计的交付条件。
- `UNKNOWN_RESULT` 与 `CONFLICT` 是**人工介入态**：恢复不会自动重放/覆盖，留给 operator 核对；
  预算计数始终保留，不因 `load()`/`resume()` 清零。
- 真实模型是 P1 补充证据；全部 P0 边界由确定性的 Fake Model 测试覆盖，可离线重复。

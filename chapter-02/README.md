# 第二章：工具治理与权限状态机

在一条固定的治理链路上接入 `transfer`（转账）工具，让「参数校验 → 权限状态机 → 一次性审批 → 超时恢复 → 结果脱敏 → 审计追踪」真正跑通。

本章代码是自包含的教学实现，**离线可跑**，不需要网络和 API Key。

## 目录

```
chapter-02/
├── tool_governance_demo.py        # 治理框架 + transfer 工具（六项任务全部实现）
├── tests/
│   └── test_tool_governance.py    # 5 项验收对应的 14 条测试
└── README.md
```

## 治理链路

一次工具调用的完整路径（`ToolRuntime.invoke` 是唯一入口）：

```
Pydantic 严格校验（extra=forbid）
  -> PermissionEngine.decide
       deny 规则 -> plan 模式 -> 白名单 -> RBAC 权限 -> 业务预检
       -> 一次性审批（摘要绑定参数） -> bypass / allow 规则 -> 危险 Shell 兜底
  -> handler（唯一可能产生副作用的地方）
  -> _redact 脱敏（邮箱 / token / 账号）
  -> ToolResult + 审计记录（decision / execution 两阶段）
```

## 六项任务

| # | 任务 | 位置 |
| --- | --- | --- |
| 1 | 模拟账户 `ACCOUNTS`（tenant_a 三个账户、tenant_b 一个账户） | `ACCOUNTS` |
| 2 | `TransferArgs`：账号正则 `^ACC-[A-Z]-[0-9]{6}$`，金额 `gt=0, le=100_000` | `class TransferArgs` |
| 3 | `transfer_precheck`：`50_000 < amount <= 80_000` → `EXCEED_LIMIT`，余额不足 → `INSUFFICIENT_BALANCE` | `transfer_precheck` |
| 4 | `transfer_handler`：`amount > 80_000` 先 `sleep(3.0)`（超时点在扣款之前），再校验转入账户、改余额 | `transfer_handler` |
| 5 | 注册工具：`Effect.WRITE` / `Risk.HIGH` / `transfer:execute` / 需审批 / 非幂等 / `timeout=2.0s` | `build_tools()` |
| 6 | 账号脱敏：`ACC-A-123456` → `ACC-A-****3456`（保留前缀与末 4 位） | `_redact` |

## 运行

```bash
cd chapter-02

# 打印完整治理链路演示（含 CONFIRM、审批后执行、脱敏结果、transfer 审计记录）
py tool_governance_demo.py

# 验收测试
py -m pytest tests/test_tool_governance.py -v -k "transfer"
```

> 在受限沙箱里 pytest 可能因无法写 `.pytest_cache` 而卡住，可加 `-p no:cacheprovider`：`py -m pytest -p no:cacheprovider tests/test_tool_governance.py -v -k "transfer"`。

## 5 项验收与实测结果

| 测试项 | 校验要点 | 实测 |
| --- | --- | --- |
| 1. 参数校验 | 注入 `approved` / `user_id`、账号格式非法、金额 0 / ≤0 / >10 万 | `INVALID_ARGUMENT`，且未发生扣款 |
| 2. 业务预检 | 教学限额区间、余额不足 | `EXCEED_LIMIT` / `INSUFFICIENT_BALANCE`，双方余额不变 |
| 3. 权限与模式限制 | 无 `transfer:execute`、不在白名单、PLAN 模式 | `PERMISSION_DENIED` / `TOOL_NOT_ALLOWED` / `PLAN_MODE_DENIED`，已审批也不能绕过 |
| 4. 审批与正常转账 | 未审批、审批后改金额、原参数转账、复用同一审批 | `CONFIRM` → 改金额仍 `CONFIRM` → 原参数成功且余额/脱敏/审计正确 → 复用 `CONFIRM` |
| 5. 超时处理 | 超时点在扣款之前 | `TIMEOUT_UNKNOWN`、有审计记录、双方余额不变 |

本地运行结果：**14 passed**（7 条参数化用例 + 7 条业务用例，约 2.2s）。

## 关键设计

- **审批与参数绑定**：审批摘要是 `sha256(tool_name + 规范化参数)`，并与用户、租户、工具、参数一起校验；审批记录一次性消费，改金额或重复使用都会退回 `CONFIRM`。
- **超时点在扣款之前**：`amount > 80_000` 先等待 3 秒，而工具超时是 2 秒，因此 `asyncio.timeout` 一定在扣款前掐断；非幂等写操作返回 `TIMEOUT_UNKNOWN`，余额保持不变。
- **脱敏在 finalize 阶段统一做**：邮箱、`access_token`、账号在同一处处理，模型看到的结果里只有 `ACC-A-****3456`。
- **边界固定**：`PermissionEngine.decide` 一行未改（deny-first、plan 只读、白名单、RBAC、审批优先级全部保持）；所有调用都走 `runtime.invoke()`；`TransferArgs` 保留继承自 `StrictArgs` 的 `extra="forbid"`。

## 环境

- Python 3.11+（实测 3.12.8）
- `pydantic>=2`（实测 2.13.4）、`pytest`（实测 9.2.0）

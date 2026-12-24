# 第三章交付证据索引

所有记录均来自本仓库实际运行，时间见各文件；证据中不包含 API Key。

## 1. 离线测试

- [`pytest.txt`](pytest.txt)：`py -m pytest -q` 实际输出，**32 passed in 26.12s**
  （Fake Model，无网络、无 API Key）。

## 2. 完整运行记录（offline FakeModel）

- [`complete_fix/`](complete_fix/README.md) — run `run-20261224T031801Z-9244ee65`
  - status `COMPLETED` / stop_reason `VERIFIED`
  - steps_used=6, tool_calls_used=5, writes_used=1, test_runs_used=1
  - audit events=38，哈希链验证通过
  - 文件：`state.json`、`audit.jsonl`、`diff.patch`、`acceptance.json`、`evidence/test-*.log`
  - 流程：读代码 → write_file 等审批（WAITING_APPROVAL）→ operator 审批 → 同一调用执行一次 → run_tests 通过 → final_answer 独立验收通过

## 3. 审计记录（append-only + 哈希链）

- [`complete_fix/audit.jsonl`](complete_fix/audit.jsonl) 是最小完整审计样例（38 条）；
- [`live_fix/audit.jsonl`](live_fix/audit.jsonl) 是真实模型的完整审计（68 条）；
- 每条记录含 `seq / ts / run_id / event / stage / actor / tool_call_id / toolCallId / rule / decision / details / prev_hash / hash`；
- 可按 `run_id` 或 `tool_call_id` 还原：
  ```python
  from audit import verify_audit_file, load_events
  print(verify_audit_file("evidence/complete_fix/audit.jsonl"))
  ev = [e for e in load_events("evidence/complete_fix/audit.jsonl")
        if e["tool_call_id"] == "<model tool_call_id>"]
  ```

## 4. Checkpoint 恢复记录

- [`checkpoint_recovery/`](checkpoint_recovery/README.md) — run `run-20261224T031803Z-fb25abfc`
  - `before_resume/`：status `INTERRUPTED` / stop_reason `MODEL_INTERRUPTED`，steps_used=4，writes_used=1，checkpoints=6
  - 通过独立子进程 `resume_worker.py`（pid 63460）加载持久状态并恢复；子进程 PID 与父进程不同
  - `after_resume/`：status `COMPLETED` / stop_reason `VERIFIED`，steps_used=6（计数未清零），writes_used=1（未重复写入），resume_count=2
  - 子进程模型输入包含恢复的历史 transcript（检测到 `fee_for` 上下文）
  - [`recovery.json`](checkpoint_recovery/recovery.json) 是恢复前后对照；审计 41 条且链验证通过

## 5. 离线代码理解任务

- [`understand/`](understand/README.md) — run `run-20261224T031806Z-c8bf4f9e`
  - status `COMPLETED` / stop_reason `VERIFIED`，steps_used=5
  - 只读（无 write 工具），`answer.md` 带有效行号引用，`acceptance.json` 记录校验的引用/必需术语/读取文件
  - audit events=24

## 6. 真实模型（DeepSeek `deepseek-flash`，OpenAI 兼容接口）

真实调用使用 `scripts/run_live.py`，API Key 仅从环境或 `../chapter-01/.env` 读取；任务由模型决策，
审批记录仍然由程序门禁产生（demo operator 在 WAITING_APPROVAL 时调用 `approve`）。

### 6.1 测试修复（T2，完整交付物）

- [`live_fix/`](live_fix/summary.json) — run `run-20261224T031446Z-ab659fa4`
  - `deepseek-flash`，status `COMPLETED` / stop_reason `VERIFIED`
  - steps_used=11, tool_calls_used=13, writes_used=1, test_runs_used=2
  - 基线 3 passed / 4 failed → 修复后 7 passed；程序的独立验收测试也通过
  - 产物：`diff.patch`（仅改 `src/minibank/service.py`）、`acceptance.json`、`evidence/test-000{1,2,3}.log`、`state.json`
  - 审计 68 条，哈希链验证通过；含 Gate/Sandbox/State/Approval/Execution/Verification 事件
  - 审批：`appr-0001` 从 PENDING → APPROVED → CONSUMED；批准后同一调用仅执行一次

### 6.2 代码理解

- [`live_understand/`](live_understand/summary.json) — run `run-20261224T030743Z-0655afe6`
  - `deepseek-flash`，status `COMPLETED` / stop_reason `VERIFIED`
  - steps_used=5, tool_calls_used=7, writes_used=0, test_runs_used=1
  - 产出 `answer.md`、`acceptance.json`（引用了实际读取的文件与有效行号，满足必需术语），审计 31 条

## 7. 复现命令

```bash
cd chapter-03
py -m pip install -r requirements.txt
py -m pytest -q                 # 32 passed
py demo.py                      # 重新生成 complete_fix / checkpoint_recovery / understand / index.json
py scripts/run_live.py --mode understand --model deepseek-flash
py scripts/run_live.py --mode fix_tests  --model deepseek-flash
```

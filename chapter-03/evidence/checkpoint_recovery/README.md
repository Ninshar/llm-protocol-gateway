# Checkpoint 恢复记录（offline FakeModel）

- run_id: `run-20261224T031803Z-fb25abfc`
- 中断前：status=INTERRUPTED / stop_reason=MODEL_INTERRUPTED, steps_used=4, writes_used=1, checkpoints=6, last_checkpoint=ckpt-000006
- 新进程（`resume_worker.py`，pid 63460）加载持久状态恢复后：status=COMPLETED, steps_used=6, writes_used=1（未重复写入）, resume_count=2
- 恢复的新进程是否把历史 transcript 注入模型（可见 fee_for 上下文）：True
- `before_resume/` 保存中断时的 state/audit；`after_resume/` 保存恢复并完成的 state/audit/diff/acceptance。
- 恢复时用 ReplayStep 注入持久化对话；预算、重复调用窗口与已执行写操作账本均从 state.json 继续。

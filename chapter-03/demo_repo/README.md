# MiniBank（第三章演示仓库）

一个刻意保留了缺陷的小型示例仓库，用来演示 Guarded Coding Harness 的两类任务。

- `src/minibank/ledger.py`：内存账本，余额以“分”为单位的整数保存。
- `src/minibank/service.py`：带手续费的转账服务。
- `tests/`：验收测试（修复任务中由 Sandbox 保护，模型不可修改）。

已知缺陷：

1. `fee_for` 使用向下取整且没有 1 分保底；
2. `transfer_with_fee` 没有先检查 `cents + fee`，余额不足时可能在扣手续费阶段抛错，留下转出一半的状态。

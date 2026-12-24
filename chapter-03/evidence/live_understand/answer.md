## 1. `fee_for` 的取整规则：文档说向上取整，代码实际向下取整（截断），且没有 1 分下限

**函数位置**：`src/minibank/service.py:8-17`

- 文档字符串明确承诺：费用为 `ceil(cents * fee_bps / 10_000)`，并且「never less than 1 cent」（永不小于 1 分）——见 `src/minibank/service.py:11`。
- 参数校验：`cents <= 0` 抛 `ValueError("cents must be positive")`（`src/minibank/service.py:13-14`）；`fee_bps < 0` 抛 `ValueError("fee_bps must be non-negative")`（`src/minibank/service.py:15-16`）。
- **实际公式只有一行**：`return (cents * fee_bps) // 10_000`（`src/minibank/service.py:17`）。Python 的 `//` 是**向下取整（floor）**，正数即向零截断，既不是 `ceil`，也没有 `max(1, ...)` 的 1 分下限。

后果（与 `src/minibank/service.py:11` 的承诺相反）：
- `fee_for(1000, 25)` = `25000 // 10000` = **2**，而向上取整应为 3（`25000/10000 = 2.5`）——对应测试 `tests/test_service.py:7-8` 断言 3；
- `fee_for(100, 25)` = `2500 // 10000` = **0**，小额转账完全不收费，违反「至少 1 分」——对应测试 `tests/test_service.py:11-12`。
- 这是系统性少收：所有非整除的金额都少收 1 分，整除时为正确值。

（当前测试运行的证据：`tests/test_service.py` 里 `test_fee_rounds_up` 得 `assert 2 == 3`、`test_fee_has_one_cent_minimum` 得 `assert 0 == 1`，即 4 failed / 3 passed。）

## 2. `transfer_with_fee` 在余额不足以支付手续费时为何违反原子性

**函数位置**：`src/minibank/service.py:20-35`

契约（`src/minibank/service.py:29-30`）：“all-or-nothing: if source cannot cover `cents + fee`, `InsufficientFunds` is raised and no balance changes.”

但实现是**两次独立的、无事务包装的账本写入**：

1. `fee = fee_for(cents, fee_bps)`（`src/minibank/service.py:32`）——只算费用，**没有**检查 `ledger.balance(source) >= cents + fee`；
2. `ledger.transfer(source, target, cents)`（`src/minibank/service.py:33`）——本金已经真正转移；
3. `ledger.withdraw(source, fee)`（`src/minibank/service.py:34`）——费用另起一步再扣。

关键点在 `Ledger` 这一侧：
- `Ledger.transfer` 只校验 `if self.balance(source) < cents: raise InsufficientFunds(source)`（`src/minibank/ledger.py:34-35`），随后立即 `self.withdraw(source, cents)`（`src/minibank/ledger.py:36`）和 `self.deposit(target, cents)`（`src/minibank/ledger.py:37`），**不预留手续费**；
- `Ledger.withdraw` 在余额不足时抛 `InsufficientFunds(account)`（`src/minibank/ledger.py:25-26`），且是就地修改 `self._balances`（`src/minibank/ledger.py:27`），没有任何补偿/回滚机制；
- `InsufficientFunds` 定义在 `src/minibank/ledger.py:6-7`，`Ledger.balance`（读取）在 `src/minibank/ledger.py:14-15`，`Ledger.deposit` 在 `src/minibank/ledger.py:17-20`。

**故障场景**（`source` 余额 = 1002，`cents` = 1000，真实费用应为 3）：
- 第 33 行 `transfer` 通过（1002 ≥ 1000），`alice` 变 2、`bob` 变 1000；
- 第 34 行 `withdraw(source, 3)` 因 2 < 3 抛 `InsufficientFunds("alice")`（`src/minibank/ledger.py:25-26`）；
- 异常虽然按契约抛出，但**本金已经入账、手续费没收、没有回滚**——账本处于半应用状态，客户端看到异常会以为「什么都没发生」，实际 `bob` 已经拿到钱，这就是原子性被破坏。若调用方重试，还会造成重复转账。

**第二条破坏路径（由 1 的取整 bug 触发）**：费用可能算成 0，于是第 34 行的 `withdraw(source, 0)` 会在本金已转移**之后**抛 `ValueError("withdrawal must be positive")`（`src/minibank/ledger.py:23-24`）——同样是「先转账、后失败、无回滚」。当前 `test_transfer_is_atomic_when_fee_unaffordable` 用 1002 的余额正好落在这个分支上：floor 得 fee=2，`1002-1000=2` 够扣，所以**根本没抛 `InsufficientFunds`**（测试报 `DID NOT RAISE`，见 `tests/test_service.py:24-30`），资金被错误地全额转走，余额也不再是 `tests/test_service.py:29-30` 断言的 1002 / 0。

## 3. 涉及函数与异常一览

| 环节 | 位置 | 作用 / 问题 |
|---|---|---|
| `fee_for` | `src/minibank/service.py:8-17` | 校验 + `// 10_000` 向下取整，缺 `ceil` 与 1 分下限（`src/minibank/service.py:17`） |
| `transfer_with_fee` | `src/minibank/service.py:20-35` | 先 `transfer` 后 `withdraw`，缺 `cents + fee` 的预检查与回滚（`src/minibank/service.py:32-34`） |
| `Ledger.transfer` | `src/minibank/ledger.py:29-37` | 只按 `cents` 校验余额（`src/minibank/ledger.py:34-35`），随即扣款入账（`src/minibank/ledger.py:36-37`） |
| `Ledger.withdraw` | `src/minibank/ledger.py:22-27` | 余额不足抛 `InsufficientFunds`（`src/minibank/ledger.py:25-26`）；`cents <= 0` 抛 `ValueError`（`src/minibank/ledger.py:23-24`） |
| `Ledger.deposit` | `src/minibank/ledger.py:17-20` | 目标入账，无补偿接口 |
| `InsufficientFunds` | `src/minibank/ledger.py:6-7` | 唯一的资金异常；在非原子路径上于「第二次写入」才抛出 |

## 4. 修复方向（仅建议，本次为只读理解任务未改动代码）

1. `fee_for` 改为真向上取整并加下限，例如 `max(1, -(-(cents * fee_bps) // 10_000))`（或 `(cents*fee_bps + 9_999) // 10_000` 再 `max(1, ...)`），使其符合 `src/minibank/service.py:11` 的文档。
2. `transfer_with_fee` 在**任何写入之前**做一次合并检查：`if ledger.balance(source) < cents + fee: raise InsufficientFunds(source)`，然后再执行 `transfer` + `withdraw`；更彻底的做法是给 `Ledger` 增加一个单事务方法（如 `transfer_with_fee_atomic`）一次性校验并原子地扣 `cents + fee`、贷记 `cents`，从而恢复 `src/minibank/service.py:29-30` 承诺的 all-or-nothing 语义。

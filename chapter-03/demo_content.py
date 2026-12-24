"""Shared task text and scripts used by tests, demos and live-run helpers."""

from __future__ import annotations

SERVICE_REL = "src/minibank/service.py"
LEDGER_REL = "src/minibank/ledger.py"

TEST_FIX_TASK = (
    "修复 demo 仓库 MiniBank 的缺陷：让 tests/ 下所有测试通过。"
    "只允许修改 src/ 下的 Python 源码；先阅读代码和测试失败信息，再修复。"
)
UNDERSTAND_TASK = (
    "请解释 fee_for 的取整规则，以及 transfer_with_fee 在余额不足以支付手续费时"
    "为什么会违反原子性、涉及哪些函数与异常。必须给出带行号的代码引用。"
)

FIXED_SERVICE = '''"""Fee-charging transfers built on top of :class:`minibank.ledger.Ledger`."""

from __future__ import annotations

from .ledger import InsufficientFunds, Ledger


def fee_for(cents: int, fee_bps: int = 25) -> int:
    """Return the fee for transferring ``cents``.

    The fee is ``ceil(cents * fee_bps / 10_000)`` and is never less than 1 cent.
    """
    if cents <= 0:
        raise ValueError("cents must be positive")
    if fee_bps < 0:
        raise ValueError("fee_bps must be non-negative")
    fee = (cents * fee_bps + 9_999) // 10_000
    return max(1, fee)


def transfer_with_fee(
    ledger: Ledger,
    source: str,
    target: str,
    cents: int,
    fee_bps: int = 25,
) -> int:
    """Transfer ``cents`` from source to target and charge the fee to source.

    Returns the fee.  The operation is all-or-nothing: if source cannot cover
    ``cents + fee``, ``InsufficientFunds`` is raised and no balance changes.
    """
    fee = fee_for(cents, fee_bps)
    if ledger.balance(source) < cents + fee:
        raise InsufficientFunds(source)
    ledger.transfer(source, target, cents)
    ledger.withdraw(source, fee)
    return fee
'''

MODIFIED_SERVICE_COMMENT = FIXED_SERVICE + "\n# a comment added after the first green test run\n"

UNDERSTAND_ANSWER = (
    "结论：fee_for 当前使用向下取整，且缺少 1 分保底，违反 service.py 中的文档约定"
    "（见 `src/minibank/service.py:1-35`）。transfer_with_fee 先调用 ledger.transfer 再 withdraw 手续费"
    "（`src/minibank/service.py:1-35`）；当余额够转账但不够 cents+fee 时，withdraw 抛出 "
    "InsufficientFunds，而钱已转出，因此破坏原子性（ledger 的实现见 "
    "`src/minibank/ledger.py:20-30`）。"
)

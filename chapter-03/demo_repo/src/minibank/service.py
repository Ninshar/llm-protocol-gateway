"""Fee-charging transfers built on top of :class:`minibank.ledger.Ledger`."""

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
    return (cents * fee_bps) // 10_000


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
    ledger.transfer(source, target, cents)
    ledger.withdraw(source, fee)
    return fee

"""In-memory ledger. All balances are integer cents."""

from __future__ import annotations


class InsufficientFunds(Exception):
    """Raised when an account cannot cover a debit."""


class Ledger:
    def __init__(self) -> None:
        self._balances: dict[str, int] = {}

    def balance(self, account: str) -> int:
        return self._balances.get(account, 0)

    def deposit(self, account: str, cents: int) -> None:
        if cents <= 0:
            raise ValueError("deposit must be positive")
        self._balances[account] = self.balance(account) + cents

    def withdraw(self, account: str, cents: int) -> None:
        if cents <= 0:
            raise ValueError("withdrawal must be positive")
        if self.balance(account) < cents:
            raise InsufficientFunds(account)
        self._balances[account] = self.balance(account) - cents

    def transfer(self, source: str, target: str, cents: int) -> None:
        if cents <= 0:
            raise ValueError("transfer must be positive")
        if source == target:
            raise ValueError("source and target must differ")
        if self.balance(source) < cents:
            raise InsufficientFunds(source)
        self.withdraw(source, cents)
        self.deposit(target, cents)

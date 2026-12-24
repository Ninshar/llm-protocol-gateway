import pytest

from minibank.ledger import InsufficientFunds, Ledger


def test_deposit_and_withdraw():
    ledger = Ledger()
    ledger.deposit("alice", 500)
    ledger.withdraw("alice", 120)
    assert ledger.balance("alice") == 380


def test_transfer_moves_money():
    ledger = Ledger()
    ledger.deposit("alice", 500)
    ledger.transfer("alice", "bob", 200)
    assert ledger.balance("alice") == 300
    assert ledger.balance("bob") == 200


def test_transfer_rejects_overdraft():
    ledger = Ledger()
    ledger.deposit("alice", 100)
    with pytest.raises(InsufficientFunds):
        ledger.transfer("alice", "bob", 101)
    assert ledger.balance("alice") == 100
    assert ledger.balance("bob") == 0

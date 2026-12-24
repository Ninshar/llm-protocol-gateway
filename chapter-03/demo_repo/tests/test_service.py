import pytest

from minibank.ledger import InsufficientFunds, Ledger
from minibank.service import fee_for, transfer_with_fee


def test_fee_rounds_up():
    assert fee_for(1000, 25) == 3


def test_fee_has_one_cent_minimum():
    assert fee_for(100, 25) == 1


def test_transfer_charges_fee_to_source():
    ledger = Ledger()
    ledger.deposit("alice", 10_000)
    fee = transfer_with_fee(ledger, "alice", "bob", 1_000, 25)
    assert fee == 3
    assert ledger.balance("alice") == 8_997
    assert ledger.balance("bob") == 1_000


def test_transfer_is_atomic_when_fee_unaffordable():
    ledger = Ledger()
    ledger.deposit("alice", 1_002)
    with pytest.raises(InsufficientFunds):
        transfer_with_fee(ledger, "alice", "bob", 1_000, 25)
    assert ledger.balance("alice") == 1_002
    assert ledger.balance("bob") == 0

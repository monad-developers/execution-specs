"""MIP-11 priority fee accounting across transaction types."""

from typing import Any

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    Block,
    BlockchainTestFiller,
    Transaction,
    TransactionReceipt,
)

from .helpers import deploy_balance_reader, observer_tx
from .spec import (
    BASE_FEE,
    DISTRIBUTE_SELECTOR,
    DISTRIBUTION_ACCOUNT,
    MON,
    STAKING_PRECOMPILE,
    UNIT_BIAS,
    Validator,
    distribution,
    staking_storage,
)

pytestmark = [
    pytest.mark.valid_from("MONAD_NEXT"),
    pytest.mark.pre_alloc_mutable,
]

GAS_LIMIT = 1_000_000

PRIORITY_FEES_PER_GAS = [
    pytest.param(0, id="zero"),
    pytest.param(1, id="one_wei"),
    pytest.param(10**12, id="typical"),
    # The fee stays below 2**256 / UNIT_BIAS, where the pool accumulator's
    # intermediate product no longer fits 256 bits.
    pytest.param(10**34, id="huge"),
]
assert GAS_LIMIT * 10**34 * UNIT_BIAS < 2**256


def typed_tx(
    pre: Alloc,
    tx_type: int,
    *,
    priority_fee_per_gas: int,
    value: int = 0,
    **fields: Any,
) -> Transaction:
    """
    Return a transaction of ``tx_type`` paying ``priority_fee_per_gas``
    above the base fee.

    Before EIP-1559 the priority fee is the gas price in excess of the
    base fee.
    """
    max_fee_per_gas = BASE_FEE + priority_fee_per_gas
    fields |= {
        "ty": tx_type,
        "gas_limit": GAS_LIMIT,
        "value": value,
        "sender": pre.fund_eoa(
            GAS_LIMIT * max_fee_per_gas + value + 100 * MON
        ),
    }
    if tx_type in (0, 1):
        fields["gas_price"] = max_fee_per_gas
    elif tx_type in (2, 4):
        fields["max_fee_per_gas"] = max_fee_per_gas
        fields["max_priority_fee_per_gas"] = priority_fee_per_gas
    else:
        raise ValueError(f"Unknown transaction type: {tx_type}")
    if tx_type == 4:
        fields["authorization_list"] = [
            AuthorizationTuple(
                address=Address(0x1234), nonce=0, signer=pre.fund_eoa(0)
            )
        ]
    return Transaction(**fields)


def _staking_post_account(validator: Validator, amount: int) -> Account:
    """Return the expected staking account after distributing ``amount``."""
    storage = staking_storage([validator])
    dist = distribution(validator, amount)
    storage.update(dist.storage)
    return Account(nonce=1, balance=dist.staking_balance, storage=storage)


@pytest.mark.with_all_tx_types
@pytest.mark.parametrize("priority_fee_per_gas", PRIORITY_FEES_PER_GAS)
def test_priority_fee(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    tx_type: int,
    priority_fee_per_gas: int,
) -> None:
    """
    The priority fee of every transaction type, charged on the full gas
    limit, is credited to the distribution account and distributed.
    """
    fee = GAS_LIMIT * priority_fee_per_gas
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    reader = deploy_balance_reader(pre)

    tx = typed_tx(
        pre,
        tx_type,
        priority_fee_per_gas=priority_fee_per_gas,
        to=pre.fund_eoa(0),
    )

    blockchain_test(
        pre=pre,
        post={
            reader: Account(storage={1: 1 + fee}),
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, fee),
        },
        blocks=[
            Block(
                fee_recipient=validator.auth,
                txs=[tx, observer_tx(pre, reader, 1)],
            )
        ],
    )


@pytest.mark.with_all_tx_types
@pytest.mark.parametrize("with_input", [False, True])
def test_tx_to_distribution_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    tx_type: int,
    with_input: bool,
) -> None:
    """
    A transaction to the distribution account credits its priority fee
    whether it succeeds or reverts, and its value only when it succeeds.
    """
    priority_fee_per_gas = 10**12
    fee = GAS_LIMIT * priority_fee_per_gas
    value = 5 * MON
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    reader = deploy_balance_reader(pre)

    tx = typed_tx(
        pre,
        tx_type,
        priority_fee_per_gas=priority_fee_per_gas,
        value=value,
        to=DISTRIBUTION_ACCOUNT,
        data=DISTRIBUTE_SELECTOR + bytes(12) + bytes(validator.auth)
        if with_input
        else b"",
        expected_receipt=TransactionReceipt(status=0 if with_input else 1),
    )

    total = fee + (0 if with_input else value)
    blockchain_test(
        pre=pre,
        post={
            reader: Account(storage={1: 1 + total}),
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, total),
        },
        blocks=[
            Block(
                fee_recipient=validator.auth,
                txs=[tx, observer_tx(pre, reader, 1)],
            )
        ],
    )


def test_priority_fee_capped_by_max_fee(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    The distribution account is credited the effective priority fee: the
    maximum priority fee capped by the maximum fee less the base fee.
    """
    effective_priority_fee_per_gas = 5
    fee = GAS_LIMIT * effective_priority_fee_per_gas
    reader = deploy_balance_reader(pre)

    max_fee_per_gas = BASE_FEE + effective_priority_fee_per_gas
    tx = Transaction(
        gas_limit=GAS_LIMIT,
        max_fee_per_gas=max_fee_per_gas,
        max_priority_fee_per_gas=max_fee_per_gas,
        to=pre.fund_eoa(0),
        sender=pre.fund_eoa(),
    )

    blockchain_test(
        pre=pre,
        post={
            reader: Account(storage={1: 1 + fee}),
            DISTRIBUTION_ACCOUNT: None,
        },
        blocks=[Block(txs=[tx, observer_tx(pre, reader, 1)])],
    )

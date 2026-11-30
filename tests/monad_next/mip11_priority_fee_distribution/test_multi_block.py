"""MIP-11 distribution across multiple blocks."""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    Op,
    Transaction,
)

from .helpers import deploy_balance_reader, make_fee_tx, observer_tx
from .spec import (
    BASE_FEE,
    DISTRIBUTION_ACCOUNT,
    MON,
    STAKING_PRECOMPILE,
    Validator,
    distribution,
    staking_storage,
)

pytestmark = [
    pytest.mark.valid_from("MONAD_NEXT"),
    pytest.mark.pre_alloc_mutable,
]


def test_two_blocks(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Distribution runs once per block and the pool accumulator grows.

    Each block carries a fee-bearing transaction; the distribution
    account is emptied every block and the validator pool reflects both
    blocks' fees.
    """
    fee = 4 * MON
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )

    blocks = [
        Block(fee_recipient=validator.auth, txs=[make_fee_tx(pre, fee)])
        for _ in range(2)
    ]

    # Two equal distributions accumulate linearly into the pool.
    dist = distribution(validator, 2 * fee)
    storage = staking_storage([validator])
    storage.update(dist.storage)

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: Account(
                nonce=1, balance=dist.staking_balance, storage=storage
            ),
        },
        blocks=blocks,
    )


def test_balance_accrues_and_resets(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    The distribution account's balance grows with each transfer and each
    priority fee, and the next block starts from zero.

    A transaction's priority fee is credited after its execution, so its
    own code does not observe it.
    """
    fee1 = 2 * MON
    fee2 = 3 * MON
    fee3 = 4 * MON
    call_value = 5 * MON
    tx_value = 7 * MON
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )

    balance_plus_one = Op.ADD(1, Op.BALANCE(DISTRIBUTION_ACCOUNT))
    reader = deploy_balance_reader(pre)
    slot_before_call = 1
    slot_after_call = 2
    transferrer = pre.deploy_contract(
        Op.SSTORE(slot_before_call, balance_plus_one)
        + Op.CALL(address=DISTRIBUTION_ACCOUNT, value=call_value)
        + Op.SSTORE(slot_after_call, balance_plus_one),
        balance=call_value,
    )

    block1 = Block(
        fee_recipient=validator.auth,
        txs=[
            observer_tx(pre, reader, 1, fee=fee1),
            observer_tx(pre, reader, 2),
            Transaction(
                gas_limit=200_000,
                max_fee_per_gas=BASE_FEE,
                max_priority_fee_per_gas=0,
                to=transferrer,
                sender=pre.fund_eoa(),
            ),
            make_fee_tx(pre, fee2).copy(
                to=DISTRIBUTION_ACCOUNT, value=tx_value
            ),
            observer_tx(pre, reader, 3),
        ],
    )
    block2 = Block(
        fee_recipient=validator.auth,
        txs=[
            observer_tx(pre, reader, 4, fee=fee3),
            observer_tx(pre, reader, 5),
        ],
    )

    block1_total = fee1 + call_value + tx_value + fee2
    dist = distribution(validator, block1_total + fee3)
    storage = staking_storage([validator])
    storage.update(dist.storage)

    blockchain_test(
        pre=pre,
        post={
            reader: Account(
                storage={
                    1: 1,
                    2: 1 + fee1,
                    3: 1 + block1_total,
                    4: 1,
                    5: 1 + fee3,
                }
            ),
            transferrer: Account(
                balance=0,
                storage={
                    slot_before_call: 1 + fee1,
                    slot_after_call: 1 + fee1 + call_value,
                },
            ),
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: Account(
                nonce=1, balance=dist.staking_balance, storage=storage
            ),
        },
        blocks=[block1, block2],
    )

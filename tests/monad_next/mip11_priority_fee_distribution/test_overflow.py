"""
MIP-11 distribution arithmetic on 256-bit words.

Staking arithmetic does not wrap. The distribution system transaction
cannot revert, so an overflow in it invalidates the block.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    Transaction,
    TransactionException,
)

from .spec import (
    BASE_FEE,
    DEL_REWARDS,
    DISTRIBUTION_ACCOUNT,
    MON,
    STAKING_PRECOMPILE,
    UNIT_BIAS,
    VE_ACC_REWARD_PER_TOKEN,
    VE_UNCLAIMED_REWARDS,
    Validator,
    delegator_slot,
    distribute_tx,
    distribution,
    staking_storage,
    val_exec_slot,
)

pytestmark = [
    pytest.mark.valid_from("MONAD_NEXT"),
    pytest.mark.pre_alloc_mutable,
]

MAX_UINT256 = 2**256 - 1

overflows = pytest.mark.exception_test


@pytest.mark.parametrize(
    "overflow", [False, pytest.param(True, marks=overflows)]
)
@pytest.mark.parametrize(
    "step",
    [
        "commission_product",
        "commission_sum",
        "reward_per_token_product",
        "reward_per_token_sum",
        "unclaimed_rewards_sum",
    ],
)
def test_distribution_overflow(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    step: str,
    overflow: bool,
) -> None:
    """
    Each multiplication and each accumulator update of the distribution
    accepts the largest result that fits 256 bits and fails one above it.
    """
    val_id = 1
    auth = pre.fund_eoa(0)
    commission_rate = 0
    preset: dict[int, int] = {}
    if step == "commission_product":
        # The whole balance is commission, so no other step is reached.
        commission_rate = MON
        total = MAX_UINT256 // MON + overflow
    elif step == "commission_sum":
        commission_rate = MON
        total = 5 * MON
        preset[delegator_slot(val_id, auth, DEL_REWARDS)] = (
            MAX_UINT256 - total + overflow
        )
    elif step == "reward_per_token_product":
        total = MAX_UINT256 // UNIT_BIAS + overflow
    elif step == "reward_per_token_sum":
        total = 5 * MON
        preset[val_exec_slot(val_id, VE_ACC_REWARD_PER_TOKEN)] = (
            MAX_UINT256 - total * UNIT_BIAS // MON + overflow
        )
    elif step == "unclaimed_rewards_sum":
        total = 5 * MON
        preset[val_exec_slot(val_id, VE_UNCLAIMED_REWARDS)] = (
            MAX_UINT256 - total + overflow
        )
    else:
        raise ValueError(f"Unknown step: {step}")

    validator = Validator(
        val_id=val_id, auth=auth, stake=MON, commission=commission_rate
    )
    storage = staking_storage([validator]) | preset
    pre[STAKING_PRECOMPILE] = Account(nonce=1, storage=dict(storage))
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=total)

    system_tx = distribute_tx(validator.auth)
    if overflow:
        error = TransactionException.SYSTEM_TRANSACTION_FAILED
        blockchain_test(
            pre=pre,
            post={
                DISTRIBUTION_ACCOUNT: Account(balance=total),
                STAKING_PRECOMPILE: Account(
                    nonce=1, balance=0, storage=storage
                ),
            },
            blocks=[Block(txs=[system_tx.copy(error=error)], exception=error)],
        )
    else:
        dist = distribution(validator, total)
        for key, delta in dist.storage.items():
            storage[key] = storage.get(key, 0) + delta
        blockchain_test(
            pre=pre,
            post={
                DISTRIBUTION_ACCOUNT: None,
                STAKING_PRECOMPILE: Account(
                    nonce=1, balance=dist.staking_balance, storage=storage
                ),
            },
            blocks=[Block(txs=[system_tx])],
        )


@pytest.mark.parametrize(
    "overflow", [False, pytest.param(True, marks=overflows)]
)
def test_priority_fee_overflow(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    overflow: bool,
) -> None:
    """
    A priority fee too large for the pool accumulator's product fails the
    distribution system transaction of its block.
    """
    gas_limit = 10**6
    priority_fee_per_gas = MAX_UINT256 // UNIT_BIAS // gas_limit + overflow
    fee = gas_limit * priority_fee_per_gas
    assert (fee * UNIT_BIAS > MAX_UINT256) == overflow
    max_fee_per_gas = BASE_FEE + priority_fee_per_gas
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    staking = Account(nonce=1, storage=staking_storage([validator]))
    pre[STAKING_PRECOMPILE] = staking

    tx = Transaction(
        gas_limit=gas_limit,
        max_fee_per_gas=max_fee_per_gas,
        max_priority_fee_per_gas=priority_fee_per_gas,
        to=pre.fund_eoa(0),
        sender=pre.fund_eoa(gas_limit * max_fee_per_gas + 100 * MON),
    )
    system_tx = distribute_tx(validator.auth)

    if overflow:
        error = TransactionException.SYSTEM_TRANSACTION_FAILED
        blockchain_test(
            pre=pre,
            post={STAKING_PRECOMPILE: staking},
            blocks=[
                Block(txs=[tx, system_tx.copy(error=error)], exception=error)
            ],
        )
    else:
        dist = distribution(validator, fee)
        blockchain_test(
            pre=pre,
            post={
                DISTRIBUTION_ACCOUNT: None,
                STAKING_PRECOMPILE: Account(
                    nonce=1,
                    balance=dist.staking_balance,
                    storage=staking_storage([validator]) | dist.storage,
                ),
            },
            blocks=[Block(txs=[tx, system_tx])],
        )

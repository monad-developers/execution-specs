"""MIP-11 block validation of system transactions."""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    BlockException,
    Transaction,
    TransactionException,
)

from .spec import (
    DISTRIBUTE_SELECTOR,
    DISTRIBUTION_ACCOUNT,
    KEY_PROPOSER_VAL_ID,
    MON,
    REWARD_SELECTOR,
    STAKING_PRECOMPILE,
    SYSTEM_SENDER,
    Validator,
    distribute_tx,
    reward_tx,
    staking_storage,
)

pytestmark = [
    pytest.mark.valid_from("MONAD_NEXT"),
    pytest.mark.pre_alloc_mutable,
]

misplaced = pytest.mark.exception_test


@pytest.mark.parametrize(
    "order",
    [
        "reward_user_distribute",
        pytest.param("empty_block", marks=misplaced),
        pytest.param("distribute_missing", marks=misplaced),
        pytest.param("distribute_user", marks=misplaced),
        pytest.param("distribute_user_distribute", marks=misplaced),
        pytest.param("user_distribute_distribute", marks=misplaced),
        pytest.param("user_reward_distribute", marks=misplaced),
        pytest.param("user_signed_distribute", marks=misplaced),
        pytest.param("other_selector_last", marks=misplaced),
    ],
)
def test_system_transaction_placement(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    order: str,
) -> None:
    """
    A block ends with its only distribution system transaction and every
    other system transaction precedes the first user transaction.
    """
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    storage = staking_storage([validator])
    pre[STAKING_PRECOMPILE] = Account(nonce=1, storage=dict(storage))
    leader = validator.auth
    user_tx = Transaction(to=pre.fund_eoa(0), sender=pre.fund_eoa())

    omit = False
    if order == "reward_user_distribute":
        txs = [reward_tx(leader), user_tx, distribute_tx(leader, nonce=1)]
    elif order == "empty_block":
        txs = []
        omit = True
    elif order == "distribute_missing":
        txs = [user_tx]
        omit = True
    elif order == "distribute_user":
        txs = [distribute_tx(leader), user_tx]
    elif order == "distribute_user_distribute":
        txs = [distribute_tx(leader), user_tx, distribute_tx(leader, nonce=1)]
    elif order == "user_distribute_distribute":
        txs = [user_tx, distribute_tx(leader), distribute_tx(leader, nonce=1)]
    elif order == "user_reward_distribute":
        txs = [user_tx, reward_tx(leader), distribute_tx(leader, nonce=1)]
    elif order == "user_signed_distribute":
        txs = [
            Transaction(
                to=DISTRIBUTION_ACCOUNT,
                data=distribute_tx(leader).data,
                sender=pre.fund_eoa(),
            )
        ]
        omit = True
    elif order == "other_selector_last":
        txs = [
            distribute_tx(leader).copy(
                data=REWARD_SELECTOR + bytes(12) + bytes(leader)
            )
        ]
    else:
        raise ValueError(f"Unknown order: {order}")

    valid = order == "reward_user_distribute"
    post: dict[Address, Account | None] = {SYSTEM_SENDER: Account.NONEXISTENT}
    if valid:
        storage[KEY_PROPOSER_VAL_ID] = validator.val_id << 192
        post = {
            SYSTEM_SENDER: Account(nonce=2),
            STAKING_PRECOMPILE: Account(nonce=1, storage=storage),
        }

    blockchain_test(
        pre=pre,
        post=post,
        blocks=[
            Block(
                txs=txs,
                omit_distribution_system_transaction=omit,
                exception=None
                if valid
                else BlockException.SYSTEM_TRANSACTION_MISPLACED,
            )
        ],
    )


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "field",
    [
        "gas_limit",
        "gas_price",
        "value",
        "type",
        "target",
        "create",
        "short_input",
        "long_input",
        "dirty_padding",
        "reward_target",
        "reward_gas_limit",
    ],
)
def test_malformed_system_transaction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    field: str,
) -> None:
    """
    A block with a system transaction that differs in one field from a
    well-formed one is invalid.
    """
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    leader = validator.auth
    distribute = distribute_tx(leader)

    omit = False
    if field == "gas_limit":
        txs = [distribute.copy(gas_limit=1)]
    elif field == "gas_price":
        txs = [distribute.copy(gas_price=1)]
    elif field == "value":
        txs = [distribute.copy(value=1)]
    elif field == "type":
        txs = [
            distribute.copy(
                ty=2,
                gas_price=None,
                max_fee_per_gas=0,
                max_priority_fee_per_gas=0,
            )
        ]
    elif field == "target":
        txs = [distribute.copy(to=STAKING_PRECOMPILE)]
        omit = True
    elif field == "create":
        txs = [distribute.copy(to=None)]
        omit = True
    elif field == "short_input":
        txs = [distribute.copy(data=DISTRIBUTE_SELECTOR + bytes(31))]
    elif field == "long_input":
        txs = [distribute.copy(data=DISTRIBUTE_SELECTOR + bytes(33))]
    elif field == "dirty_padding":
        txs = [
            distribute.copy(
                data=DISTRIBUTE_SELECTOR + b"\x01" + bytes(11) + bytes(leader)
            )
        ]
    elif field == "reward_target":
        txs = [
            reward_tx(leader).copy(to=DISTRIBUTION_ACCOUNT),
            distribute_tx(leader, nonce=1),
        ]
    elif field == "reward_gas_limit":
        txs = [
            reward_tx(leader).copy(gas_limit=1),
            distribute_tx(leader, nonce=1),
        ]
    else:
        raise ValueError(f"Unknown field: {field}")

    blockchain_test(
        pre=pre,
        post={SYSTEM_SENDER: Account.NONEXISTENT},
        blocks=[
            Block(
                txs=txs,
                omit_distribution_system_transaction=omit,
                exception=BlockException.INVALID_SYSTEM_TRANSACTION,
            )
        ],
    )


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "state_nonce,tx_nonce,error",
    [
        (0, 1, TransactionException.NONCE_MISMATCH_TOO_HIGH),
        (1, 0, TransactionException.NONCE_MISMATCH_TOO_LOW),
    ],
)
def test_distribution_system_transaction_nonce(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    state_nonce: int,
    tx_nonce: int,
    error: TransactionException,
) -> None:
    """
    A distribution system transaction whose nonce differs from the system
    sender's nonce invalidates the block.
    """
    if state_nonce:
        pre[SYSTEM_SENDER] = Account(nonce=state_nonce)
    leader = pre.fund_eoa(0)

    blockchain_test(
        pre=pre,
        post={},
        blocks=[
            Block(
                txs=[distribute_tx(leader, nonce=tx_nonce).copy(error=error)],
                exception=error,
            )
        ],
    )

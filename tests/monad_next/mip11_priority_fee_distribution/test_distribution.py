"""
MIP-11 priority fee distribution to a validator pool.

The distribution system transaction ending each block credits the block
leader's pool accumulator (commission to the auth delegator), matching
the staking precompile's storage layout and accumulator math. The
framework appends it naming the block's fee recipient as block leader.

Spec: https://mips.monad.xyz/MIPs/MIP-11
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    Bytecode,
    Header,
    Op,
    Transaction,
    TransactionReceipt,
)

from .helpers import FEE_TX_GAS, make_fee_tx, make_fee_txs
from .spec import (
    BASE_FEE,
    DISTRIBUTION_ACCOUNT,
    DUST_THRESHOLD,
    KEY_PROPOSER_VAL_ID,
    MON,
    RESERVE_BALANCE,
    STAKING_PRECOMPILE,
    SYSTEM_SENDER,
    UNIT_BIAS,
    Validator,
    distribute_tx,
    distribution,
    reward_tx,
    staking_storage,
    validator_rewarded_log,
)

pytestmark = [
    pytest.mark.valid_from("MONAD_NEXT"),
    pytest.mark.pre_alloc_mutable,
]


def _staking_post_account(validator: Validator, fee: int) -> Account:
    """Return the expected staking account after distributing ``fee``."""
    storage = staking_storage([validator])
    dist = distribution(validator, fee)
    storage.update(dist.storage)
    return Account(nonce=1, balance=dist.staking_balance, storage=storage)


@pytest.mark.parametrize(
    "fee",
    [
        pytest.param(DUST_THRESHOLD - 1, id="below_dust"),
        pytest.param(DUST_THRESHOLD, id="dust_threshold"),
        pytest.param(MON, id="one_mon"),
        pytest.param(1_000_000 * MON, id="million_mon"),
        pytest.param(1_000_001 * MON, id="over_million_mon"),
        pytest.param(10**30, id="huge"),
    ],
)
def test_fee_amounts(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fee: int,
) -> None:
    """
    Distribute accumulated fees of varying size to the leader's pool.

    Sub-dust fees are burned; everything at or above the dust threshold
    is distributed (there is no upper cap). The distribution account is
    emptied.
    """
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=fee)

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, fee),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=[])],
    )


def test_commission_credited_to_auth(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """A nonzero commission is credited to the auth delegator's rewards."""
    fee = 10 * MON
    validator = Validator(
        val_id=1, auth=pre.fund_eoa(0), stake=MON, commission=10**17
    )
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=fee)

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, fee),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=[])],
    )


@pytest.mark.parametrize("leader_is_validator", [False, True])
def test_block_leader_selects_pool(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    leader_is_validator: bool,
) -> None:
    """
    Distribution keys off the block leader named in the system
    transaction, not the reward-syscall proposer or the coinbase.

    The coinbase and the rewarded proposer are one validator; the block
    leader is either another validator, whose pool is credited, or an
    unregistered address, which burns the balance.
    """
    fee = 5 * MON
    proposer = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    other = Validator(val_id=2, auth=pre.fund_eoa(0), stake=MON)
    storage = staking_storage([proposer, other])
    pre[STAKING_PRECOMPILE] = Account(nonce=1, storage=dict(storage))
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=fee)

    leader = other.auth if leader_is_validator else pre.nonexistent_account()

    storage[KEY_PROPOSER_VAL_ID] = proposer.val_id << 192
    balance = 0
    if leader_is_validator:
        dist = distribution(other, fee)
        storage.update(dist.storage)
        balance = dist.staking_balance

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: Account(
                nonce=1, balance=balance, storage=storage
            ),
        },
        blocks=[
            Block(
                fee_recipient=proposer.auth,
                txs=[reward_tx(proposer.auth), distribute_tx(leader, nonce=1)],
            )
        ],
    )


@pytest.mark.parametrize(
    "fee",
    [
        pytest.param(FEE_TX_GAS, id="below_dust"),
        pytest.param(DUST_THRESHOLD, id="dust_threshold"),
    ],
)
def test_distribution_receipt(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fee: int,
) -> None:
    """
    The distribution system transaction logs the validator reward only
    when it credits the pool, and adds no gas to the block.
    """
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )

    distributed = fee >= DUST_THRESHOLD
    system_tx = distribute_tx(validator.auth).copy(
        expected_receipt=TransactionReceipt(
            status=1,
            # Monad charges the fee transaction its full gas limit.
            cumulative_gas_used=FEE_TX_GAS,
            logs=[validator_rewarded_log(validator, fee)]
            if distributed
            else [],
        )
    )

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, fee),
        },
        blocks=[Block(txs=[make_fee_tx(pre, fee), system_tx])],
    )


@pytest.mark.parametrize(
    "total,commission_rate,commission,distributed",
    [
        pytest.param(DUST_THRESHOLD, 0, 0, DUST_THRESHOLD, id="dust"),
        pytest.param(
            DUST_THRESHOLD - 1, 0, 0, DUST_THRESHOLD - 1, id="below_dust"
        ),
        pytest.param(
            2 * DUST_THRESHOLD,
            MON // 2,
            DUST_THRESHOLD,
            DUST_THRESHOLD,
            id="half_commission_remainder_dust",
        ),
        pytest.param(
            2 * DUST_THRESHOLD - 1,
            MON // 2,
            DUST_THRESHOLD - 1,
            DUST_THRESHOLD,
            id="half_commission_rounds_down",
        ),
        pytest.param(
            2 * DUST_THRESHOLD - 2,
            MON // 2,
            DUST_THRESHOLD - 1,
            DUST_THRESHOLD - 1,
            id="half_commission_remainder_below_dust",
        ),
        pytest.param(
            DUST_THRESHOLD + 1,
            DUST_THRESHOLD,
            1,
            DUST_THRESHOLD,
            id="one_wei_commission_remainder_dust",
        ),
        pytest.param(
            DUST_THRESHOLD,
            DUST_THRESHOLD,
            1,
            DUST_THRESHOLD - 1,
            id="one_wei_commission_remainder_below_dust",
        ),
        pytest.param(
            DUST_THRESHOLD,
            DUST_THRESHOLD - 1,
            0,
            DUST_THRESHOLD,
            id="commission_rounds_to_zero",
        ),
        pytest.param(
            DUST_THRESHOLD, MON, DUST_THRESHOLD, 0, id="full_commission"
        ),
        pytest.param(MON, MON - 1, MON - 1, 1, id="almost_full_commission"),
        pytest.param(1, MON, 1, 0, id="one_wei_full_commission"),
        pytest.param(1, MON // 2, 0, 1, id="one_wei_half_commission"),
    ],
)
def test_commission_and_dust_boundaries(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    total: int,
    commission_rate: int,
    commission: int,
    distributed: int,
) -> None:
    """
    The commission rounds down and is always credited; the remainder is
    distributed, with the validator reward log as the only log, when it
    reaches the dust threshold and burned otherwise.
    """
    validator = Validator(
        val_id=1, auth=pre.fund_eoa(0), stake=MON, commission=commission_rate
    )
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=total)

    credited = distributed if distributed >= DUST_THRESHOLD else 0
    expected = distribution(validator, total)
    assert expected.staking_balance == commission + credited

    system_tx = distribute_tx(validator.auth).copy(
        expected_receipt=TransactionReceipt(
            status=1,
            logs=[validator_rewarded_log(validator, credited)]
            if credited
            else [],
        )
    )

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, total),
        },
        blocks=[Block(txs=[system_tx])],
    )


@pytest.mark.parametrize("stake", [3 * MON, 7 * MON + 1, 10**27 + 1])
def test_reward_per_token_rounds_down(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    stake: int,
) -> None:
    """
    The pool accumulator grows by the distributed amount per unit of
    stake, rounded down.
    """
    fee = DUST_THRESHOLD + 1
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=stake)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=fee)
    assert (fee * UNIT_BIAS) % stake != 0

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, fee),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=[])],
    )


@pytest.mark.parametrize(
    "balance",
    [
        pytest.param(RESERVE_BALANCE // 2, id="below_reserve"),
        pytest.param(RESERVE_BALANCE, id="reserve"),
        pytest.param(2 * RESERVE_BALANCE, id="above_reserve"),
    ],
)
def test_distribution_ignores_reserve_balance(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    balance: int,
) -> None:
    """
    The system transaction spends the distribution account's whole
    balance; the reserve balance rule does not hold any of it back.
    """
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=balance)

    system_tx = distribute_tx(validator.auth).copy(
        expected_receipt=TransactionReceipt(
            status=1, logs=[validator_rewarded_log(validator, balance)]
        )
    )

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, balance),
        },
        blocks=[Block(txs=[system_tx])],
    )


def test_block_proposer_pays_priority_fee(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    A priority fee paid by the block proposer, who is also the coinbase,
    is distributed to the pool and not returned to the proposer.
    """
    fee = 6 * MON
    priority_fee_per_gas = fee // FEE_TX_GAS
    max_fee_per_gas = BASE_FEE + priority_fee_per_gas
    proposer_balance = 100 * MON
    validator = Validator(
        val_id=1, auth=pre.fund_eoa(proposer_balance), stake=MON
    )
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )

    tx = Transaction(
        gas_limit=FEE_TX_GAS,
        max_fee_per_gas=max_fee_per_gas,
        max_priority_fee_per_gas=priority_fee_per_gas,
        to=pre.fund_eoa(0),
        sender=validator.auth,
    )

    blockchain_test(
        pre=pre,
        post={
            validator.auth: Account(
                # Monad charges the full gas limit.
                balance=proposer_balance - FEE_TX_GAS * max_fee_per_gas
            ),
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, fee),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=[tx])],
    )


@pytest.mark.parametrize("n_blocks", [1, 3])
def test_empty_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    n_blocks: int,
) -> None:
    """
    A block holding only the distribution system transaction, with
    nothing to distribute, uses no gas and changes only the system
    sender's nonce.
    """
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    staking = Account(nonce=1, storage=staking_storage([validator]))
    pre[STAKING_PRECOMPILE] = staking

    blocks = [
        Block(
            fee_recipient=validator.auth,
            txs=[
                distribute_tx(validator.auth, nonce=nonce).copy(
                    expected_receipt=TransactionReceipt(
                        status=1, cumulative_gas_used=0, logs=[]
                    )
                )
            ],
            header_verify=Header(gas_used=0),
        )
        for nonce in range(n_blocks)
    ]

    blockchain_test(
        pre=pre,
        post={
            SYSTEM_SENDER: Account(nonce=n_blocks),
            DISTRIBUTION_ACCOUNT: Account.NONEXISTENT,
            STAKING_PRECOMPILE: staking,
        },
        blocks=blocks,
    )


@pytest.mark.parametrize("n_txs", [1, 3])
def test_priority_fee_from_gas(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    n_txs: int,
) -> None:
    """
    Priority fees paid by real transactions accrue to the distribution
    account and are distributed to the leader's pool.
    """
    total_fee = 6 * MON
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )

    txs = make_fee_txs(pre, total_fee, n_txs)

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, total_fee),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=txs)],
    )


@pytest.mark.parametrize(
    "halt",
    [Op.STOP, pytest.param(Op.REVERT(0, 0), id="revert"), Op.INVALID],
)
def test_reverted_fee_distributed(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    halt: Bytecode,
) -> None:
    """
    A transaction's priority fee is distributed regardless of outcome.

    The full gas limit is charged whether the call halts, reverts, or
    hits an invalid opcode, so the same fee accrues and the pool receives
    the same reward.
    """
    fee = 6 * MON
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )

    target = pre.deploy_contract(halt)
    priority = fee // FEE_TX_GAS
    fee_tx = Transaction(
        gas_limit=FEE_TX_GAS,
        max_fee_per_gas=BASE_FEE + priority,
        max_priority_fee_per_gas=priority,
        to=target,
        sender=pre.fund_eoa(FEE_TX_GAS * (BASE_FEE + priority) + 11 * MON),
    )

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, fee),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=[fee_tx])],
    )


# MIP-4 reserve balance: an account's ending balance may not drop below
# this except via a qualifying emptying transaction.
RESERVE_BALANCE = 10 * MON


@pytest.mark.parametrize("violated", [False, True])
def test_reserve_violation_fee_distributed(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    violated: bool,
) -> None:
    """
    A transaction reverting on a reserve-balance violation still pays its
    priority fee, so the pool receives the same reward as on success.

    The sender is delegated, so it never qualifies for the
    emptying-transaction exception. It sends value on top of gas: at the
    reserve the spend dips below it and the transaction reverts; funded
    above the reserve it succeeds. The priority fee accrues either way.
    """
    fee = 4 * MON
    value = MON
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )

    slot = 0x1
    target = pre.deploy_contract(Op.SSTORE(slot, 1))
    priority = fee // FEE_TX_GAS
    gas_cost = FEE_TX_GAS * (BASE_FEE + priority)
    balance = (
        RESERVE_BALANCE
        if violated
        else RESERVE_BALANCE + gas_cost + value + MON
    )
    fee_tx = Transaction(
        gas_limit=FEE_TX_GAS,
        max_fee_per_gas=BASE_FEE + priority,
        max_priority_fee_per_gas=priority,
        to=target,
        value=value,
        sender=pre.fund_eoa(balance, delegation=Address(0x0111)),
    )

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, fee),
            # The value transfers and marker persist only on success.
            target: (
                Account(balance=0, storage={})
                if violated
                else Account(balance=value, storage={slot: 1})
            ),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=[fee_tx])],
    )


def test_in_block_transfer_distributed(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    A plain value transfer into the distribution account during the
    block is distributed to the leader's pool: distribution forwards the
    account's whole balance, not only accumulated priority fees.
    """
    transfer = 5 * MON
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )

    transfer_tx = Transaction(
        gas_limit=100_000,
        max_fee_per_gas=BASE_FEE,
        max_priority_fee_per_gas=0,
        to=DISTRIBUTION_ACCOUNT,
        value=transfer,
        sender=pre.fund_eoa(transfer + 11 * MON),
    )

    blockchain_test(
        pre=pre,
        post={
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, transfer),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=[transfer_tx])],
    )

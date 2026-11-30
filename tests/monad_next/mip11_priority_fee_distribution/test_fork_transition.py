"""
MIP-11 priority fee routing across the fork boundary.

Before the fork a transaction's priority fee is paid to the block
coinbase; at and after the fork it accrues to the distribution account
and is distributed to the block leader's pool. The same fee-bearing
transaction routes differently on each side of the boundary.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
)

from .helpers import make_fee_tx
from .spec import (
    DISTRIBUTION_ACCOUNT,
    MON,
    STAKING_PRECOMPILE,
    Validator,
    distribute_tx,
    distribution,
    staking_storage,
)

pytestmark = [pytest.mark.pre_alloc_mutable]


@pytest.mark.valid_at_transition_to("MONAD_NEXT", subsequent_forks=True)
def test_priority_fee_routing_across_fork(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    A fee-bearing transaction pays the coinbase before the fork and the
    block leader's pool after it.

    The pre-fork block credits the coinbase with the whole priority fee;
    the post-fork block routes the same fee to the distribution account
    and distributes it to the pool, crediting the coinbase nothing.
    """
    fee = 2 * MON
    coinbase = pre.nonexistent_account()
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )

    pre_fork = Block(
        timestamp=14_999,
        fee_recipient=coinbase,
        txs=[make_fee_tx(pre, fee)],
    )
    post_fork = Block(
        timestamp=15_000,
        fee_recipient=coinbase,
        txs=[make_fee_tx(pre, fee), distribute_tx(validator.auth)],
    )

    dist = distribution(validator, fee)
    storage = staking_storage([validator])
    storage.update(dist.storage)

    blockchain_test(
        pre=pre,
        post={
            # Only the pre-fork block paid the coinbase.
            coinbase: Account(balance=fee),
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: Account(
                nonce=1, balance=dist.staking_balance, storage=storage
            ),
        },
        blocks=[pre_fork, post_fork],
    )

"""
Ethereum Virtual Machine (EVM) DISTRIBUTION PRECOMPILED CONTRACT.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

Implementation of the distribution account precompiled contract (MIP-11).
"""

from typing import Tuple

from ethereum_types.numeric import U256

from ethereum.state import Address

from ...blocks import Log
from ...state_tracker import (
    TransactionState,
    create_ether,
    get_account,
    set_account_balance,
)
from ...vm import Evm
from ...vm.exceptions import RevertInMonadPrecompile
from . import DISTRIBUTION_ADDRESS, STAKING_ADDRESS
from .staking import (
    DUST_THRESHOLD,
    MON,
    apply_commission_to_auth_account,
    checked_mul_div,
    read_auth_address,
    read_consensus_commission,
    read_consensus_stake,
    read_val_id,
    staking_distribute,
    validator_exists,
)

# keccak256("syscallDistribute(address)")[:4]
SELECTOR_SYSCALL_DISTRIBUTE = bytes.fromhex("720a5e1d")


def distribution(evm: Evm) -> None:
    """
    Accept plain transfers to the distribution account.

    A call with empty input succeeds at no cost, so the account collects
    the value sent to it. The account's only method is the distribution
    syscall, which is reachable solely through the distribution system
    transaction (see ``syscall_distribute``); a call with any
    input reverts with "method not supported".

    Reverts consume all gas provided to the call frame.

    Parameters
    ----------
    evm :
        The current EVM frame.

    """
    if len(evm.message.data) == 0:
        return

    evm.output = b"method not supported"
    raise RevertInMonadPrecompile


def syscall_distribute(
    tx_state: TransactionState, block_leader: Address
) -> Tuple[Log, ...]:
    """
    Distribute the distribution account's balance (MIP-11
    ``distribution_account.syscall_distribute(block_leader)``).

    Reached only through the distribution system transaction; the
    ``distribution`` precompile rejects it. Return the logs to include in
    the transaction's receipt.

    An arithmetic overflow fails the system transaction (see
    ``staking.checked``).
    """
    # 1. Load balance and clear it for the block.
    total_balance = int(get_account(tx_state, DISTRIBUTION_ADDRESS).balance)
    if total_balance == 0:
        return ()
    set_account_balance(tx_state, DISTRIBUTION_ADDRESS, U256(0))

    # 2. Resolve the block leader's validator id.
    val_id = read_val_id(tx_state, block_leader)

    # The spec leaves an unknown or inactive block leader undefined. The
    # system transaction cannot revert and the balance is already
    # cleared, so the balance is burned.
    if val_id == 0 or not validator_exists(tx_state, val_id):
        return ()
    active_stake = read_consensus_stake(tx_state, val_id)
    if active_stake == 0:
        return ()

    # 3-4. Commission on the pool's commission rate.
    # Divergence from the spec's ``val_consensus``: the epoch-boundary
    # snapshot view is not modeled here (equal off epoch boundaries).
    commission_rate = read_consensus_commission(tx_state, val_id)
    commission_amount = checked_mul_div(total_balance, commission_rate, MON)
    distribute_amount = total_balance - commission_amount

    # 5. Credit commission to the auth delegator (always, before the dust
    #    check). The drained balance moves into the staking contract.
    create_ether(tx_state, STAKING_ADDRESS, U256(commission_amount))
    apply_commission_to_auth_account(
        tx_state,
        val_id,
        read_auth_address(tx_state, val_id),
        commission_amount,
    )
    if distribute_amount < DUST_THRESHOLD:
        return ()

    # 6. Distribute the remainder to the validator pool.
    create_ether(tx_state, STAKING_ADDRESS, U256(distribute_amount))
    log = staking_distribute(
        tx_state,
        val_id,
        DISTRIBUTION_ADDRESS,
        distribute_amount,
        active_stake,
    )
    return (log,)

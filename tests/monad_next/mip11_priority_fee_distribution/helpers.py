"""Transaction helpers for MIP-11 tests."""

from execution_testing import Address, Alloc, Hash, Op, Transaction

from .spec import BASE_FEE, DISTRIBUTION_ACCOUNT, MON

# Gas limit used by fee-bearing transactions. The accumulated priority
# fee is exactly ``gas_limit * priority_fee_per_gas`` (Monad charges the
# full gas limit), so a fee divisible by this value is reproduced
# exactly.
FEE_TX_GAS = 10**6


def make_fee_tx(
    pre: Alloc,
    fee: int,
    *,
    gas_limit: int = FEE_TX_GAS,
) -> Transaction:
    """
    Return a transaction whose priority fee equals ``fee`` exactly.

    ``fee`` must be divisible by ``gas_limit``.
    """
    assert fee % gas_limit == 0, "fee must be divisible by gas_limit"
    priority = fee // gas_limit
    max_fee = BASE_FEE + priority
    gas_cost = gas_limit * max_fee
    return Transaction(
        gas_limit=gas_limit,
        max_fee_per_gas=max_fee,
        max_priority_fee_per_gas=priority,
        to=pre.fund_eoa(0),
        sender=pre.fund_eoa(gas_cost + 11 * MON),
    )


def make_fee_txs(
    pre: Alloc,
    total_fee: int,
    n_txs: int,
    *,
    gas_limit: int = FEE_TX_GAS,
) -> list[Transaction]:
    """Return ``n_txs`` transactions whose priority fees sum to ``fee``."""
    assert total_fee % n_txs == 0, "total_fee must be divisible by n_txs"
    return [
        make_fee_tx(pre, total_fee // n_txs, gas_limit=gas_limit)
        for _ in range(n_txs)
    ]


def deploy_balance_reader(pre: Alloc) -> Address:
    """
    Deploy a contract storing the distribution account's balance, plus
    one, at the slot given in calldata.
    """
    return pre.deploy_contract(
        Op.SSTORE(
            Op.CALLDATALOAD(0), Op.ADD(1, Op.BALANCE(DISTRIBUTION_ACCOUNT))
        )
    )


def observer_tx(
    pre: Alloc, reader: Address, slot: int, *, fee: int = 0
) -> Transaction:
    """
    Return a transaction that has ``reader`` record the distribution
    account's balance at ``slot`` and pays ``fee`` as its priority fee.
    """
    gas_limit = 100_000
    assert fee % gas_limit == 0, "fee must be divisible by gas_limit"
    priority_fee_per_gas = fee // gas_limit
    return Transaction(
        gas_limit=gas_limit,
        max_fee_per_gas=BASE_FEE + priority_fee_per_gas,
        max_priority_fee_per_gas=priority_fee_per_gas,
        to=reader,
        data=Hash(slot),
        sender=pre.fund_eoa(),
    )

"""
MIP-11 distribution account precompile.

The distribution account accepts plain transfers: a call with empty
input succeeds. Its only method is the distribution syscall, which only
the distribution system transaction reaches, so a call with any input
reverts. The distribution system transaction empties whatever balance
the account holds at the end of the block.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    Block,
    BlockchainTestFiller,
    Bytecode,
    CodeGasMeasure,
    Fork,
    Op,
    Transaction,
    TransactionReceipt,
)
from execution_testing import Macros as Om

from .helpers import FEE_TX_GAS, make_fee_tx
from .spec import (
    BASE_FEE,
    DISTRIBUTE_SELECTOR,
    DISTRIBUTION_ACCOUNT,
    EMPTY_CODE_HASH,
    MON,
    REWARD_SELECTOR,
    STAKING_PRECOMPILE,
    Validator,
    distribution,
    staking_storage,
)

pytestmark = [
    pytest.mark.valid_from("MONAD_NEXT"),
    pytest.mark.pre_alloc_mutable,
]

slot_size = 0x1
slot_hash = 0x2
slot_balance = 0x3
slot_copy = 0x4
slot_success = 0x5
slot_gas = 0x6
slot_return_size = 0x7
slot_return_value = 0x8
slot_all_gas_consumed = 0x9

GAS_LIMIT = 1_000_000

NOT_SUPPORTED = b"method not supported"

LEADER_ARGUMENT = bytes(12) + bytes(Address(0xBEEF))

INPUTS = [
    pytest.param(DISTRIBUTE_SELECTOR + LEADER_ARGUMENT, id="distribute"),
    pytest.param(DISTRIBUTE_SELECTOR, id="distribute_no_argument"),
    pytest.param(
        DISTRIBUTE_SELECTOR + LEADER_ARGUMENT + b"\x00",
        id="distribute_extra_byte",
    ),
    pytest.param(DISTRIBUTE_SELECTOR[:3], id="short_selector"),
    pytest.param(b"\x00", id="zero_byte"),
    pytest.param(bytes.fromhex("deadbeef"), id="unknown_selector"),
    pytest.param(REWARD_SELECTOR + LEADER_ARGUMENT, id="reward"),
]


def _staking_post_account(validator: Validator, amount: int) -> Account:
    """Return the expected staking account after distributing ``amount``."""
    storage = staking_storage([validator])
    dist = distribution(validator, amount)
    storage.update(dist.storage)
    return Account(nonce=1, balance=dist.staking_balance, storage=storage)


@pytest.mark.parametrize("funded", [False, True])
def test_introspection(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    funded: bool,
) -> None:
    """EXTCODESIZE/HASH/COPY and BALANCE see an account without code."""
    balance = 3 * MON if funded else 0
    if funded:
        pre[DISTRIBUTION_ACCOUNT] = Account(balance=balance)

    code = (
        Op.SSTORE(slot_size, Op.EXTCODESIZE(DISTRIBUTION_ACCOUNT))
        + Op.SSTORE(slot_hash, Op.EXTCODEHASH(DISTRIBUTION_ACCOUNT))
        + Op.SSTORE(slot_balance, Op.BALANCE(DISTRIBUTION_ACCOUNT))
        + Op.EXTCODECOPY(DISTRIBUTION_ACCOUNT, 0, 0, 32)
        + Op.SSTORE(slot_copy, Op.MLOAD(0))
    )
    contract = pre.deploy_contract(code)

    tx = Transaction(gas_limit=GAS_LIMIT, to=contract, sender=pre.fund_eoa())

    blockchain_test(
        pre=pre,
        post={
            contract: Account(
                storage={
                    slot_size: 0,
                    slot_hash: EMPTY_CODE_HASH if funded else 0,
                    slot_balance: balance,
                    slot_copy: 0,
                }
            ),
            # Any balance read above is burned by the distribution.
            DISTRIBUTION_ACCOUNT: None,
        },
        blocks=[Block(txs=[tx])],
    )


@pytest.mark.with_all_call_opcodes
def test_empty_input_call(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
) -> None:
    """
    A call with empty input succeeds and costs a warm account access.
    """
    call = call_opcode(
        gas=100_000, address=DISTRIBUTION_ACCOUNT, address_warm=True
    )
    code = (
        CodeGasMeasure(code=call, extra_stack_items=1, sstore_key=slot_gas)
        + Op.SSTORE(slot_success, call)
        + Op.SSTORE(slot_return_size, Op.ADD(1, Op.RETURNDATASIZE))
    )
    contract = pre.deploy_contract(code)

    tx = Transaction(gas_limit=GAS_LIMIT, to=contract, sender=pre.fund_eoa())

    blockchain_test(
        pre=pre,
        post={
            contract: Account(
                storage={
                    slot_gas: call.gas_cost(fork),
                    slot_success: 1,
                    slot_return_size: 1,
                }
            ),
        },
        blocks=[Block(txs=[tx])],
    )


@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: call_opcode in (Op.CALL, Op.CALLCODE)
)
def test_transfer(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    A CALL with value and empty input credits the distribution account.

    CALLCODE keeps the value in the caller.
    """
    value = 5 * MON
    funded = 1
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=funded)
    code = Op.SSTORE(
        slot_success, call_opcode(address=DISTRIBUTION_ACCOUNT, value=value)
    ) + Op.SSTORE(slot_balance, Op.BALANCE(DISTRIBUTION_ACCOUNT))
    contract = pre.deploy_contract(code, balance=value)

    tx = Transaction(gas_limit=GAS_LIMIT, to=contract, sender=pre.fund_eoa())

    transferred = call_opcode == Op.CALL
    blockchain_test(
        pre=pre,
        post={
            contract: Account(
                balance=0 if transferred else value,
                storage={
                    slot_success: 1,
                    slot_balance: funded + (value if transferred else 0),
                },
            ),
            DISTRIBUTION_ACCOUNT: None,
        },
        blocks=[Block(txs=[tx])],
    )


@pytest.mark.parametrize(
    "made_alive_by",
    [
        None,
        "priority_fee",
        "zero_priority_fee",
        "tx_transfer",
        "call_transfer",
        "previous_block",
    ],
)
def test_transfer_new_account_charge(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    made_alive_by: str | None,
) -> None:
    """
    A value transfer to the distribution account pays the new account
    charge while the account holds no balance.

    The account holds a balance from the first priority fee or transfer
    of a block until the distribution system transaction empties it.
    """
    first_call = Op.CALL(address=DISTRIBUTION_ACCOUNT, value=1)
    earlier_txs = []
    earlier_blocks = []
    if made_alive_by is None:
        account_new = True
    elif made_alive_by == "priority_fee":
        earlier_txs = [make_fee_tx(pre, FEE_TX_GAS)]
        account_new = False
    elif made_alive_by == "zero_priority_fee":
        earlier_txs = [make_fee_tx(pre, 0)]
        account_new = True
    elif made_alive_by == "tx_transfer":
        earlier_txs = [
            Transaction(
                to=DISTRIBUTION_ACCOUNT, value=1, sender=pre.fund_eoa()
            )
        ]
        account_new = False
    elif made_alive_by == "call_transfer":
        account_new = False
    elif made_alive_by == "previous_block":
        earlier_blocks = [Block(txs=[make_fee_tx(pre, FEE_TX_GAS)])]
        account_new = True
    else:
        raise ValueError(f"Unknown case: {made_alive_by}")

    call = Op.CALL(
        address=DISTRIBUTION_ACCOUNT,
        value=1,
        value_transfer=True,
        account_new=account_new,
        address_warm=True,
    )
    storage = {slot_gas: call.gas_cost(fork) - fork.call_value_stipend()}
    code = Bytecode()
    if made_alive_by == "call_transfer":
        code += Op.SSTORE(slot_success, first_call)
        storage[slot_success] = 1
    code += CodeGasMeasure(code=call, extra_stack_items=1, sstore_key=slot_gas)
    contract = pre.deploy_contract(code, balance=2)

    tx = Transaction(gas_limit=GAS_LIMIT, to=contract, sender=pre.fund_eoa())

    blockchain_test(
        pre=pre,
        post={
            contract: Account(storage=storage),
            DISTRIBUTION_ACCOUNT: None,
        },
        blocks=[*earlier_blocks, Block(txs=[*earlier_txs, tx])],
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize("calldata", INPUTS)
def test_call_with_input_reverts(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
    calldata: bytes,
) -> None:
    """
    A call with any input reverts with "method not supported" and leaves
    the distribution account's balance in place.
    """
    funded = 3 * MON
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=funded)
    return_offset = 0x100
    code = (
        Om.MSTORE(calldata, 0)
        + Op.SSTORE(
            slot_success,
            call_opcode(
                gas=100_000,
                address=DISTRIBUTION_ACCOUNT,
                args_size=len(calldata),
            ),
        )
        + Op.SSTORE(slot_return_size, Op.RETURNDATASIZE)
        + Op.RETURNDATACOPY(return_offset, 0, Op.RETURNDATASIZE)
        + Op.SSTORE(slot_return_value, Op.MLOAD(return_offset))
        + Op.SSTORE(slot_balance, Op.BALANCE(DISTRIBUTION_ACCOUNT))
    )
    contract = pre.deploy_contract(code, storage={slot_success: 1})

    tx = Transaction(gas_limit=GAS_LIMIT, to=contract, sender=pre.fund_eoa())

    blockchain_test(
        pre=pre,
        post={
            contract: Account(
                storage={
                    slot_success: 0,
                    slot_return_size: len(NOT_SUPPORTED),
                    slot_return_value: NOT_SUPPORTED.ljust(32, b"\x00"),
                    slot_balance: funded,
                }
            ),
        },
        blocks=[Block(txs=[tx])],
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize("calldata", INPUTS)
def test_revert_consumes_all_gas(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
    calldata: bytes,
) -> None:
    """A reverting call consumes all gas provided to the call frame."""
    code = (
        Om.MSTORE(calldata, 0)
        + Op.SSTORE(slot_success, 1)
        + Op.SSTORE(slot_all_gas_consumed, 2)
        + Op.SSTORE(
            slot_success,
            call_opcode(
                gas=Op.GAS,
                address=DISTRIBUTION_ACCOUNT,
                args_size=len(calldata),
            ),
        )
        + Op.SSTORE(slot_all_gas_consumed, Op.LT(Op.GAS, GAS_LIMIT // 64))
    )
    contract = pre.deploy_contract(code)

    tx = Transaction(gas_limit=GAS_LIMIT, to=contract, sender=pre.fund_eoa())

    blockchain_test(
        pre=pre,
        post={
            contract: Account(
                storage={slot_success: 0, slot_all_gas_consumed: 1}
            ),
        },
        blocks=[Block(txs=[tx])],
    )


@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: call_opcode in (Op.CALL, Op.CALLCODE)
)
def test_call_with_input_keeps_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """A reverting call with value leaves the value with the caller."""
    value = 5 * MON
    funded = 1
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=funded)
    calldata = DISTRIBUTE_SELECTOR + LEADER_ARGUMENT
    code = (
        Om.MSTORE(calldata, 0)
        + Op.SSTORE(
            slot_success,
            call_opcode(
                gas=100_000,
                address=DISTRIBUTION_ACCOUNT,
                value=value,
                args_size=len(calldata),
            ),
        )
        + Op.SSTORE(slot_balance, Op.BALANCE(DISTRIBUTION_ACCOUNT))
    )
    contract = pre.deploy_contract(
        code, balance=value, storage={slot_success: 1}
    )

    tx = Transaction(gas_limit=GAS_LIMIT, to=contract, sender=pre.fund_eoa())

    blockchain_test(
        pre=pre,
        post={
            contract: Account(
                balance=value,
                storage={slot_success: 0, slot_balance: funded},
            ),
        },
        blocks=[Block(txs=[tx])],
    )


@pytest.mark.parametrize("with_input", [False, True])
def test_top_level_tx(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    with_input: bool,
) -> None:
    """
    A transaction to the distribution account transfers its value when
    it has no input and reverts when it names the distribution syscall.

    The reverted call distributes nothing: the pool is credited once, by
    the system transaction.
    """
    value = 5 * MON
    funded = 3 * MON
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    pre[DISTRIBUTION_ACCOUNT] = Account(balance=funded)

    sender_balance = 100 * MON
    sender = pre.fund_eoa(sender_balance)
    tx = Transaction(
        gas_limit=GAS_LIMIT,
        max_fee_per_gas=BASE_FEE,
        max_priority_fee_per_gas=0,
        to=DISTRIBUTION_ACCOUNT,
        value=value,
        data=DISTRIBUTE_SELECTOR + bytes(12) + bytes(validator.auth)
        if with_input
        else b"",
        sender=sender,
        expected_receipt=TransactionReceipt(status=0 if with_input else 1),
    )

    transferred = 0 if with_input else value
    blockchain_test(
        pre=pre,
        post={
            sender: Account(
                # Monad charges the full gas limit.
                balance=sender_balance - GAS_LIMIT * BASE_FEE - transferred
            ),
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(
                validator, funded + transferred
            ),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=[tx])],
    )


@pytest.mark.parametrize("value", [0, 5 * MON])
def test_selfdestruct_beneficiary(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    value: int,
) -> None:
    """A contract may name the account as SELFDESTRUCT beneficiary."""
    contract = pre.deploy_contract(
        Op.SELFDESTRUCT(DISTRIBUTION_ACCOUNT), balance=value
    )

    tx = Transaction(gas_limit=GAS_LIMIT, to=contract, sender=pre.fund_eoa())

    blockchain_test(
        pre=pre,
        post={
            # Predeployed contract: EIP-6780 keeps it, drained to 0.
            contract: Account(balance=0),
            DISTRIBUTION_ACCOUNT: None,
        },
        blocks=[Block(txs=[tx])],
    )


@pytest.mark.with_all_call_opcodes
def test_call_delegating_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    A call to an account delegating to the distribution account reverts
    without return data and consumes all gas, even with empty input.
    """
    delegator = pre.fund_eoa()
    code = (
        Op.SSTORE(slot_success, 1)
        + Op.SSTORE(slot_all_gas_consumed, 2)
        + Op.SSTORE(slot_return_size, 1)
        + Op.SSTORE(slot_success, call_opcode(gas=Op.GAS, address=delegator))
        + Op.SSTORE(slot_return_size, Op.RETURNDATASIZE)
        + Op.SSTORE(slot_all_gas_consumed, Op.LT(Op.GAS, GAS_LIMIT // 64))
    )
    contract = pre.deploy_contract(code)

    tx = Transaction(
        gas_limit=GAS_LIMIT,
        to=contract,
        sender=pre.fund_eoa(),
        authorization_list=[
            AuthorizationTuple(
                address=DISTRIBUTION_ACCOUNT, nonce=0, signer=delegator
            )
        ],
    )

    blockchain_test(
        pre=pre,
        post={
            delegator: Account(
                nonce=1,
                code=b"\xef\x01\x00" + bytes(DISTRIBUTION_ACCOUNT),
            ),
            contract: Account(
                storage={
                    slot_success: 0,
                    slot_return_size: 0,
                    slot_all_gas_consumed: 1,
                }
            ),
        },
        blocks=[Block(txs=[tx])],
    )


@pytest.mark.parametrize("value", [0, 5 * MON])
def test_tx_to_delegating_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    value: int,
) -> None:
    """
    A transaction to an account delegating to the distribution account
    reverts, so the delegating account receives no value.
    """
    delegator_balance = 1
    delegator = pre.fund_eoa(
        delegator_balance, delegation=DISTRIBUTION_ACCOUNT
    )
    sender_balance = 100 * MON
    sender = pre.fund_eoa(sender_balance)

    tx = Transaction(
        gas_limit=GAS_LIMIT,
        max_fee_per_gas=BASE_FEE,
        max_priority_fee_per_gas=0,
        to=delegator,
        value=value,
        sender=sender,
        expected_receipt=TransactionReceipt(status=0),
    )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=sender_balance - GAS_LIMIT * BASE_FEE),
            delegator: Account(balance=delegator_balance),
        },
        blocks=[Block(txs=[tx])],
    )


def test_delegating_account_pays_priority_fee(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    An account delegating to the distribution account still sends
    transactions, and its priority fee is distributed.
    """
    priority_fee_per_gas = 10**12
    fee = GAS_LIMIT * priority_fee_per_gas
    validator = Validator(val_id=1, auth=pre.fund_eoa(0), stake=MON)
    pre[STAKING_PRECOMPILE] = Account(
        nonce=1, storage=staking_storage([validator])
    )
    delegator = pre.fund_eoa(100 * MON, delegation=DISTRIBUTION_ACCOUNT)
    contract = pre.deploy_contract(Op.SSTORE(slot_success, 1))

    tx = Transaction(
        gas_limit=GAS_LIMIT,
        max_fee_per_gas=BASE_FEE + priority_fee_per_gas,
        max_priority_fee_per_gas=priority_fee_per_gas,
        to=contract,
        sender=delegator,
    )

    blockchain_test(
        pre=pre,
        post={
            contract: Account(storage={slot_success: 1}),
            DISTRIBUTION_ACCOUNT: None,
            STAKING_PRECOMPILE: _staking_post_account(validator, fee),
        },
        blocks=[Block(fee_recipient=validator.auth, txs=[tx])],
    )

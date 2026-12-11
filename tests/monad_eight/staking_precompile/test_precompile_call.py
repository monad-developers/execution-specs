"""
Tests for staking precompile call behavior.

Only calls with an unsupported method are covered: the staking methods
themselves are not modelled.

Tests cover:
- Input validation (selector, size)
- Gas consumption and out-of-gas behavior
- Different call opcodes (CALL, DELEGATECALL, CALLCODE, STATICCALL)
- Value transfer with calls
"""

from enum import Enum, auto, unique

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    Bytecode,
    Op,
    StateTestFiller,
    Transaction,
)
from execution_testing.forks.helpers import Fork
from execution_testing.test_types.receipt_types import TransactionReceipt

from .helpers import generous_gas
from .spec import Spec, ref_spec_staking

REFERENCE_SPEC_GIT_PATH = ref_spec_staking.git_path
REFERENCE_SPEC_VERSION = ref_spec_staking.version

slot_code_worked = 0x1
value_code_worked = 0x1234
slot_call_success = 0x2
slot_return_size = 0x3
slot_return_value = 0x4
slot_ret_buffer_value = 0x5
slot_all_gas_consumed = 0x6

# Bytecode to store the selector at mem[28:32]
SELECTOR_SETUP = Op.MSTORE(0, Spec.UNSUPPORTED_SELECTOR)


@unique
class CallScenario(Enum):
    """Precompile call scenarios for parametrized tests."""

    UNSUPPORTED_METHOD = auto()
    SHORT_CALLDATA = auto()
    EXTRA_CALLDATA = auto()
    NONZERO_VALUE = auto()
    NOT_CALL = auto()
    DELEGATE_TO_PRECOMPILE = auto()
    LOW_GAS = auto()

    @property
    def error_message(self) -> bytes:
        """Return raw ASCII error bytes for this scenario."""
        match self:
            case (
                CallScenario.NOT_CALL
                | CallScenario.DELEGATE_TO_PRECOMPILE
                | CallScenario.LOW_GAS
            ):
                return b""
            case (
                CallScenario.UNSUPPORTED_METHOD
                | CallScenario.SHORT_CALLDATA
                | CallScenario.EXTRA_CALLDATA
                | CallScenario.NONZERO_VALUE
            ):
                return Spec.ERROR_METHOD_NOT_SUPPORTED.encode()

    @property
    def check_priority(self) -> int:
        """Return precompile check priority."""
        if self == CallScenario.UNSUPPORTED_METHOD:
            raise AssertionError("UNSUPPORTED_METHOD has no check priority")
        order = [
            CallScenario.NOT_CALL,
            CallScenario.DELEGATE_TO_PRECOMPILE,
            CallScenario.LOW_GAS,
            CallScenario.SHORT_CALLDATA,
            CallScenario.EXTRA_CALLDATA,
            CallScenario.NONZERO_VALUE,
        ]

        return order.index(self)


def call_code(
    *scenarios: CallScenario,
    gas: int | Bytecode = Spec.FALLBACK_GAS_COST,
    ret_offset: int = 0,
    ret_size: int = 0,
    delegating_eoa: Address | None = None,
) -> Bytecode:
    """
    Generate setup + call bytecode for one or more combined scenarios.
    """
    scenario_set = set(scenarios)

    args_offset = 28
    if CallScenario.SHORT_CALLDATA in scenario_set:
        args_size = 3
    elif CallScenario.EXTRA_CALLDATA in scenario_set:
        args_size = 5
    else:
        args_size = 4
    if ret_size > 0:
        assert ret_offset >= args_offset + args_size, (
            "ret buffer must come after args buffer"
        )

    if CallScenario.LOW_GAS in scenario_set:
        gas = Spec.FALLBACK_GAS_COST - 1

    if CallScenario.NONZERO_VALUE in scenario_set:
        value = 1
    else:
        value = 0

    if CallScenario.NOT_CALL in scenario_set:
        opcode = Op.CALLCODE
    else:
        opcode = Op.CALL

    if CallScenario.DELEGATE_TO_PRECOMPILE in scenario_set:
        assert delegating_eoa is not None, (
            "delegating_eoa required for DELEGATE_TO_PRECOMPILE"
        )
        call_address = delegating_eoa
    else:
        call_address = Spec.STAKING_PRECOMPILE

    return SELECTOR_SETUP + opcode(
        gas=gas,
        address=call_address,
        value=value,
        args_offset=args_offset,
        args_size=args_size,
        ret_offset=ret_offset,
        ret_size=ret_size,
    )


def delegation_setup(
    pre: Alloc, *scenarios: CallScenario
) -> tuple[Address | None, list[AuthorizationTuple] | None]:
    """
    Return an EOA delegating to the precompile with its authorization
    list, if the scenarios need one.
    """
    if CallScenario.DELEGATE_TO_PRECOMPILE not in scenarios:
        return None, None
    delegating_eoa = pre.fund_eoa()
    return delegating_eoa, [
        AuthorizationTuple(
            address=Spec.STAKING_PRECOMPILE,
            nonce=0,
            signer=delegating_eoa,
        )
    ]


pytestmark = [
    pytest.mark.valid_from("MONAD_EIGHT"),
    pytest.mark.pre_alloc_group(
        "staking_precompile_tests",
        reason="Tests staking precompile",
    ),
]


def _mload_of(msg: bytes) -> int:
    """
    Compute the MLOAD uint256 value after a raw error message is written
    to a zero-initialised memory slot. CALL copies msg to mem[offset],
    MLOAD then reads 32 bytes big-endian with trailing zeros.
    """
    return int.from_bytes((msg + b"\x00" * 32)[:32], "big")


@pytest.mark.parametrize(
    "input_size",
    [
        pytest.param(0, id="empty"),
        pytest.param(1, id="one_byte"),
        pytest.param(2, id="two_bytes"),
        pytest.param(3, id="three_bytes"),
        pytest.param(4, id="exact"),
        pytest.param(5, id="one_extra"),
        pytest.param(8, id="four_extra"),
        pytest.param(36, id="one_word_argument"),
        pytest.param(1028, id="large"),
    ],
)
def test_input_size(
    state_test: StateTestFiller,
    pre: Alloc,
    input_size: int,
    fork: Fork,
) -> None:
    """
    Test that an unsupported method reverts with any input size.
    """
    # Store selector at mem[0:4], extra bytes at mem[4:]
    contract = (
        Op.MSTORE(0, Spec.UNSUPPORTED_SELECTOR + b"\xff" * 28)
        + Op.SSTORE(slot_call_success, 1)
        + Op.SSTORE(
            slot_call_success,
            Op.CALL(
                gas=Spec.FALLBACK_GAS_COST,
                address=Spec.STAKING_PRECOMPILE,
                args_offset=0,
                args_size=input_size,
            ),
        )
        + Op.SSTORE(slot_return_size, Op.RETURNDATASIZE)
        + Op.SSTORE(slot_code_worked, value_code_worked)
    )
    contract_address = pre.deploy_contract(contract)

    tx = Transaction(
        gas_limit=generous_gas(fork),
        to=contract_address,
        sender=pre.fund_eoa(),
    )

    state_test(
        pre=pre,
        post={
            contract_address: Account(
                storage={
                    slot_call_success: 0,
                    slot_return_size: len(Spec.ERROR_METHOD_NOT_SUPPORTED),
                    slot_code_worked: value_code_worked,
                }
            ),
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "selector",
    [
        pytest.param(0x00000000, id="zero_selector"),
        pytest.param(0xFFFFFFFF, id="max_selector"),
        pytest.param(Spec.UNSUPPORTED_SELECTOR, id="unsupported_selector"),
        # dippedIntoReserve() of the reserve balance precompile
        pytest.param(0x3A61584E, id="reserve_balance_selector"),
    ],
)
def test_selector(
    state_test: StateTestFiller,
    pre: Alloc,
    selector: int,
    fork: Fork,
) -> None:
    """
    Test that selectors of unsupported methods cause revert.
    """
    contract = (
        Op.PUSH4(selector)
        + Op.PUSH1(0)
        + Op.MSTORE  # Selector at mem[28:32]
        + Op.SSTORE(slot_call_success, 1)
        + Op.SSTORE(
            slot_call_success,
            Op.CALL(
                gas=Spec.FALLBACK_GAS_COST,
                address=Spec.STAKING_PRECOMPILE,
                args_offset=28,
                args_size=4,
            ),
        )
        + Op.SSTORE(slot_return_size, Op.RETURNDATASIZE)
        + Op.SSTORE(slot_code_worked, value_code_worked)
    )
    contract_address = pre.deploy_contract(contract)

    tx = Transaction(
        gas_limit=generous_gas(fork),
        to=contract_address,
        sender=pre.fund_eoa(),
    )

    state_test(
        pre=pre,
        post={
            contract_address: Account(
                storage={
                    slot_call_success: 0,
                    slot_return_size: len(Spec.ERROR_METHOD_NOT_SUPPORTED),
                    slot_code_worked: value_code_worked,
                }
            ),
        },
        tx=tx,
    )


@pytest.mark.parametrize("enough_gas", [True, False])
def test_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    enough_gas: bool,
) -> None:
    """
    Test that precompile consumes expected gas.

    The call fails either way: the error message is returned only when
    the gas covers the charge.
    """
    gas = Spec.FALLBACK_GAS_COST if enough_gas else Spec.FALLBACK_GAS_COST - 1

    contract = (
        SELECTOR_SETUP
        + Op.SSTORE(slot_call_success, 1)
        + Op.SSTORE(
            slot_call_success,
            Op.CALL(
                gas=gas,
                address=Spec.STAKING_PRECOMPILE,
                args_offset=28,
                args_size=4,
            ),
        )
        # Offset by one to tell an empty return from an untouched slot.
        + Op.SSTORE(slot_return_size, Op.ADD(1, Op.RETURNDATASIZE))
        + Op.SSTORE(slot_code_worked, value_code_worked)
    )
    contract_address = pre.deploy_contract(contract)

    tx = Transaction(
        to=contract_address,
        sender=pre.fund_eoa(),
        gas_limit=generous_gas(fork),
    )

    return_size = len(Spec.ERROR_METHOD_NOT_SUPPORTED) if enough_gas else 0

    state_test(
        pre=pre,
        post={
            contract_address: Account(
                storage={
                    slot_call_success: 0,
                    slot_return_size: 1 + return_size,
                    slot_code_worked: value_code_worked,
                }
            )
        },
        tx=tx,
    )


@pytest.mark.with_all_call_opcodes()
def test_call_opcodes(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    fork: Fork,
) -> None:
    """
    Test that precompile must be invoked via CALL only.

    STATICCALL, DELEGATECALL, and CALLCODE fail before the method is
    looked up, so they return no error message.
    """
    contract = (
        SELECTOR_SETUP
        + Op.SSTORE(slot_call_success, 1)
        + Op.SSTORE(
            slot_call_success,
            call_opcode(
                gas=Spec.FALLBACK_GAS_COST,
                address=Spec.STAKING_PRECOMPILE,
                args_offset=28,
                args_size=4,
            ),
        )
        # Offset by one to tell an empty return from an untouched slot.
        + Op.SSTORE(slot_return_size, Op.ADD(1, Op.RETURNDATASIZE))
        + Op.SSTORE(slot_code_worked, value_code_worked)
    )
    contract_address = pre.deploy_contract(contract)

    tx = Transaction(
        gas_limit=generous_gas(fork),
        to=contract_address,
        sender=pre.fund_eoa(),
    )

    return_size = (
        len(Spec.ERROR_METHOD_NOT_SUPPORTED) if call_opcode == Op.CALL else 0
    )

    state_test(
        pre=pre,
        post={
            contract_address: Account(
                storage={
                    slot_call_success: 0,
                    slot_return_size: 1 + return_size,
                    slot_code_worked: value_code_worked,
                }
            ),
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "scenario",
    [s for s in CallScenario if s != CallScenario.LOW_GAS],
)
# Ensures that the reverts are independent of gas sent.
@pytest.mark.parametrize(
    "gas", [Spec.FALLBACK_GAS_COST, 2 * Spec.FALLBACK_GAS_COST]
)
def test_revert_returns(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    scenario: CallScenario,
    gas: int,
) -> None:
    """
    Test return data from the precompile on each revert reason.
    """
    # Memory layout: non-overlapping buffers; args are at mem[0:64].
    ret_offset = 96
    rdc_offset = 128

    delegating_eoa, authorization_list = delegation_setup(pre, scenario)

    contract = (
        Op.SSTORE(slot_call_success, 1)
        + Op.SSTORE(
            slot_call_success,
            call_code(
                scenario,
                gas=gas,
                ret_offset=ret_offset,
                ret_size=32,
                delegating_eoa=delegating_eoa,
            ),
        )
        + Op.SSTORE(slot_return_size, Op.ADD(1, Op.RETURNDATASIZE))
        + Op.SSTORE(slot_ret_buffer_value, Op.MLOAD(ret_offset))
        + Op.RETURNDATACOPY(rdc_offset, 0, Op.RETURNDATASIZE)
        + Op.SSTORE(slot_return_value, Op.MLOAD(rdc_offset))
        + Op.SSTORE(slot_code_worked, value_code_worked)
    )
    contract_address = pre.deploy_contract(contract, balance=1)

    tx = Transaction(
        gas_limit=generous_gas(fork),
        to=contract_address,
        sender=pre.fund_eoa(),
        authorization_list=authorization_list,
    )

    err = scenario.error_message

    state_test(
        pre=pre,
        post={
            contract_address: Account(
                storage={
                    slot_call_success: 0,
                    slot_return_size: 1 + len(err),
                    slot_ret_buffer_value: _mload_of(err),
                    slot_return_value: _mload_of(err),
                    slot_code_worked: value_code_worked,
                }
            ),
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "scenario",
    [s for s in CallScenario if s != CallScenario.LOW_GAS],
)
def test_revert_consumes_all_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    scenario: CallScenario,
) -> None:
    """
    Test that precompile reverts consume all gas provided to the call frame.
    """
    gas_limit = generous_gas(fork)
    gas_threshold = gas_limit // 64

    delegating_eoa, authorization_list = delegation_setup(pre, scenario)

    contract = (
        Op.SSTORE(slot_code_worked, value_code_worked)
        + Op.SSTORE(slot_call_success, 1)
        + Op.SSTORE(slot_all_gas_consumed, 1)
        + Op.SSTORE(
            slot_call_success,
            call_code(scenario, gas=Op.GAS, delegating_eoa=delegating_eoa),
        )
        + Op.SSTORE(slot_all_gas_consumed, Op.LT(Op.GAS, gas_threshold))
    )
    contract_address = pre.deploy_contract(contract, balance=1)

    tx = Transaction(
        gas_limit=gas_limit,
        to=contract_address,
        sender=pre.fund_eoa(),
        authorization_list=authorization_list,
    )

    state_test(
        pre=pre,
        post={
            contract_address: Account(
                storage={
                    slot_code_worked: value_code_worked,
                    slot_call_success: 0,
                    slot_all_gas_consumed: 1,
                }
            ),
        },
        tx=tx,
    )


@pytest.mark.parametrize("value", [0, 1])
def test_call_with_value(
    state_test: StateTestFiller,
    pre: Alloc,
    value: int,
    fork: Fork,
) -> None:
    """
    Test that an unsupported method reverts the same with and without
    value, and that the value stays with the caller.
    """
    contract = (
        SELECTOR_SETUP
        + Op.SSTORE(slot_call_success, 1)
        + Op.SSTORE(
            slot_call_success,
            Op.CALL(
                gas=Spec.FALLBACK_GAS_COST,
                address=Spec.STAKING_PRECOMPILE,
                value=value,
                args_offset=28,
                args_size=4,
                ret_offset=32,
                ret_size=32,
            ),
        )
        + Op.SSTORE(slot_return_size, Op.RETURNDATASIZE)
        + Op.SSTORE(slot_return_value, Op.MLOAD(32))
        + Op.SSTORE(slot_code_worked, value_code_worked)
    )
    contract_address = pre.deploy_contract(contract, balance=value)

    tx = Transaction(
        gas_limit=generous_gas(fork),
        to=contract_address,
        sender=pre.fund_eoa(),
    )

    err = Spec.ERROR_METHOD_NOT_SUPPORTED.encode()

    state_test(
        pre=pre,
        post={
            contract_address: Account(
                balance=value,
                storage={
                    slot_call_success: 0,
                    slot_return_size: len(err),
                    slot_return_value: _mload_of(err),
                    slot_code_worked: value_code_worked,
                },
            ),
        },
        tx=tx,
    )


_INCOMPATIBLE_SCENARIOS = {
    frozenset({CallScenario.SHORT_CALLDATA, CallScenario.EXTRA_CALLDATA}),
}

_CHECK_ORDER_PAIRS = [
    pytest.param(s1, s2, id=f"{s1.name.lower()}__{s2.name.lower()}")
    for s1 in CallScenario
    for s2 in CallScenario
    if CallScenario.UNSUPPORTED_METHOD not in {s1, s2}
    and s1.check_priority < s2.check_priority
    and frozenset({s1, s2}) not in _INCOMPATIBLE_SCENARIOS
]


@pytest.mark.parametrize("scenario1,scenario2", _CHECK_ORDER_PAIRS)
def test_check_order(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    scenario1: CallScenario,
    scenario2: CallScenario,
) -> None:
    """
    Test precompile check priority with enum-driven failure pairs.

    Each combination triggers exactly two failure causes. The test
    derives the expected outcome from the higher-priority failure.
    """
    if frozenset({scenario1, scenario2}) == frozenset(
        {CallScenario.LOW_GAS, CallScenario.NONZERO_VALUE}
    ):
        # Edge case, where call gas stipend overrides low gas
        err = CallScenario.NONZERO_VALUE.error_message
    else:
        prevailing = min(scenario1, scenario2, key=lambda s: s.check_priority)
        err = prevailing.error_message

    # Memory layout: non-overlapping buffers; args are at mem[0:64].
    rdc_offset = 128

    delegating_eoa, authorization_list = delegation_setup(
        pre, scenario1, scenario2
    )

    contract = (
        Op.SSTORE(slot_call_success, 1)
        + Op.SSTORE(
            slot_call_success,
            call_code(scenario1, scenario2, delegating_eoa=delegating_eoa),
        )
        + Op.SSTORE(slot_return_size, Op.ADD(1, Op.RETURNDATASIZE))
        + Op.RETURNDATACOPY(rdc_offset, 0, Op.RETURNDATASIZE)
        + Op.SSTORE(slot_return_value, Op.MLOAD(rdc_offset))
        + Op.SSTORE(slot_code_worked, value_code_worked)
    )
    contract_address = pre.deploy_contract(contract, balance=1)

    tx = Transaction(
        gas_limit=generous_gas(fork),
        to=contract_address,
        sender=pre.fund_eoa(),
        authorization_list=authorization_list,
    )

    state_test(
        pre=pre,
        post={
            contract_address: Account(
                storage={
                    slot_call_success: 0,
                    slot_return_size: 1 + len(err),
                    slot_return_value: _mload_of(err),
                    slot_code_worked: value_code_worked,
                }
            ),
        },
        tx=tx,
    )


def _tx_params(
    *scenarios: CallScenario,
    pre: Alloc,
    fork: Fork,
) -> tuple[bytes, int, Address, int]:
    """
    Return (calldata, value, to, gas_limit) for a set of
    tx-level CallScenarios.
    """
    scenario_set = set(scenarios)
    calldata = Spec.UNSUPPORTED_SELECTOR

    if CallScenario.SHORT_CALLDATA in scenario_set:
        calldata = calldata[:3]
    elif CallScenario.EXTRA_CALLDATA in scenario_set:
        calldata = calldata + b"\xff"

    if CallScenario.NONZERO_VALUE in scenario_set:
        value = 1
    else:
        value = 0

    if CallScenario.DELEGATE_TO_PRECOMPILE in scenario_set:
        to: Address = pre.fund_eoa(0, delegation=Spec.STAKING_PRECOMPILE)
    else:
        to = Spec.STAKING_PRECOMPILE

    if CallScenario.LOW_GAS in scenario_set:
        intrinsic_gas = fork.transaction_intrinsic_cost_calculator()(
            calldata=calldata,
            return_cost_deducted_prior_execution=True,
        )
        gas_limit = intrinsic_gas + Spec.FALLBACK_GAS_COST - 1
    else:
        gas_limit = generous_gas(fork)

    return calldata, value, to, gas_limit


_TX_SCENARIOS = [s for s in CallScenario if s is not CallScenario.NOT_CALL]

_TX_SCENARIO_PAIRS = [
    pytest.param(s1, s2, id=f"{s1.name.lower()}__{s2.name.lower()}")
    for s1 in _TX_SCENARIOS
    for s2 in _TX_SCENARIOS
    if CallScenario.UNSUPPORTED_METHOD not in {s1, s2}
    and s1.check_priority < s2.check_priority
    and frozenset({s1, s2}) not in _INCOMPATIBLE_SCENARIOS
]


@pytest.mark.parametrize(
    "scenarios",
    [pytest.param((s,), id=s.name.lower()) for s in _TX_SCENARIOS]
    + [pytest.param(tuple(p.values), id=p.id) for p in _TX_SCENARIO_PAIRS],
)
def test_tx_revert_scenarios(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    scenarios: tuple[CallScenario, ...],
) -> None:
    """
    Test precompile behavior when called directly as the transaction
    `to`, with one or two reasons to revert.
    """
    gas_price = 10

    calldata, value, to, gas_limit = _tx_params(*scenarios, pre=pre, fork=fork)
    gas_cost = gas_limit * gas_price
    sender = pre.fund_eoa(gas_cost + value)

    tx = Transaction(
        gas_limit=gas_limit,
        max_fee_per_gas=gas_price,
        max_priority_fee_per_gas=gas_price,
        to=to,
        sender=sender,
        data=calldata,
        value=value,
        expected_receipt=TransactionReceipt(status=0),
    )

    state_test(
        pre=pre,
        post={sender: Account(balance=value)},
        tx=tx,
    )

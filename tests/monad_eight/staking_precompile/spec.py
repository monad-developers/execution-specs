"""Defines staking precompile specification constants."""

from dataclasses import dataclass

from execution_testing import Address


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_staking = ReferenceSpec("staking/staking-precompile", "main")


@dataclass(frozen=True)
class Spec:
    """Parameters of the staking precompile fallback."""

    STAKING_PRECOMPILE = Address(0x1000)

    # Charged for a call with an unsupported method.
    FALLBACK_GAS_COST = 40000

    # Not a staking method.
    UNSUPPORTED_SELECTOR = bytes.fromhex("DEADBEEF")

    ERROR_METHOD_NOT_SUPPORTED = "method not supported"

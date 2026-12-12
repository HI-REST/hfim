# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Fault models for simulating hardware faults in fault injection campaigns.

This module provides fault models that simulate radiation-induced hardware faults:
- SingleBitFlip: Simulates Single Event Upset (SEU) by flipping one bit
- StuckAt: Simulates permanent stuck-at-0 or stuck-at-1 faults

All fault models use a seeded PRNG for reproducibility.
"""

from abc import ABC, abstractmethod
from enum import Enum
from typing import Iterable, List, Optional, Tuple

from fim.utils.prng import SeededPRNG


class StuckAtType(Enum):
    """Stuck-at fault types."""
    STUCK_AT_0 = 0
    STUCK_AT_1 = 1


class FaultModel(ABC):
    """
    Abstract base class for fault injection models.

    All fault models must implement the inject() method which takes
    an original value and returns a tuple of (faulty_value, bit_position).
    """

    def __init__(self, prng: Optional[SeededPRNG] = None, seed: Optional[int] = None):
        """
        Initialize the fault model with a PRNG for randomization.

        Args:
            prng: Optional SeededPRNG instance for random bit selection.
                  If provided, 'seed' parameter is ignored.
            seed: Optional seed for creating a new SeededPRNG.
                  Only used if prng is None.

        Raises:
            ValueError: If both prng and seed are None.
        """
        if prng is not None:
            if not isinstance(prng, SeededPRNG):
                raise TypeError(f"prng must be a SeededPRNG instance, got {type(prng).__name__}")
            self._prng = prng
        elif seed is not None:
            self._prng = SeededPRNG(seed=seed)
        else:
            raise ValueError("Either prng or seed must be provided")

    @abstractmethod
    def inject(self, original_value: int, bit_width: int = 64,
               bit_position: Optional[int] = None) -> Tuple[int, int]:
        """
        Inject a fault into the original value.

        Args:
            original_value: The original value to inject a fault into.
            bit_width: The width of the value in bits (8, 16, 32, 64).
                      Default is 64 bits (RISC-V register width).
            bit_position: Optional specific bit position to target.
                         If None, a random bit is selected.

        Returns:
            A tuple of (faulty_value, bit_position) where:
                - faulty_value is the value after fault injection
                - bit_position is the bit index that was affected (0-indexed, LSB = 0)

        Raises:
            ValueError: If bit_width is invalid or bit_position is out of range.
            TypeError: If original_value is not an integer.
        """
        pass

    def _validate_inputs(self, original_value: int, bit_width: int,
                        bit_position: Optional[int]) -> None:
        """
        Validate common input parameters for fault injection.

        Args:
            original_value: Value to validate.
            bit_width: Bit width to validate.
            bit_position: Bit position to validate (if specified).

        Raises:
            TypeError: If original_value is not an integer.
            ValueError: If bit_width is invalid or bit_position is out of range.
        """
        if not isinstance(original_value, int):
            raise TypeError(f"original_value must be an integer, got {type(original_value).__name__}")

        if bit_width not in (8, 16, 32, 64):
            raise ValueError(f"bit_width must be 8, 16, 32, or 64, got {bit_width}")

        if bit_position is not None:
            if not isinstance(bit_position, int):
                raise TypeError(f"bit_position must be an integer or None, got {type(bit_position).__name__}")
            if bit_position < 0 or bit_position >= bit_width:
                raise ValueError(f"bit_position must be in range [0, {bit_width}), got {bit_position}")


class SingleBitFlip(FaultModel):
    """
    Single bit-flip fault model simulating Single Event Upset (SEU).

    This model flips exactly one bit in the target value, simulating
    a transient fault caused by radiation (alpha particles, neutrons, etc.).

    Example:
        >>> prng = SeededPRNG(seed=42)
        >>> model = SingleBitFlip(prng=prng)
        >>> faulty, bit_pos = model.inject(0xFF, bit_width=8)
        >>> bin(faulty)  # One bit flipped from 0xFF
        '0b11111011'
        >>> bit_pos
        2
    """

    def inject(self, original_value: int, bit_width: int = 64,
               bit_position: Optional[int] = None) -> Tuple[int, int]:
        """
        Inject a single bit-flip fault into the original value.

        Args:
            original_value: The original value to inject a fault into.
            bit_width: The width of the value in bits (8, 16, 32, 64).
            bit_position: Optional specific bit position to flip.
                         If None, a random bit is selected.

        Returns:
            A tuple of (faulty_value, bit_position) where faulty_value
            has exactly one bit flipped compared to original_value.

        Raises:
            ValueError: If bit_width is invalid or bit_position is out of range.
            TypeError: If original_value is not an integer.
        """
        self._validate_inputs(original_value, bit_width, bit_position)

        # Select bit position to flip
        if bit_position is None:
            bit_position = self._prng.randint(0, bit_width - 1)

        # Flip the bit using XOR. bit_width bounds which bit may be drawn;
        # it is not the width of the storage. Bits above it belong to the
        # target and are left exactly as they were: truncating here turned
        # a sign-extended RV64 value like 0xFFFFFFFF80000000 into a
        # 33-bit-changed 0x80000001 whenever bit_width was 32.
        mask = 1 << bit_position
        faulty_value = original_value ^ mask

        return (faulty_value, bit_position)


class StuckAt(FaultModel):
    """
    Stuck-at fault model simulating permanent bit faults.

    This model forces a bit to be stuck at either 0 or 1, simulating
    a permanent hardware fault. Common in manufacturing defects or
    severe radiation damage.

    Example:
        >>> prng = SeededPRNG(seed=42)
        >>> model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)
        >>> faulty, bit_pos = model.inject(0xFF, bit_width=8)
        >>> bin(faulty)  # One bit stuck at 0
        '0b11111011'
    """

    def __init__(self, stuck_at_type: StuckAtType,
                 prng: Optional[SeededPRNG] = None,
                 seed: Optional[int] = None):
        """
        Initialize the stuck-at fault model.

        Args:
            stuck_at_type: Either StuckAtType.STUCK_AT_0 or StuckAtType.STUCK_AT_1.
            prng: Optional SeededPRNG instance for random bit selection.
            seed: Optional seed for creating a new SeededPRNG.

        Raises:
            TypeError: If stuck_at_type is not a StuckAtType enum.
            ValueError: If both prng and seed are None.
        """
        if not isinstance(stuck_at_type, StuckAtType):
            raise TypeError(f"stuck_at_type must be a StuckAtType enum, got {type(stuck_at_type).__name__}")

        super().__init__(prng=prng, seed=seed)
        self._stuck_at_type = stuck_at_type

    @property
    def stuck_at_type(self) -> StuckAtType:
        """Return the stuck-at type for this fault model."""
        return self._stuck_at_type

    def inject(self, original_value: int, bit_width: int = 64,
               bit_position: Optional[int] = None) -> Tuple[int, int]:
        """
        Inject a stuck-at fault into the original value.

        Args:
            original_value: The original value to inject a fault into.
            bit_width: The width of the value in bits (8, 16, 32, 64).
            bit_position: Optional specific bit position to stick.
                         If None, a random bit is selected.

        Returns:
            A tuple of (faulty_value, bit_position) where the bit at
            bit_position is forced to the stuck value (0 or 1).

        Raises:
            ValueError: If bit_width is invalid or bit_position is out of range.
            TypeError: If original_value is not an integer.
        """
        self._validate_inputs(original_value, bit_width, bit_position)

        # Select bit position to stick
        if bit_position is None:
            bit_position = self._prng.randint(0, bit_width - 1)

        # Apply stuck-at fault
        mask = 1 << bit_position
        if self._stuck_at_type == StuckAtType.STUCK_AT_0:
            # Force bit to 0 using AND with inverted mask
            faulty_value = original_value & ~mask
        else:  # STUCK_AT_1
            # Force bit to 1 using OR with mask
            faulty_value = original_value | mask

        # As in SingleBitFlip: only the chosen bit changes.
        return (faulty_value, bit_position)

    def __repr__(self) -> str:
        """Return a string representation of this fault model."""
        return f"StuckAt(type={self._stuck_at_type.name})"


def apply_fault_mask(fault_model: str, original_value: int, mask: int) -> int:
    """The faulty value for a mask the faultlist already drew.

    For backends that write the fault themselves at run time from a
    faultlist mask (the hardware backend), with the same bit
    semantics as SingleBitFlip and StuckAt: a flip XORs the mask, stuck-at-0
    clears it, stuck-at-1 sets it. Bits outside the mask are left as they
    were.
    """
    name = str(fault_model or "single_bit_flip").lower()
    if name in ("single_bit_flip", "bit_flip", "multi_bit_flip", "bitflip"):
        return original_value ^ mask
    if name in ("stuck_at_0", "stuck_at0", "stuckat0"):
        return original_value & ~mask
    if name in ("stuck_at_1", "stuck_at1", "stuckat1"):
        return original_value | mask
    raise ValueError(f"unknown fault_model {fault_model!r}")


# ----------------------------------------------------------------------
# The width of a fault. A fault is a target, a width and the bits it
# touches inside that width: for memory, an address and the
# memory_access_size bytes from it; for a register, the register. Every
# backend writes exactly that width, and every fault is checked against it
# once, when the fault list is drawn or loaded, and again against what the
# backend says it wrote.
# ----------------------------------------------------------------------

class FaultWidthError(ValueError):
    """Bits that do not describe one fault of the given width."""


def check_fault_bits(bits: Iterable[int], width_bits: Optional[int],
                     what: str = "the target") -> List[int]:
    """The bits of one fault, checked: each in [0, width_bits), none twice.
    width_bits None checks only that the bits are distinct and not negative
    (a register row, whose width the backend answers for).

    A bit named twice is refused rather than merged: a flip applied twice
    cancels, so the same row would mean two different faults depending on
    whether a backend applies bits one by one or as one mask."""
    bits = [int(b) for b in bits]
    if not bits:
        raise FaultWidthError("a fault names no bit")
    repeated = sorted({b for b in bits if bits.count(b) > 1})
    if repeated:
        raise FaultWidthError(f"bit position(s) {repeated} named more than once")
    outside = [b for b in bits if b < 0 or (width_bits is not None and b >= width_bits)]
    if outside:
        span = f" (bits 0-{width_bits - 1})" if width_bits is not None else ""
        raise FaultWidthError(f"bit position(s) {outside} outside {what}{span}")
    return bits


def memory_fault_width(size_bytes: int) -> str:
    """How errors name the bytes a memory fault writes."""
    return f"the {int(size_bytes)}-byte access"


def check_fault_mask(mask: int, width_bits: int, what: str = "the target") -> int:
    """A backend's mask, checked: nonzero and inside [0, width_bits)."""
    mask = int(mask)
    if mask <= 0:
        raise FaultWidthError(f"fault mask {mask:#x} names no bit")
    if mask >> width_bits:
        outside = [b for b in range(width_bits, mask.bit_length()) if mask >> b & 1]
        raise FaultWidthError(
            f"bit position(s) {outside} outside {what} (bits 0-{width_bits - 1})")
    return mask


def written_fault_error(fault_model: str, original: int, written: int, mask: int,
                        width_bits: Optional[int] = None) -> Optional[str]:
    """Why `written` is not the fault `mask` declares on `original`, or None.

    A backend that writes the fault itself (gem5) reports the value before
    and after. That pair must be exactly the fault: every bit of the mask
    has the model's value, and no other bit, inside or outside the width,
    changed. A flip that changed nothing fails here. A stuck-at whose bits
    already held the stuck value legitimately changes nothing."""
    if width_bits is not None:
        try:
            check_fault_mask(mask, width_bits)
        except FaultWidthError as e:
            return str(e)
        for name, value in (("value before", original), ("value written", written)):
            if value < 0 or value >> width_bits:
                return (f"the {name} {value:#x} has bits beyond the {width_bits}-bit "
                        "width: more bytes were read or written than the fault's")
    changed = original ^ written
    if changed & ~mask:
        stray = [b for b in range(changed.bit_length()) if (changed & ~mask) >> b & 1]
        return f"bit(s) {stray} outside the fault mask {mask:#x} changed"
    try:
        expected = apply_fault_mask(fault_model, original, mask)
    except ValueError as e:
        return str(e)
    if written != expected:
        missing = [b for b in range(mask.bit_length()) if (written ^ expected) >> b & 1]
        return (f"bit(s) {missing} of the fault mask {mask:#x} do not hold the "
                f"{fault_model} value (wrote {written:#x} over {original:#x})")
    return None

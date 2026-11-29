# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for fault injection models.

Tests verify:
- SingleBitFlip flips exactly one bit
- StuckAt produces correct stuck-at-0 and stuck-at-1 values
- Reproducibility with same seed
- Bit position parameter works correctly
- Input validation and error handling
"""

import pytest
from fim.core.fault_models import FaultModel, SingleBitFlip, StuckAt, StuckAtType
from fim.utils.prng import SeededPRNG


class TestSingleBitFlip:
    """Tests for SingleBitFlip fault model."""

    def test_flip_exactly_one_bit(self):
        """Verify that SingleBitFlip changes exactly one bit."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        original = 0b11111111
        faulty, bit_pos = model.inject(original, bit_width=8)

        # Count number of bit differences using XOR
        diff = original ^ faulty
        bit_count = bin(diff).count('1')

        assert bit_count == 1, f"Expected 1 bit flip, got {bit_count}"
        assert 0 <= bit_pos < 8, f"bit_position {bit_pos} out of range [0, 8)"

        # Verify the reported bit position matches actual difference
        expected_faulty = original ^ (1 << bit_pos)
        assert faulty == expected_faulty, f"Bit position {bit_pos} doesn't match actual flip"

    def test_specified_bit_position(self):
        """Verify bit_position parameter works correctly."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        original = 0xFF
        bit_pos_to_flip = 3

        faulty, returned_pos = model.inject(original, bit_width=8, bit_position=bit_pos_to_flip)

        assert returned_pos == bit_pos_to_flip
        expected = 0xFF ^ (1 << bit_pos_to_flip)
        assert faulty == expected, f"Expected {bin(expected)}, got {bin(faulty)}"

    def test_reproducibility_with_same_seed(self):
        """Verify same seed produces same results."""
        seed = 123

        model1 = SingleBitFlip(seed=seed)
        model2 = SingleBitFlip(seed=seed)

        results1 = [model1.inject(0xFFFFFFFF, bit_width=32) for _ in range(10)]
        results2 = [model2.inject(0xFFFFFFFF, bit_width=32) for _ in range(10)]

        assert results1 == results2, "Same seed should produce identical results"

    def test_different_seeds_produce_different_results(self):
        """Verify different seeds produce different results."""
        model1 = SingleBitFlip(seed=42)
        model2 = SingleBitFlip(seed=123)

        results1 = [model1.inject(0xFFFFFFFF, bit_width=32) for _ in range(20)]
        results2 = [model2.inject(0xFFFFFFFF, bit_width=32) for _ in range(20)]

        # With 32 bits, very unlikely to have identical sequences with different seeds
        assert results1 != results2, "Different seeds should produce different results"

    def test_flip_all_zeros(self):
        """Test flipping bits in an all-zeros value."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        original = 0x00
        faulty, bit_pos = model.inject(original, bit_width=8)

        # Should set exactly one bit to 1
        assert faulty == (1 << bit_pos)
        assert bin(faulty).count('1') == 1

    def test_flip_alternating_pattern(self):
        """Test flipping bits in alternating bit pattern."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        original = 0b10101010
        faulty, bit_pos = model.inject(original, bit_width=8)

        # Verify exactly one bit changed
        diff = original ^ faulty
        assert bin(diff).count('1') == 1

    def test_various_bit_widths(self):
        """Test fault injection with different bit widths."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        for bit_width in [8, 16, 32, 64]:
            max_value = (1 << bit_width) - 1
            faulty, bit_pos = model.inject(max_value, bit_width=bit_width)

            assert 0 <= bit_pos < bit_width
            assert faulty != max_value  # At least one bit must be different
            assert faulty < (1 << bit_width)  # Must not exceed bit width

    def test_64_bit_register_width(self):
        """Test with default 64-bit width (RISC-V register size)."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        original = 0xFFFFFFFFFFFFFFFF
        faulty, bit_pos = model.inject(original)  # default bit_width=64

        assert 0 <= bit_pos < 64
        diff = original ^ faulty
        assert bin(diff).count('1') == 1

    def test_invalid_bit_width(self):
        """Test that invalid bit widths raise ValueError."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        with pytest.raises(ValueError, match="bit_width must be"):
            model.inject(0xFF, bit_width=7)

        with pytest.raises(ValueError, match="bit_width must be"):
            model.inject(0xFF, bit_width=128)

    def test_invalid_bit_position(self):
        """Test that out-of-range bit positions raise ValueError."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        with pytest.raises(ValueError, match="bit_position must be in range"):
            model.inject(0xFF, bit_width=8, bit_position=8)

        with pytest.raises(ValueError, match="bit_position must be in range"):
            model.inject(0xFF, bit_width=8, bit_position=-1)

    def test_invalid_original_value_type(self):
        """Test that non-integer original values raise TypeError."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        with pytest.raises(TypeError, match="original_value must be an integer"):
            model.inject(3.14, bit_width=8)

        with pytest.raises(TypeError, match="original_value must be an integer"):
            model.inject("0xFF", bit_width=8)

    def test_no_prng_or_seed_raises_error(self):
        """Test that initializing without prng or seed raises ValueError."""
        with pytest.raises(ValueError, match="Either prng or seed must be provided"):
            SingleBitFlip()

    def test_invalid_prng_type(self):
        """Test that invalid prng type raises TypeError."""
        with pytest.raises(TypeError, match="prng must be a SeededPRNG"):
            SingleBitFlip(prng="not a prng")


class TestStuckAt:
    """Tests for StuckAt fault model."""

    def test_stuck_at_0_forces_bit_to_zero(self):
        """Verify StuckAt(0) forces a bit to 0."""
        prng = SeededPRNG(seed=42)
        model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)

        original = 0xFF  # All bits set to 1
        faulty, bit_pos = model.inject(original, bit_width=8)

        # Verify the bit at bit_pos is now 0
        bit_value = (faulty >> bit_pos) & 1
        assert bit_value == 0, f"Bit {bit_pos} should be 0, but is {bit_value}"

        # Verify it's the expected value
        expected = 0xFF & ~(1 << bit_pos)
        assert faulty == expected

    def test_stuck_at_1_forces_bit_to_one(self):
        """Verify StuckAt(1) forces a bit to 1."""
        prng = SeededPRNG(seed=42)
        model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_1, prng=prng)

        original = 0x00  # All bits set to 0
        faulty, bit_pos = model.inject(original, bit_width=8)

        # Verify the bit at bit_pos is now 1
        bit_value = (faulty >> bit_pos) & 1
        assert bit_value == 1, f"Bit {bit_pos} should be 1, but is {bit_value}"

        # Verify it's the expected value
        expected = 1 << bit_pos
        assert faulty == expected

    def test_stuck_at_0_no_change_if_already_zero(self):
        """Test StuckAt(0) when bit is already 0 - should be idempotent."""
        prng = SeededPRNG(seed=42)
        model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)

        original = 0b11111011  # Bit 2 is already 0
        faulty, bit_pos = model.inject(original, bit_width=8, bit_position=2)

        # Should remain unchanged since bit 2 is already 0
        assert faulty == original
        assert bit_pos == 2

    def test_stuck_at_1_no_change_if_already_one(self):
        """Test StuckAt(1) when bit is already 1 - should be idempotent."""
        prng = SeededPRNG(seed=42)
        model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_1, prng=prng)

        original = 0b00000100  # Bit 2 is already 1
        faulty, bit_pos = model.inject(original, bit_width=8, bit_position=2)

        # Should remain unchanged since bit 2 is already 1
        assert faulty == original
        assert bit_pos == 2

    def test_specified_bit_position(self):
        """Verify bit_position parameter works correctly."""
        prng = SeededPRNG(seed=42)
        model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)

        original = 0xFF
        bit_pos_to_stick = 5

        faulty, returned_pos = model.inject(original, bit_width=8, bit_position=bit_pos_to_stick)

        assert returned_pos == bit_pos_to_stick
        expected = 0xFF & ~(1 << bit_pos_to_stick)
        assert faulty == expected

    def test_reproducibility_with_same_seed(self):
        """Verify same seed produces same results."""
        seed = 456

        model1 = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, seed=seed)
        model2 = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, seed=seed)

        results1 = [model1.inject(0xFFFFFFFF, bit_width=32) for _ in range(10)]
        results2 = [model2.inject(0xFFFFFFFF, bit_width=32) for _ in range(10)]

        assert results1 == results2, "Same seed should produce identical results"

    def test_stuck_at_type_property(self):
        """Test that stuck_at_type property returns correct value."""
        prng = SeededPRNG(seed=42)

        model0 = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)
        assert model0.stuck_at_type == StuckAtType.STUCK_AT_0

        model1 = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_1, prng=prng)
        assert model1.stuck_at_type == StuckAtType.STUCK_AT_1

    def test_stuck_at_repr(self):
        """Test string representation of StuckAt model."""
        prng = SeededPRNG(seed=42)
        model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)

        repr_str = repr(model)
        assert "StuckAt" in repr_str
        assert "STUCK_AT_0" in repr_str

    def test_various_bit_widths(self):
        """Test fault injection with different bit widths."""
        prng = SeededPRNG(seed=42)
        model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)

        for bit_width in [8, 16, 32, 64]:
            max_value = (1 << bit_width) - 1
            faulty, bit_pos = model.inject(max_value, bit_width=bit_width)

            assert 0 <= bit_pos < bit_width
            # With STUCK_AT_0 on all 1s, result should have one bit cleared
            expected = max_value & ~(1 << bit_pos)
            assert faulty == expected

    def test_invalid_stuck_at_type(self):
        """Test that invalid stuck_at_type raises TypeError."""
        prng = SeededPRNG(seed=42)

        with pytest.raises(TypeError, match="stuck_at_type must be a StuckAtType"):
            StuckAt(stuck_at_type=0, prng=prng)

        with pytest.raises(TypeError, match="stuck_at_type must be a StuckAtType"):
            StuckAt(stuck_at_type="STUCK_AT_0", prng=prng)

    def test_no_prng_or_seed_raises_error(self):
        """Test that initializing without prng or seed raises ValueError."""
        with pytest.raises(ValueError, match="Either prng or seed must be provided"):
            StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0)

    def test_invalid_bit_width(self):
        """Test that invalid bit widths raise ValueError."""
        prng = SeededPRNG(seed=42)
        model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)

        with pytest.raises(ValueError, match="bit_width must be"):
            model.inject(0xFF, bit_width=7)

    def test_invalid_bit_position(self):
        """Test that out-of-range bit positions raise ValueError."""
        prng = SeededPRNG(seed=42)
        model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)

        with pytest.raises(ValueError, match="bit_position must be in range"):
            model.inject(0xFF, bit_width=8, bit_position=8)


class TestFaultModelIntegration:
    """Integration tests for fault models."""

    def test_both_models_with_shared_prng(self):
        """Test that multiple models can share a PRNG instance."""
        prng = SeededPRNG(seed=42)

        flip_model = SingleBitFlip(prng=prng)
        stuck_model = StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=prng)

        # Both should use the same PRNG sequence
        flip_result = flip_model.inject(0xFF, bit_width=8)
        stuck_result = stuck_model.inject(0xFF, bit_width=8)

        # Results should be different because PRNG state advanced
        assert flip_result != stuck_result

    def test_fault_injection_on_register_values(self):
        """Test fault injection on typical RISC-V register values."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        # Test on various typical register values
        test_values = [
            0x0,                    # Zero register (x0) - though read-only in RISC-V
            0x80000000,             # Stack pointer example
            0x10000,                # Instruction address
            0xFFFFFFFFFFFFFFFF,     # All bits set
            0x1234567890ABCDEF,     # Arbitrary data
        ]

        for original in test_values:
            faulty, bit_pos = model.inject(original, bit_width=64)
            diff = original ^ faulty
            assert bin(diff).count('1') == 1, f"Failed for value {hex(original)}"

    def test_fault_injection_on_memory_values(self):
        """Test fault injection on typical memory values with different widths."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        # Test different memory access sizes
        test_cases = [
            (0x42, 8),           # Byte access
            (0x1234, 16),        # Half-word access
            (0x12345678, 32),    # Word access
            (0x123456789ABCDEF0, 64),  # Double-word access
        ]

        for original, bit_width in test_cases:
            faulty, bit_pos = model.inject(original, bit_width=bit_width)
            assert 0 <= bit_pos < bit_width
            diff = original ^ faulty
            assert bin(diff).count('1') == 1

    def test_edge_case_single_bit_value(self):
        """Test fault injection on values with only one bit set."""
        prng = SeededPRNG(seed=42)
        flip_model = SingleBitFlip(prng=prng)

        # Test flipping each individual bit position
        for bit_pos in range(8):
            original = 1 << bit_pos
            faulty, flipped_pos = flip_model.inject(original, bit_width=8)

            if flipped_pos == bit_pos:
                # Flipped the only set bit - result should be 0
                assert faulty == 0
            else:
                # Flipped a different bit - should have 2 bits set
                assert bin(faulty).count('1') == 2

    def test_coverage_all_bits_eventually_targeted(self):
        """Test that over many injections, all bits get targeted."""
        prng = SeededPRNG(seed=42)
        model = SingleBitFlip(prng=prng)

        bit_width = 8
        targeted_bits = set()

        # Run enough injections to likely hit all bits
        for _ in range(100):
            _, bit_pos = model.inject(0xFF, bit_width=bit_width)
            targeted_bits.add(bit_pos)

        # Should have targeted all 8 bits with high probability
        assert len(targeted_bits) == 8, f"Only targeted {len(targeted_bits)} out of 8 bits"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

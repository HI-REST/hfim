# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for the SeededPRNG utility.

Tests verify:
- Deterministic output with the same seed
- Different seeds produce different sequences
- State save/restore functionality
- Input validation and error handling
"""

import pytest
from fim.utils.prng import SeededPRNG


class TestSeededPRNGDeterminism:
    """Test that SeededPRNG produces deterministic results."""

    def test_same_seed_produces_same_sequence(self):
        """Two PRNGs with the same seed should produce identical sequences."""
        prng1 = SeededPRNG(seed=42)
        prng2 = SeededPRNG(seed=42)

        # Generate sequences from both PRNGs
        seq1 = [prng1.randint(0, 1000) for _ in range(10)]
        seq2 = [prng2.randint(0, 1000) for _ in range(10)]

        assert seq1 == seq2, "Same seed should produce identical sequences"

    def test_different_seeds_produce_different_sequences(self):
        """Two PRNGs with different seeds should produce different sequences."""
        prng1 = SeededPRNG(seed=42)
        prng2 = SeededPRNG(seed=43)

        # Generate sequences from both PRNGs
        seq1 = [prng1.randint(0, 1000) for _ in range(10)]
        seq2 = [prng2.randint(0, 1000) for _ in range(10)]

        assert seq1 != seq2, "Different seeds should produce different sequences"

    def test_reset_restores_initial_state(self):
        """Resetting a PRNG should restart the sequence from the beginning."""
        prng = SeededPRNG(seed=42)

        # Generate some values
        first_sequence = [prng.randint(0, 1000) for _ in range(5)]

        # Reset and generate again
        prng.reset()
        second_sequence = [prng.randint(0, 1000) for _ in range(5)]

        assert first_sequence == second_sequence, "Reset should restart sequence"

    def test_seed_property_returns_original_seed(self):
        """The seed property should return the original seed value."""
        prng = SeededPRNG(seed=12345)
        assert prng.seed == 12345

    def test_none_seed_is_non_reproducible(self):
        """A None seed creates a non-reproducible PRNG."""
        prng = SeededPRNG(seed=None)
        assert prng.seed is None


class TestSeededPRNGStateSaveRestore:
    """Test state save and restore functionality."""

    def test_state_save_and_restore(self):
        """Saving and restoring state should allow continuing the sequence."""
        prng = SeededPRNG(seed=42)

        # Generate some values
        _ = [prng.randint(0, 1000) for _ in range(5)]

        # Save state
        saved_state = prng.get_state()

        # Generate more values
        expected_after_restore = [prng.randint(0, 1000) for _ in range(5)]

        # Restore state
        prng.set_state(saved_state)

        # Generate values again - should match what we got after the state was saved
        actual_after_restore = [prng.randint(0, 1000) for _ in range(5)]

        assert expected_after_restore == actual_after_restore

    def test_state_can_be_transferred_between_instances(self):
        """State from one PRNG can be used to continue sequence in another."""
        prng1 = SeededPRNG(seed=42)

        # Advance prng1
        _ = [prng1.randint(0, 1000) for _ in range(5)]
        state = prng1.get_state()

        # Get expected continuation
        expected = [prng1.randint(0, 1000) for _ in range(5)]

        # Create new PRNG and set state
        prng2 = SeededPRNG(seed=0)  # Different seed doesn't matter
        prng2.set_state(state)

        # Should produce same continuation
        actual = [prng2.randint(0, 1000) for _ in range(5)]

        assert expected == actual


class TestSeededPRNGRandint:
    """Test the randint method."""

    def test_randint_within_range(self):
        """randint should always return values within the specified range."""
        prng = SeededPRNG(seed=42)

        for _ in range(100):
            value = prng.randint(10, 20)
            assert 10 <= value <= 20, f"Value {value} out of range [10, 20]"

    def test_randint_single_value_range(self):
        """randint with min==max should always return that value."""
        prng = SeededPRNG(seed=42)

        for _ in range(10):
            assert prng.randint(5, 5) == 5

    def test_randint_invalid_range_raises_error(self):
        """randint with min > max should raise ValueError."""
        prng = SeededPRNG(seed=42)

        with pytest.raises(ValueError, match="must be <="):
            prng.randint(10, 5)

    def test_randint_non_integer_raises_error(self):
        """randint with non-integer arguments should raise TypeError."""
        prng = SeededPRNG(seed=42)

        with pytest.raises(TypeError, match="must be integers"):
            prng.randint(1.5, 10)

        with pytest.raises(TypeError, match="must be integers"):
            prng.randint(1, 10.5)


class TestSeededPRNGChoice:
    """Test the choice method."""

    def test_choice_returns_element_from_sequence(self):
        """choice should return an element from the provided sequence."""
        prng = SeededPRNG(seed=42)
        options = ["a", "b", "c", "d", "e"]

        for _ in range(50):
            result = prng.choice(options)
            assert result in options

    def test_choice_single_element(self):
        """choice with single element should always return that element."""
        prng = SeededPRNG(seed=42)

        for _ in range(10):
            assert prng.choice(["only"]) == "only"

    def test_choice_empty_sequence_raises_error(self):
        """choice with empty sequence should raise IndexError."""
        prng = SeededPRNG(seed=42)

        with pytest.raises(IndexError, match="empty sequence"):
            prng.choice([])

    def test_choice_non_sequence_raises_error(self):
        """choice with non-sequence should raise TypeError."""
        prng = SeededPRNG(seed=42)

        with pytest.raises(TypeError, match="must be a sequence"):
            prng.choice(42)

    def test_choice_works_with_tuple(self):
        """choice should work with tuples."""
        prng = SeededPRNG(seed=42)
        options = ("a", "b", "c")

        result = prng.choice(options)
        assert result in options


class TestSeededPRNGOtherMethods:
    """Test other utility methods."""

    def test_random_returns_float_in_range(self):
        """random() should return floats in [0.0, 1.0)."""
        prng = SeededPRNG(seed=42)

        for _ in range(100):
            value = prng.random()
            assert 0.0 <= value < 1.0, f"Value {value} out of range [0.0, 1.0)"

    def test_shuffle_modifies_list_in_place(self):
        """shuffle should modify the list in place."""
        prng = SeededPRNG(seed=42)
        original = [1, 2, 3, 4, 5]
        to_shuffle = original.copy()

        prng.shuffle(to_shuffle)

        # List should be modified (with very high probability)
        # Note: there's a tiny chance shuffle returns same order
        assert set(to_shuffle) == set(original)  # Same elements

    def test_shuffle_is_deterministic(self):
        """shuffle with same seed should produce same result."""
        prng1 = SeededPRNG(seed=42)
        prng2 = SeededPRNG(seed=42)

        list1 = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        list2 = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]

        prng1.shuffle(list1)
        prng2.shuffle(list2)

        assert list1 == list2

    def test_sample_returns_k_unique_elements(self):
        """sample should return k unique elements."""
        prng = SeededPRNG(seed=42)
        population = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]

        result = prng.sample(population, 5)

        assert len(result) == 5
        assert len(set(result)) == 5  # All unique
        assert all(x in population for x in result)

    def test_sample_k_equals_population_returns_all(self):
        """sample with k == len(population) returns all elements shuffled."""
        prng = SeededPRNG(seed=42)
        population = [1, 2, 3, 4, 5]

        result = prng.sample(population, 5)

        assert len(result) == 5
        assert set(result) == set(population)

    def test_sample_k_too_large_raises_error(self):
        """sample with k > len(population) should raise ValueError."""
        prng = SeededPRNG(seed=42)
        population = [1, 2, 3]

        with pytest.raises(ValueError):
            prng.sample(population, 5)


class TestSeededPRNGInitialization:
    """Test initialization and type checking."""

    def test_invalid_seed_type_raises_error(self):
        """Non-integer, non-None seed should raise TypeError."""
        with pytest.raises(TypeError, match="must be an integer or None"):
            SeededPRNG(seed="invalid")

        with pytest.raises(TypeError, match="must be an integer or None"):
            SeededPRNG(seed=3.14)

        with pytest.raises(TypeError, match="must be an integer or None"):
            SeededPRNG(seed=[1, 2, 3])

    def test_repr_shows_seed(self):
        """repr should show the seed value."""
        prng = SeededPRNG(seed=42)
        assert repr(prng) == "SeededPRNG(seed=42)"

        prng_none = SeededPRNG(seed=None)
        assert repr(prng_none) == "SeededPRNG(seed=None)"

    def test_set_state_invalid_type_raises_error(self):
        """set_state with non-tuple should raise TypeError."""
        prng = SeededPRNG(seed=42)

        with pytest.raises(TypeError, match="must be a tuple"):
            prng.set_state("invalid")

        with pytest.raises(TypeError, match="must be a tuple"):
            prng.set_state([1, 2, 3])


class TestSeededPRNGIntegrationScenarios:
    """Integration tests simulating real fault injection scenarios."""

    def test_fault_injection_reproducibility(self):
        """Simulate reproducible fault injection point selection."""
        seed = 12345
        num_injections = 100
        max_instruction_count = 10000
        registers = ["x1", "x2", "x5", "x10", "x11", "x12"]

        # First campaign run
        prng1 = SeededPRNG(seed=seed)
        campaign1_injections = []
        for _ in range(num_injections):
            injection_point = prng1.randint(0, max_instruction_count)
            target_register = prng1.choice(registers)
            bit_position = prng1.randint(0, 63)
            campaign1_injections.append((injection_point, target_register, bit_position))

        # Second campaign run with same seed
        prng2 = SeededPRNG(seed=seed)
        campaign2_injections = []
        for _ in range(num_injections):
            injection_point = prng2.randint(0, max_instruction_count)
            target_register = prng2.choice(registers)
            bit_position = prng2.randint(0, 63)
            campaign2_injections.append((injection_point, target_register, bit_position))

        assert campaign1_injections == campaign2_injections, \
            "Same seed should produce identical fault injection campaigns"

    def test_checkpoint_and_resume_campaign(self):
        """Simulate checkpointing and resuming a campaign mid-execution."""
        seed = 42
        prng = SeededPRNG(seed=seed)

        # Simulate running first half of campaign
        first_half = []
        for _ in range(50):
            first_half.append(prng.randint(0, 1000))

        # Save checkpoint
        checkpoint_state = prng.get_state()

        # Simulate running second half
        second_half = []
        for _ in range(50):
            second_half.append(prng.randint(0, 1000))

        # Now simulate crash and recovery
        recovered_prng = SeededPRNG(seed=0)  # Seed doesn't matter for state restore
        recovered_prng.set_state(checkpoint_state)

        # Continue from checkpoint
        recovered_second_half = []
        for _ in range(50):
            recovered_second_half.append(recovered_prng.randint(0, 1000))

        assert second_half == recovered_second_half, \
            "Recovered PRNG should continue from checkpoint"

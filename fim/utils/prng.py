# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Seeded PRNG utility for reproducible fault injection campaigns.

This module provides a deterministic random number generator that ensures
reproducibility when using the same seed, enabling debugging and result
verification of fault injection campaigns.
"""

import random
from typing import Any, List, Optional, Tuple


class SeededPRNG:
    """
    A seeded pseudo-random number generator for reproducible randomization.

    Wraps Python's random.Random with explicit seed management and state
    save/restore capabilities for checkpointing during fault injection campaigns.

    Example:
        >>> prng = SeededPRNG(seed=42)
        >>> prng.randint(0, 100)
        81
        >>> prng.choice(['a', 'b', 'c'])
        'c'
    """

    def __init__(self, seed: Optional[int] = None):
        """
        Initialize the PRNG with an optional seed.

        Args:
            seed: Integer seed for deterministic random generation.
                  If None, the system's random source is used (non-reproducible).
        """
        if seed is not None and not isinstance(seed, int):
            raise TypeError(f"seed must be an integer or None, got {type(seed).__name__}")

        self._seed = seed
        self._rng = random.Random(seed)

    @property
    def seed(self) -> Optional[int]:
        """Return the seed used to initialize this PRNG."""
        return self._seed

    def randint(self, min_val: int, max_val: int) -> int:
        """
        Generate a random integer in the range [min_val, max_val] inclusive.

        Args:
            min_val: Minimum value (inclusive).
            max_val: Maximum value (inclusive).

        Returns:
            A random integer N such that min_val <= N <= max_val.

        Raises:
            ValueError: If min_val > max_val.
            TypeError: If arguments are not integers.
        """
        if not isinstance(min_val, int) or not isinstance(max_val, int):
            raise TypeError("min_val and max_val must be integers")
        if min_val > max_val:
            raise ValueError(f"min_val ({min_val}) must be <= max_val ({max_val})")

        return self._rng.randint(min_val, max_val)

    def choice(self, seq: List[Any]) -> Any:
        """
        Select a random element from a non-empty sequence.

        Args:
            seq: A non-empty list or sequence to choose from.

        Returns:
            A randomly selected element from the sequence.

        Raises:
            IndexError: If the sequence is empty.
            TypeError: If seq is not a sequence.
        """
        if not hasattr(seq, '__len__') or not hasattr(seq, '__getitem__'):
            raise TypeError("seq must be a sequence (list, tuple, etc.)")
        if len(seq) == 0:
            raise IndexError("cannot choose from an empty sequence")

        return self._rng.choice(seq)

    def weighted_choice(self, population: List[Any], weights: List[int]) -> Any:
        """
        Select one element from population with probability proportional to its
        weight. Deterministic for a given seed: the population is sorted before
        sampling so the result depends only on the (element, weight) multiset,
        not on the caller's iteration order (dict key order, etc.). This makes
        the histogram-driven injection-PC draw byte-identical across replays.

        Uses a single random() draw against the cumulative-weight CDF, so it
        consumes exactly one PRNG step regardless of population size.

        Args:
            population: Non-empty sequence of candidates.
            weights: Per-candidate positive integer weights (same length).

        Returns:
            One element of population.

        Raises:
            ValueError: empty population, length mismatch, or non-positive total.
        """
        if len(population) != len(weights):
            raise ValueError(
                f"population ({len(population)}) and weights ({len(weights)}) "
                "must be the same length"
            )
        if len(population) == 0:
            raise ValueError("cannot choose from an empty population")

        pairs = sorted(zip(population, weights), key=lambda p: p[0])
        total = sum(w for _, w in pairs)
        if total <= 0:
            raise ValueError(f"weights must sum to a positive value, got {total}")

        # Draw a target in [0, total) and walk the cumulative distribution.
        target = self._rng.random() * total
        cumulative = 0.0
        for element, weight in pairs:
            cumulative += weight
            if target < cumulative:
                return element
        # Floating-point edge: target == total. Return the last element.
        return pairs[-1][0]

    def random(self) -> float:
        """
        Generate a random float in the range [0.0, 1.0).

        Returns:
            A random float N such that 0.0 <= N < 1.0.
        """
        return self._rng.random()

    def shuffle(self, seq: List[Any]) -> None:
        """
        Shuffle the sequence in place.

        Args:
            seq: A mutable sequence to shuffle.
        """
        self._rng.shuffle(seq)

    def sample(self, population: List[Any], k: int) -> List[Any]:
        """
        Return k unique elements from the population sequence.

        Args:
            population: Sequence to sample from.
            k: Number of unique elements to select.

        Returns:
            A list of k unique elements chosen from the population.

        Raises:
            ValueError: If k > len(population).
        """
        return self._rng.sample(population, k)

    def get_state(self) -> Tuple[Any, ...]:
        """
        Get the current internal state of the PRNG.

        Use this to save the state for later restoration, enabling
        checkpointing during fault injection campaigns.

        Returns:
            A tuple representing the current state of the PRNG.
        """
        return self._rng.getstate()

    def set_state(self, state: Tuple[Any, ...]) -> None:
        """
        Restore the PRNG to a previously saved state.

        Args:
            state: A state tuple previously obtained from get_state().

        Raises:
            TypeError: If state is not a valid state tuple.
        """
        if not isinstance(state, tuple):
            raise TypeError("state must be a tuple obtained from get_state()")
        self._rng.setstate(state)

    def reset(self) -> None:
        """
        Reset the PRNG to its initial state using the original seed.

        This allows replaying the same random sequence from the beginning.
        """
        self._rng = random.Random(self._seed)

    def __repr__(self) -> str:
        """Return a string representation of this PRNG instance."""
        return f"SeededPRNG(seed={self._seed})"

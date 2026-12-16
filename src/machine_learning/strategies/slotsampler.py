"""Positional (slot-wise) empirical ticket generator.

Rationale
---------
Every other strategy in this package models *numbers* (frequency,
absence), *pairs* (co-occurrence, Steiner) or *structure* (Pattern).
None models the **sorted positions** of a draw.  When the ``k`` drawn
main numbers are sorted ascending, slot 1 is necessarily small and slot
``k`` large, and each slot has its own empirical marginal distribution.
This strategy estimates those ``k`` slot marginals from history and
samples each slot independently, producing tickets whose *shape* matches
the historical slot marginals.

Honesty note on expected value
------------------------------
Sampling the empirical slot marginals is exactly equivalent to drawing
the same uniform ticket by a different factorisation.  The expected
value is therefore **identical to uniform random** tickets — no ticket
is more likely than any other and the per-draw win probability is
unchanged.  The novelty is *distribution-matched ticket shapes* (which
slot each number tends to occupy), not any edge.

Determinism
-----------
The RNG is seeded from ``(date, call-order)`` so a replay of the same
date sequence reproduces the same tickets.

No look-ahead
-------------
The histograms are rebuilt per target date from draws **strictly before**
that date, so a backtest never sees its own outcome (or any later draw).
They are cached per ``(min_val, max_val, number_predict, pool, cutoff)``
so repeated tickets for one draw date reuse a single pass over history.
"""

from __future__ import annotations

import random
from collections import Counter

from machine_learning.strategies.base import PredictModel


class SlotSamplerStrategy(PredictModel):
    """Sample one number per sorted slot from the empirical slot marginals.

    Parameters
    ----------
    df:
        Historical lottery data; only the ``result`` column (main numbers)
        is read to build the per-slot histograms.
    time_predict:
        Number of tickets generated per draw during backtesting.
    min_val, max_val:
        Inclusive number range.
    lookback_days:
        Contract-only parameter, accepted for registry consistency and
        ignored (the histograms always use every draw strictly before the
        target date).
    """

    def __init__(
        self,
        df,
        time_predict: int = 1,
        min_val: int = PredictModel.POWER_655_MIN_VAL,
        max_val: int = PredictModel.POWER_655_MAX_VAL,
        lookback_days: int = 365,
    ):
        """Create the strategy; ``lookback_days`` is contract-only and unused."""
        super().__init__(df, time_predict=time_predict, min_val=min_val, max_val=max_val)
        self.lookback_days = int(lookback_days)
        self._hist_cache: dict[tuple, list[tuple[list[int], list[int]]]] = {}
        self._call_counter: dict[tuple, int] = {}
        self._draws_cache: dict[tuple, list[tuple[object, list[int]]]] = {}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _pool_tag(pool: tuple[int, ...]) -> str:
        """Stable, hash-seed-independent signature for a pool."""
        return ",".join(str(n) for n in pool)

    def _semantics_key(self) -> tuple:
        """Cache key for the flags that change what counts as a main number."""
        return (
            bool(getattr(self, "has_special", False)),
            int(getattr(self, "special_position", 0)),
            bool(getattr(self, "include_special_in_training", False)),
        )

    def _chronological_draws(self) -> list[tuple[object, list[int]]]:
        """Return ``(date, sorted main numbers)`` pairs oldest → newest.

        The ordering is explicit (stable sort on the ``date`` column) so
        the cutoff filter below never depends on the row order of ``df``.
        Cached because every target date reuses the same sequence.
        """
        key = self._semantics_key()
        cached = self._draws_cache.get(key)
        if cached is not None:
            return cached

        draws: list[tuple[object, list[int]]] = []
        df = self.df
        if df is not None and len(df):
            ordered = df.sort_values(self.col_date, kind="mergesort")
            for draw_date, result in zip(
                ordered[self.col_date].tolist(),
                ordered[self.col_result].tolist(),
            ):
                draws.append((draw_date, sorted(int(n) for n in self._main_numbers(result))))
        self._draws_cache[key] = draws
        return draws

    def _build_histograms(
        self,
        pool: tuple[int, ...],
        cutoff=None,
    ) -> list[tuple[list[int], list[int]]]:
        """Return per-slot ``(values, weights)`` histograms over ``pool``.

        Slot ``i`` tallies the ``i``-th smallest main number across the
        historical draws **strictly before** ``cutoff`` (all draws when
        ``cutoff`` is ``None``; only values inside ``pool``).  An empty
        slot falls back to a uniform distribution over the pool.
        """
        k = int(self.number_predict)
        counts: list[Counter] = [Counter() for _ in range(k)]
        pool_set = set(pool)
        for draw_date, mains in self._chronological_draws():
            if cutoff is not None and not draw_date < cutoff:
                continue
            for i in range(min(k, len(mains))):
                value = int(mains[i])
                if value in pool_set:
                    counts[i][value] += 1
        histograms: list[tuple[list[int], list[int]]] = []
        for counter in counts:
            if counter:
                values = sorted(counter)
                weights = [counter[v] for v in values]
            else:
                values = list(pool)
                weights = [1] * len(pool)
            histograms.append((values, weights))
        return histograms

    def _histograms(self, pool: tuple[int, ...], cutoff=None) -> list[tuple[list[int], list[int]]]:
        """Return the histograms for ``pool`` and ``cutoff``, building on first use.

        ``cutoff`` is part of the cache key, so a later backtest row never
        reuses histograms that included its own (or a future) draw.
        """
        key = (
            self.min_val,
            self.max_val,
            int(self.number_predict),
            self._pool_tag(pool),
            self._semantics_key(),
            str(cutoff),
        )
        histograms = self._hist_cache.get(key)
        if histograms is None:
            histograms = self._build_histograms(pool, cutoff=cutoff)
            self._hist_cache[key] = histograms
        return histograms

    @staticmethod
    def _repair(
        samples: list[int],
        histograms: list[tuple[list[int], list[int]]],
        pool: tuple[int, ...],
        rng: random.Random,
        k: int,
    ) -> list[int]:
        """Sort-repair ``samples`` into ``k`` distinct values.

        Duplicate slots are resampled from their own histogram (max 20
        rounds); if collisions stubbornly persist the remaining slots are
        filled deterministically with unused pool values so the contract
        (``k`` distinct numbers) always holds.
        """
        tries = 0
        while len(set(samples)) < k and tries < 20:
            for value, count in Counter(samples).items():
                if count > 1:
                    dup_indices = [i for i, x in enumerate(samples) if x == value]
                    for i in dup_indices[1:]:
                        values, weights = histograms[i]
                        samples[i] = rng.choices(values, weights=weights, k=1)[0]
            tries += 1
        if len(set(samples)) < k:
            used: set[int] = set()
            kept: list[int] = []
            for value in samples:
                if value not in used:
                    kept.append(value)
                    used.add(value)
            unused = [n for n in pool if n not in used]
            rng.shuffle(unused)
            for value in unused:
                if len(kept) >= k:
                    break
                kept.append(value)
                used.add(value)
            samples = kept
        return samples

    # ------------------------------------------------------------------
    # Prediction
    # ------------------------------------------------------------------

    def predict(self, date=None, candidate_pool=None):
        """Return the next slot-sampled ticket for ``date``.

        Each of the ``k`` slots is drawn independently from its empirical
        marginal, then the sample set is repaired to ``k`` distinct
        numbers and sorted.  Successive calls for the same date use an
        incrementing counter in the seed, so the tickets differ.

        The marginals are estimated from draws **strictly before** ``date``
        only, so a backtest never learns from the draw it is predicting.

        When ``candidate_pool`` is given the histograms are restricted to
        the pool and every output number stays inside it.  Raises
        ``ValueError`` when the pool is smaller than ``number_predict``.
        """
        if candidate_pool is not None:
            pool = tuple(sorted({int(n) for n in candidate_pool}))
            if len(pool) < self.number_predict:
                raise ValueError(f"candidate pool too small: {len(pool)} < {self.number_predict}")
        else:
            pool = tuple(range(self.min_val, self.max_val + 1))
            if len(pool) < self.number_predict:  # pragma: no cover - defensive
                raise ValueError(f"number range too small: {len(pool)} < {self.number_predict}")

        histograms = self._histograms(pool, cutoff=date)
        counter_key = (str(date), self._pool_tag(pool), int(self.number_predict))
        idx = self._call_counter.get(counter_key, 0)
        self._call_counter[counter_key] = idx + 1

        rng = random.Random(f"slotsample|{date}|{idx}")
        k = int(self.number_predict)
        samples = [rng.choices(values, weights=weights, k=1)[0] for values, weights in histograms]
        samples = self._repair(samples, histograms, pool, rng, k)
        return sorted(samples)

"""Hot-number strategy that ignores the most recent draws.

Ranks numbers by frequency inside a short window that ends ``skip_draws``
before the target date, then spreads tickets over the top of that ranking.
"""

import random
from collections import Counter
from datetime import date
from typing import Dict, List

import pandas as pd

from machine_learning.strategies.base import PredictModel


class SkipRecentHotStrategy(PredictModel):
    """Pick from the hottest numbers of a window that skips recent draws.

    Tickets are deterministic for a given date, call order and ``seed``, so
    backtest reports are reproducible.
    """

    SAMPLE_SIZE = 20

    def __init__(
        self,
        df: pd.DataFrame,
        time_predict: int = 1,
        min_val: int = PredictModel.POWER_655_MIN_VAL,
        max_val: int = PredictModel.POWER_655_MAX_VAL,
        skip_draws: int = 45,
        window_draws: int = 10,
        pool_size: int = 10,
        seed: int = 0,
    ):
        """
        Parameters
        ----------
        skip_draws:
            Number of most recent draws to ignore.
        window_draws:
            Number of draws before those used to count frequencies.
        pool_size:
            How many of the hottest numbers tickets are drawn from.
        seed:
            Varies the tickets drawn from the same pool.
        """
        super().__init__(df, time_predict, min_val, max_val)
        self.skip_draws = skip_draws
        self.window_draws = window_draws
        self.pool_size = pool_size
        self.seed = seed
        self._history = df.sort_values([c for c in ("date", "id") if c in df.columns], kind="mergesort")
        self._rank_cache: Dict[date, List[int]] = {}
        self._issued: Dict[tuple, List[List[int]]] = {}

    def _ranked_numbers(self, target_date: date) -> List[int]:
        """Return every number, hottest first; ties go to the smaller number."""
        if target_date not in self._rank_cache:
            prior = self._history.loc[self._history["date"] < target_date, "result"].tolist()
            end = max(0, len(prior) - self.skip_draws)
            window = prior[max(0, end - self.window_draws) : end]
            counts = Counter(n for result in window for n in self._main_numbers(result))
            self._rank_cache[target_date] = sorted(range(self.min_val, self.max_val + 1), key=lambda n: (-counts[n], n))
            if not window:
                # No usable history: avoid always proposing the lowest numbers.
                random.Random(f"{self.seed}|{target_date}").shuffle(self._rank_cache[target_date])
        return self._rank_cache[target_date]

    def propose_top_numbers(self, target_date: date, k: int) -> List[int]:
        """Return the ``k`` hottest numbers of the window, sorted."""
        return sorted(self._ranked_numbers(target_date)[:k])

    def predict(self, target_date: date, candidate_pool: List[int] | None = None) -> List[int]:
        """Return the next ticket for ``target_date``, overlapping earlier ones as little as possible."""
        ranked = self._ranked_numbers(target_date)
        if candidate_pool is not None:
            allowed = set(candidate_pool)
            ranked = [n for n in ranked if n in allowed]
        pool = ranked[: max(self.pool_size, self.number_predict)]

        issued = self._issued.setdefault((target_date, tuple(pool)), [])
        rng = random.Random(f"{self.seed}|{target_date}|{len(issued)}")
        samples = [sorted(rng.sample(pool, min(self.number_predict, len(pool)))) for _ in range(self.SAMPLE_SIZE)]
        ticket = min(samples, key=lambda t: sum(len(set(t) & set(other)) ** 3 for other in issued))
        issued.append(ticket)
        return list(ticket)

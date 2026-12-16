"""Focused regression tests for three corrected behaviours.

1. ``SlotSamplerStrategy`` must estimate its slot marginals only from draws
   strictly *before* the target date (no look-ahead), while keeping the
   per-``(pool, cutoff)`` histogram cache correct.
2. ``BasePowerPredictionSummaryGenerator._apply_frequency_specials`` must
   slice its lookback window chronologically, so "most recent N draws" means
   the newest draws regardless of the row order of ``strategy.df`` (the
   generator loads draws newest-first).
3. The generator report / ROI table must label tickets the way the cost
   actually counts them: each model's own per-draw budget (Trio = 6) times
   the special numbers wheeled for products that pick a special.

These tests are intentionally tiny (no full backtest of every strategy) so
they stay fast.
"""

import random
from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd

from machine_learning.render_prediction_535 import Power535PredictionSummaryGenerator
from machine_learning.strategies import HotNumbersStrategy
from machine_learning.strategies.slotsampler import SlotSamplerStrategy

SLOT_MIN, SLOT_MAX = 1, 55
SLOT_K = 6
SLOT_POOL = tuple(range(SLOT_MIN, SLOT_MAX + 1))

TARGET = date(2023, 2, 1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _draws_df(rows):
    """Build a draw frame from ``(date, main_numbers)`` pairs."""
    return pd.DataFrame([{"date": d, "result": list(nums), "id": str(i)} for i, (d, nums) in enumerate(rows)])


def _slot_model(df):
    return SlotSamplerStrategy(df, time_predict=1, min_val=SLOT_MIN, max_val=SLOT_MAX)


def _prior_and_future_rows():
    """Five prior draws with numbers 1..6, then draws on/after the target.

    The target-date draw and the draws after it use high numbers only, so any
    leakage into the histograms is visible immediately.
    """
    prior = [(date(2023, 1, 1) + timedelta(days=2 * i), [1, 2, 3, 4, 5, 6]) for i in range(5)]
    future = [
        (TARGET, [31, 32, 33, 34, 35, 36]),
        (TARGET + timedelta(days=2), [41, 42, 43, 44, 45, 46]),
    ]
    return prior, future


# ---------------------------------------------------------------------------
# 1. SlotSamplerStrategy: no look-ahead + cutoff-aware cache
# ---------------------------------------------------------------------------


class TestSlotSamplerNoLookAhead:
    def test_histograms_use_only_draws_strictly_before_cutoff(self):
        """The target draw itself must not contribute to its own marginals."""
        prior, future = _prior_and_future_rows()
        # Shuffle rows: the cutoff filter must not depend on row order.
        df = _draws_df(prior + future).sample(frac=1.0, random_state=0).reset_index(drop=True)
        model = _slot_model(df)

        histograms = model._histograms(SLOT_POOL, cutoff=TARGET)

        assert len(histograms) == SLOT_K
        for slot, (values, weights) in enumerate(histograms):
            assert set(values) <= {1, 2, 3, 4, 5, 6}, f"slot {slot} saw numbers from the target draw or later"
            # Every prior draw contributes exactly one value per slot.
            assert sum(weights) == len(prior), f"slot {slot} counted {sum(weights)} draws, expected {len(prior)}"

    def test_no_cutoff_still_uses_the_whole_frame(self):
        """``cutoff=None`` keeps the previous all-history behaviour."""
        prior, future = _prior_and_future_rows()
        model = _slot_model(_draws_df(prior + future))

        first_slot_values = model._histograms(SLOT_POOL)[0][0]

        assert {1, 31, 41} <= set(first_slot_values)

    def test_predictions_ignore_draws_on_or_after_the_target_date(self):
        """Appending future draws must not change any ticket for a past date."""
        prior, future = _prior_and_future_rows()
        # Different future numbers *and* extra draws, so leakage would be obvious.
        extra_future = [
            (TARGET + timedelta(days=4 + i), [50 - i, 51 - i, 52 - i, 53 - i, 54 - i, 55 - i]) for i in range(3)
        ]

        base = _slot_model(_draws_df(prior))
        augmented = _slot_model(_draws_df(prior + future + extra_future))

        base_tickets = [base.predict(TARGET) for _ in range(5)]
        augmented_tickets = [augmented.predict(TARGET) for _ in range(5)]

        assert base_tickets == augmented_tickets
        for ticket in base_tickets:
            assert len(ticket) == SLOT_K
            assert ticket == sorted(ticket)
            assert len(set(ticket)) == SLOT_K

    def test_histogram_cache_is_keyed_by_cutoff(self):
        """Each cutoff gets its own cached histograms; a repeat reuses them."""
        prior, future = _prior_and_future_rows()
        model = _slot_model(_draws_df(prior + future))

        near = model._histograms(SLOT_POOL, cutoff=TARGET)
        near_again = model._histograms(SLOT_POOL, cutoff=TARGET)
        with_future = model._histograms(SLOT_POOL, cutoff=TARGET + timedelta(days=10))

        assert near is near_again, "repeated lookups for one cutoff should hit the cache"
        assert near is not with_future, "different cutoffs must not share cached histograms"
        assert list(near[0][0]) == [1], "slot 0 before the cutoff is the prior draws' smallest number"
        assert {1, 31, 41} <= set(with_future[0][0])

    def test_predict_still_deterministic_and_date_seeded(self):
        """Same date + call index reproduces the same tickets across instances."""
        rng = random.Random(11)
        start = date(2023, 1, 1)
        rows = []
        for i in range(12):
            mains = sorted(rng.sample(range(SLOT_MIN, SLOT_MAX + 1), SLOT_K))
            rows.append((start + timedelta(days=i), mains))
        df = _draws_df(rows)

        first, second = _slot_model(df), _slot_model(df)
        seq_one = [tuple(first.predict(TARGET)) for _ in range(6)]
        seq_two = [tuple(second.predict(TARGET)) for _ in range(6)]

        assert seq_one == seq_two
        assert len(set(seq_one)) > 1, "successive tickets for one date should differ"


# ---------------------------------------------------------------------------
# 2. Special lookback picker: chronological window selection
# ---------------------------------------------------------------------------


def _specials_df(specials, future_specials=()):
    """Draw frame with an explicit special number per draw (5/35 layout)."""
    start = date(2024, 1, 1)
    rows = []
    for i, special in enumerate(specials):
        rows.append({"date": start + timedelta(days=i), "result": [1, 2, 3, 4, 5, special], "id": str(i)})
    for i, special in enumerate(future_specials):
        rows.append(
            {
                "date": date(2025, 7, 1) + timedelta(days=i),
                "result": [1, 2, 3, 4, 5, special],
                "id": f"f{i}",
            }
        )
    return pd.DataFrame(rows)


def _picked_specials(df, *, mode="hot", lookback_draws=10, offset_draws=0, top_n=1):
    generator = Power535PredictionSummaryGenerator()
    strategy = HotNumbersStrategy(df, time_predict=1, min_val=1, max_val=35)
    strategy.apply_product_config(generator.config)
    generator._apply_frequency_specials(
        strategy,
        top_n=top_n,
        lookback_draws=lookback_draws,
        offset_draws=offset_draws,
        mode=mode,
    )
    return strategy.predict_special(date(2025, 6, 1))


class TestSpecialLookbackChronology:
    """30 draws: oldest 10 → special 7, middle 10 → 4, newest 10 → 3."""

    SPECIALS = [7] * 10 + [4] * 10 + [3] * 10

    def test_window_is_the_most_recent_draws(self):
        df = _specials_df(self.SPECIALS)
        assert _picked_specials(df, lookback_draws=10) == [3]

    def test_offset_skips_the_most_recent_draws(self):
        df = _specials_df(self.SPECIALS)
        assert _picked_specials(df, lookback_draws=10, offset_draws=10) == [4]
        assert _picked_specials(df, lookback_draws=10, offset_draws=20) == [7]

    def test_newest_first_rows_give_the_same_window(self):
        """``_load_lottery_data`` sorts newest-first; the picker must not care."""
        ascending = _specials_df(self.SPECIALS)
        descending = ascending.iloc[::-1].reset_index(drop=True)

        for offset in (0, 10, 20):
            assert _picked_specials(ascending, lookback_draws=10, offset_draws=offset) == _picked_specials(
                descending, lookback_draws=10, offset_draws=offset
            ), f"row order changed the window at offset {offset}"

    def test_draws_after_the_target_date_are_excluded(self):
        df = _specials_df(self.SPECIALS, future_specials=[9] * 10)
        assert _picked_specials(df, lookback_draws=10) == [3]


# ---------------------------------------------------------------------------
# 3. Generator labels match the tickets the cost actually counts
# ---------------------------------------------------------------------------


def _fake_backtested_model(*, budget=4, draws=5, tickets_per_draw=2):
    """Minimal model stand-in with the fields the report reads."""
    rows = draws * tickets_per_draw
    df_eval = pd.DataFrame(
        {
            "date": [date(2023, 1, 1) + timedelta(days=i) for i in range(rows)],
            "draw_id": [str(i // tickets_per_draw) for i in range(rows)],
            "result": [[1, 2, 3, 4, 5, 6]] * rows,
            "predicted": [[1, 2, 3, 4, 5, 6]] * rows,
            "predicted_special": [None] * rows,
            "main_match": [0] * rows,
            "special_match": [0] * rows,
            "correct_num": [0] * rows,
        }
    )
    df_backtest = pd.DataFrame(
        {
            "date": [date(2023, 1, 1) + timedelta(days=i) for i in range(draws)],
            "result": [[1, 2, 3, 4, 5, 6]] * draws,
        }
    )
    return SimpleNamespace(
        df_backtest=df_backtest,
        df_backtest_evaluate=df_eval,
        revenue=lambda: (rows * 10_000, 0, -rows * 10_000),
        _prize_for=lambda m, s: 0,
        prize_fn=None,
        prices={},
        product_name="",
        ticket_price=10_000,
        min_val=1,
        max_val=35,
        number_predict=5,
        time_predict=budget,
        special_pick_required=False,
    )


class TestTicketLabeling:
    def test_entry_carries_the_models_own_budget(self, monkeypatch):
        """Trio runs 6 tickets/draw while TPD is 4 — the entry must say 6."""
        generator = Power535PredictionSummaryGenerator()
        df_pd = pd.DataFrame(
            [
                {
                    "date": date(2023, 1, 1) + timedelta(days=2 * i),
                    "result": [1, 2, 3, 4, 5, (i % 12) + 1],
                    "id": str(i),
                }
                for i in range(8)
            ]
        )
        defs = generator._build_strategy_defs(df_pd)
        for _, model in defs:
            # Skip the (expensive) backtest; we only assert the recorded budget.
            model.backtest = lambda *a, **k: None
            model.evaluate = lambda *a, **k: None

        entries = generator._build_and_run_strategies(df_pd)

        assert len(entries) == len(defs)
        for (name, budget, model), (_, def_model) in zip(entries, defs):
            assert budget == def_model.time_predict, f"{name}: reported {budget}, model uses {def_model.time_predict}"

        trio_budgets = {budget for name, budget, _ in entries if "Trio" in name}
        assert trio_budgets == {6}, f"Trio should report its own 6/draw budget, got {trio_budgets}"

    def test_actual_tickets_per_draw_matches_cost_rows(self):
        generator = Power535PredictionSummaryGenerator()
        model = _fake_backtested_model(budget=4, draws=5, tickets_per_draw=4)

        # 5 draws × 4 tickets = 20 evaluated rows (the rows ``revenue()`` prices).
        assert generator._actual_tickets_per_draw(model) == 4.0

    def test_strategy_report_separates_budget_from_tickets_bought(self):
        generator = Power535PredictionSummaryGenerator()
        model = _fake_backtested_model(budget=4, draws=5, tickets_per_draw=4)

        report = generator._generate_strategy_report(model, "Cluster Burst", 4)

        assert "| Main-number tickets per draw | 4 |" in report
        assert "| Tickets bought per draw (incl. specials) | 4.0 |" in report
        assert "| Tickets per day |" not in report

    def test_roi_table_reports_real_tickets_per_draw(self):
        generator = Power535PredictionSummaryGenerator()
        strategies = [
            ("Cluster Burst", 4, _fake_backtested_model(budget=4, draws=5, tickets_per_draw=4)),
            (
                "Inverse Hybrid: Trio (Cold + PairFreq + Pattern)",
                6,
                _fake_backtested_model(budget=6, draws=5, tickets_per_draw=6),
            ),
        ]

        table = generator._roi_comparison_table(strategies)

        assert "| Tickets/Draw |" in table
        assert "| 4.0 |" in table  # 5 draws × 4 tickets
        assert "| 6.0 |" in table  # Trio: 5 draws × 6 tickets
        assert f"**{generator.TPD} tickets/draw**" not in table

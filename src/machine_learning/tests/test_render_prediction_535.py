"""
Tests for Power535PredictionSummaryGenerator (render_prediction_535.py).
"""

import json
import random
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pendulum
import polars as pl
import pytest

from machine_learning.render_prediction_535 import Power535PredictionSummaryGenerator
from machine_learning.strategies import SkipRecentHotStrategy


def _make_535_df(n: int = 20, seed: int = 42) -> pd.DataFrame:
    """Generate a synthetic pandas DataFrame matching Power 5/35 schema.

    Each row has 5 main numbers + 1 special (số đặc biệt in 1..12), matching
    the real Power 5/35 result format consumed by ``apply_product_config``.
    """
    rng = random.Random(seed)
    start = date(2023, 1, 1)
    rows = []
    for i in range(n):
        draw_date = start + timedelta(days=i * 2)
        mains = sorted(rng.sample(range(1, 36), 5))
        special = rng.randint(1, 12)
        rows.append({"date": draw_date, "result": mains + [special], "id": str(i + 1)})
    return pd.DataFrame(rows)


class TestPower535PredictionSummaryGenerator:
    def test_init(self):
        generator = Power535PredictionSummaryGenerator()
        assert generator.min_val == 1
        assert generator.max_val == 35
        assert generator.number_predict == 5

    def test_build_and_run_strategies(self):
        df_pd = _make_535_df(n=10)
        generator = Power535PredictionSummaryGenerator()

        strategies = generator._build_and_run_strategies(df_pd)
        assert len(strategies) > 0

        for name, tpd, model in strategies:
            # The report must carry the model's own budget (Trio = 6), not TPD.
            assert tpd == model.time_predict, f"{name}: budget {tpd} != model.time_predict {model.time_predict}"
            assert model.min_val == 1
            assert model.max_val == 35
            assert model.number_predict == 5
            assert model.df_backtest is not None
            assert model.df_backtest_evaluate is not None

    def test_hot_specials_top_4(self):
        """5/35 should use only the top-4 hot specials, not wheel through 1..12.

        With TPD=4 mains × 4 specials = 16 tickets per draw (down from 48).
        """
        # 500 draws of synthetic data (≈ 2.7 years at 1 draw / 2 days) so the
        # lookback window is fully populated for the vast majority of rows.
        df_pd = _make_535_df(n=500)
        generator = Power535PredictionSummaryGenerator()
        strategies = generator._build_and_run_strategies(df_pd)

        assert generator.SPECIALS_TOP_N == 4

        for name, tpd, model in strategies:
            assert model.special_pick_required is True
            assert model.df_backtest is not None
            assert model.df_backtest_evaluate is not None

            # Once the lookback is full, predict_special returns at most 4
            # specials and they're all in 1..12.
            specials = model.predict_special(date(2024, 6, 1))
            assert isinstance(specials, list)
            assert len(specials) <= 4
            assert all(1 <= s <= 12 for s in specials)

            # Almost every draw should give exactly 2 × 4 = 8 rows.  Only the
            # very first draws (lookback still filling) deviate, so the total
            # is at most 12 × tpd = 24 above the perfect-draw total.
            draws = len(model.df_backtest)
            rows = len(model.df_backtest_evaluate)
            expected_full = draws * tpd * 4
            # First draw uses the full [1..12] fallback → +tpd×8 extra rows.
            # Allow a small slack for that.
            assert rows <= expected_full + tpd * 8, (
                f"{name}: too many rows ({rows}), expected ≤ {expected_full + tpd * 8}"
            )
            # And we should have a clear reduction from the old 24-per-draw
            # baseline.
            old_baseline = draws * tpd * 12
            assert rows < old_baseline, f"{name}: should be < {old_baseline} rows (old 24/draw baseline), got {rows}"

    def test_hot_specials_picks_most_frequent(self):
        """The picked specials should be the most frequent in the lookback.

        Builds a dataset with skewed frequency distribution, then asserts the
        hot picker returns the high-frequency specials (7, 5, 11) and excludes
        the low-frequency ones (1, 2) once the lookback has data.
        """
        # 40 draws with controlled frequency:
        #   7 → 15 times (hottest), 5 → 12 times, 11 → 8 times,
        #   4 → 3 times, 1 → 1 time, 2 → 1 time
        special_pool = [7] * 15 + [5] * 12 + [11] * 8 + [4] * 3 + [1] * 1 + [2] * 1
        assert len(special_pool) == 40

        df_rows = []
        rng = random.Random(7)
        start = date(2024, 1, 1)
        for i, special in enumerate(special_pool):
            draw_date = start + timedelta(days=i * 2)
            mains = sorted(rng.sample(range(1, 36), 5))
            df_rows.append({"date": draw_date, "result": mains + [special], "id": str(i)})

        df_pd = pd.DataFrame(df_rows)
        generator = Power535PredictionSummaryGenerator()

        from machine_learning.strategies import HotNumbersStrategy

        strat = HotNumbersStrategy(df_pd, time_predict=1, min_val=1, max_val=35)
        strat.apply_product_config(generator.config)
        generator._apply_hot_specials(strat, top_n=4, lookback_days=365)
        picked = strat.predict_special(date(2025, 1, 1))
        assert 7 in picked, f"special 7 (hottest, 15x) should be picked, got {picked}"
        assert 5 in picked, f"special 5 (2nd, 12x) should be picked, got {picked}"
        assert 11 in picked, f"special 11 (3rd, 8x) should be picked, got {picked}"
        assert 1 not in picked, f"special 1 (rare, 1x) should be excluded, got {picked}"
        assert 2 not in picked, f"special 2 (rare, 1x) should be excluded, got {picked}"
        assert len(picked) == 4

    def test_cold_specials_picks_least_frequent(self):
        """The picked cold specials should be the least frequent in the lookback."""
        special_pool = [7] * 15 + [5] * 12 + [11] * 8 + [4] * 3 + [1] * 1 + [2] * 1
        df_rows = []
        rng = random.Random(7)
        start = date(2024, 1, 1)
        for i, special in enumerate(special_pool):
            draw_date = start + timedelta(days=i * 2)
            mains = sorted(rng.sample(range(1, 36), 5))
            df_rows.append({"date": draw_date, "result": mains + [special], "id": str(i)})

        df_pd = pd.DataFrame(df_rows)
        generator = Power535PredictionSummaryGenerator()

        from machine_learning.strategies import ColdNumbersStrategy

        strat = ColdNumbersStrategy(df_pd, time_predict=1, min_val=1, max_val=35)
        strat.apply_product_config(generator.config)
        generator._apply_frequency_specials(strat, top_n=4, lookback_draws=365, mode="cold")
        picked = strat.predict_special(date(2025, 1, 1))
        # 1 and 2 appear only 1x, 3, 6, 8, 9, 10, 12 appear 0x. So cold should pick 0x or 1x numbers.
        assert 7 not in picked, f"special 7 (hottest, 15x) should NOT be picked, got {picked}"
        assert 5 not in picked, f"special 5 (2nd hottest, 12x) should NOT be picked, got {picked}"
        assert len(picked) == 4

    def test_roi_comparison_table(self):
        df_pd = _make_535_df(n=5)
        generator = Power535PredictionSummaryGenerator()
        strategies = generator._build_and_run_strategies(df_pd)

        table_md = generator._roi_comparison_table(strategies)
        assert f"Strategy Performance Comparison ({generator.PRODUCT_DISPLAY})" in table_md
        assert "| Rank | Strategy |" in table_md

    def test_yearly_breakdown_table(self):
        """Yearly breakdown should aggregate per-year and include a Total row."""
        df_pd = _make_535_df(n=20)
        generator = Power535PredictionSummaryGenerator()
        strategies = generator._build_and_run_strategies(df_pd)

        name, tpd, model = strategies[0]
        table_md = generator._yearly_breakdown_table(model)

        # Header + Total row
        assert "| Year | Draws | Predictions |" in table_md
        assert "| **Total** |" in table_md
        # Synthetic data starts 2023-01-01 → at least one 2023 row
        assert "| 2023 |" in table_md
        # Net profit / ROI cells present
        assert "Net Profit (VND)" in table_md
        assert "ROI |" in table_md

    def test_yearly_breakdown_table_empty(self):
        """No backtest data → friendly placeholder instead of a crash."""
        from types import SimpleNamespace

        from machine_learning.strategies.base import PredictModel

        generator = Power535PredictionSummaryGenerator()
        model = SimpleNamespace(
            df_backtest=None,
            df_backtest_evaluate=None,
            prize_fn=None,
            ticket_price=PredictModel.ticket_price,
            prices=PredictModel.prices,
        )
        out = generator._yearly_breakdown_table(model)
        assert "No evaluation data available" in out

    def test_generate_prediction_summary_content(self, tmp_path):
        df_pd = _make_535_df(n=5)
        generator = Power535PredictionSummaryGenerator()

        # Mock _load_lottery_data to return mock data as Polars DF
        df_pl = pl.from_pandas(df_pd)
        generator._load_lottery_data = lambda: df_pl

        summary = generator.generate_prediction_summary()
        assert f"# 🔮 Vietlott {generator.PRODUCT_DISPLAY} Prediction Summary" in summary
        assert "Prediction Models" in summary

    def test_next_draw_date_uses_draw_cadence(self):
        """Next-draw date lands on an inferred draw weekday (Sun/Tue/Thu here)."""
        df_pd = _make_535_df(n=500)
        generator = Power535PredictionSummaryGenerator()

        next_date = generator._next_draw_date(df_pd)
        latest = pd.to_datetime(df_pd["date"]).max()
        assert next_date is not None
        assert next_date > latest
        # Synthetic draws: 2023-01-01 (Sunday) + i*2 days → Sun/Tue/Thu cadence.
        assert next_date.weekday() in {6, 2, 4}

    def test_next_draw_date_falls_back_to_interval(self):
        """Tiny datasets without an inferable cadence use latest + interval."""
        df_pd = _make_535_df(n=5)
        generator = Power535PredictionSummaryGenerator()

        next_date = generator._next_draw_date(df_pd)
        latest = pd.to_datetime(df_pd["date"]).max()
        assert next_date == latest + pd.Timedelta(days=2)

    def test_predict_next_draw_numbers(self):
        """Each strategy returns deduped 5-number tickets + ≤4 specials for the next draw."""
        df_pd = _make_535_df(n=500)
        generator = Power535PredictionSummaryGenerator()

        result = generator.predict_next_draw_numbers()
        assert result is not None
        assert result["next_draw_date"] > pd.to_datetime(df_pd["date"]).max()

        entries = result["strategies"]
        assert len(entries) > 0
        for entry in entries:
            assert entry["tickets"], f"{entry['strategy']} produced no tickets"
            assert len(entry["tickets"]) <= generator.TPD
            for ticket in entry["tickets"]:
                assert len(ticket) == 5
                assert len(set(ticket)) == 5
                assert all(1 <= n <= 35 for n in ticket)
            assert len(entry["specials"]) <= 4
            assert all(1 <= s <= 12 for s in entry["specials"])

    def test_next_draw_section_in_summary(self):
        """The generated markdown contains the next-draw number section."""
        df_pd = _make_535_df(n=8)
        generator = Power535PredictionSummaryGenerator()
        generator._load_lottery_data = lambda: pl.from_pandas(df_pd)

        summary = generator.generate_prediction_summary()
        assert "Bộ số dự đoán cho kỳ quay kế tiếp" in summary
        assert generator.next_draw_result is not None
        assert len(generator.next_draw_result["strategies"]) > 0

    def test_save_prediction_summary(self, tmp_path):
        df_pd = _make_535_df(n=5)
        generator = Power535PredictionSummaryGenerator()
        generator._load_lottery_data = lambda: pl.from_pandas(df_pd)

        out_file = tmp_path / "readme_535_test.md"
        generator.save_prediction_summary(output_path=out_file)

        assert out_file.exists()
        content = out_file.read_text(encoding="utf-8")
        assert generator.PRODUCT_DISPLAY in content

    @staticmethod
    def _write_prizes(path: Path, draws: list[tuple[int, str, str, str]]) -> None:
        """Write (id, date, jackpot, winners) tuples in the crawled prize format."""
        path.write_text(
            "\n".join(
                json.dumps(
                    {
                        "id": f"{i:05d}",
                        "date": d,
                        "prizes": [{"prize_name": "Giải Độc Đắc", "prize_value": v, "winners_count": w}],
                    }
                )
                for i, d, v, w in draws
            )
        )

    def test_split_draws_use_only_prior_information(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A split draw is the 21:00 draw on the day after an unwon jackpot above 12B."""
        path = tmp_path / "prizes.jsonl"
        split = (4, "2026-01-02", "14.000.000.000", "0")
        draws = [
            (1, "2026-01-01", "11.000.000.000", "0"),
            (2, "2026-01-01", "12.500.000.000", "0"),  # passes the threshold
            (3, "2026-01-02", "13.000.000.000", "0"),  # 13:00, not the split draw
            split,
            split,  # crawled twice: must not arm another split
            (5, "2026-01-03", "13.000.000.000", "0"),
            (6, "2026-01-03", "13.500.000.000", "1"),  # won the same day: no split follows
            (7, "2026-01-04", "6.000.000.000", "0"),
            (8, "2026-01-04", "12.100.000.000", "0"),  # split still to come
        ]
        self._write_prizes(path, draws)
        monkeypatch.setattr(Power535PredictionSummaryGenerator, "PRIZE_FILE", path)
        generator = Power535PredictionSummaryGenerator()

        assert generator._scan_split_draws() == ({"00004"}, "2026-01-04", "00008")
        assert generator._load_eligible_draw_ids(pl.DataFrame({"id": ["00003", "00004"]})) == {"00004"}
        assert generator._load_eligible_draw_ids(pl.DataFrame({"id": ["1"]})) is None

        for hour, expected in ((20, "21h ngày 2026-01-05 là kỳ chia giải"), (22, "đã qua")):
            now = pendulum.datetime(2026, 1, 5, hour, tz="Asia/Ho_Chi_Minh")
            monkeypatch.setattr(pendulum, "now", lambda now=now: now)
            assert expected in generator._jackpot_eligibility_line()

    def test_split_draws_ignore_triggers_before_a_data_gap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing draw may hold the winner, so no split is inferred across it."""
        path = tmp_path / "prizes.jsonl"
        self._write_prizes(path, [(2, "2026-01-01", "12.500.000.000", "0"), (4, "2026-01-02", "6.000.000.000", "0")])
        monkeypatch.setattr(Power535PredictionSummaryGenerator, "PRIZE_FILE", path)

        assert Power535PredictionSummaryGenerator()._scan_split_draws() == (set(), None, "00004")

    def test_steiner_random_hybrid_uses_power_535_settings(self) -> None:
        """Nested strategies must sample five main numbers, not the 6/55 defaults."""
        generator = Power535PredictionSummaryGenerator()
        model = dict(generator._extra_strategy_defs(_make_535_df(n=60)))["Hybrid: Steiner (top 20) + Random"]

        for voter in (model.base, model.steiner):
            assert voter.number_predict == 5
            assert voter.has_special

    def test_skip_recent_hot_ignores_recent_draws(self) -> None:
        """Only the window before the skipped draws decides the pool, and tickets are reproducible."""
        rows = [
            {"date": date(2026, 1, 1) + timedelta(days=i), "id": f"{i:05d}", "result": mains + [1]}
            for i, mains in enumerate([[21, 22, 23, 24, 25]] * 5 + [[1, 2, 3, 4, 5]] * 3 + [[11, 12, 13, 14, 15]] * 4)
        ]
        target = date(2026, 1, 13)

        def build() -> SkipRecentHotStrategy:
            model = SkipRecentHotStrategy(
                pd.DataFrame(rows), min_val=1, max_val=35, skip_draws=4, window_draws=3, pool_size=5
            )
            return model.apply_product_config(Power535PredictionSummaryGenerator().config)

        assert build().propose_top_numbers(target, 5) == [1, 2, 3, 4, 5]
        assert build().predict(target) == [1, 2, 3, 4, 5]
        # Draws on or after the target date must not leak in.
        assert build().propose_top_numbers(date(2026, 1, 10), 5) == [21, 22, 23, 24, 25]

        model, again = build(), build()
        model.pool_size = again.pool_size = 10
        tickets = [model.predict(target) for _ in range(4)]
        assert tickets == [again.predict(target) for _ in range(4)]
        assert len({tuple(t) for t in tickets}) == 4

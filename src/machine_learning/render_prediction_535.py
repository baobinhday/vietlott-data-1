#!/usr/bin/env python
"""
Prediction Summary Generator for Vietlott Power 5/35 Data.

Thin subclass of :class:`BasePowerPredictionSummaryGenerator` that
configures the base for the Power 5/35 product.  All strategy
construction, backtest orchestration and markdown assembly is shared
with Power 6/55 and Power 6/45 via ``render_prediction_base.py``.

Note
----
Power 5/35 uses ``TPD = 4`` (four main-number tickets per draw) and is
the only product where ``special_pick_required=True``.  Instead of
wheeling through all 12 specials (which would yield ``4 × 12 = 48``
tickets per draw), we set ``SPECIALS_TOP_N = 4`` so the base class
overrides ``predict_special`` to return only the 4 highest-ranked
specials in the lookback window per draw date.  Effective cost becomes
``4 × 4 = 16`` tickets per draw.  The generated ROI table reports that
real count per strategy under ``Tickets/Draw``.

"Special" mode (jackpot-split draws)
-----------------------------------
With :attr:`DD_FILTER_ENABLED` set to ``True`` tickets are bought only on
"kỳ chia giải" draws.  When the Độc Đắc exceeds :attr:`DD_THRESHOLD`
(12B VND) without a winner on day D, the 21:00 draw of the next day pays
the jackpot out to the lower tiers if it is still not won.  In that mode:

* The strategies, voters and lookback windows still see the **full**
  historical dataset (so they can learn from every draw, not just
  the eligible ones).
* Only the split draws generate tickets.  They are identified from
  earlier draws alone, including those where the jackpot ended up won.
* The output file is renamed to ``<base>_special.md`` and the
  product display gains a ``(Special: …)`` suffix.

Leave the flag at ``False`` to keep the original behaviour (one
ticket per draw on the full history).

Next-draw numbers
-----------------
Generating the summary (or running ``main()``) also emits the predicted
number sets ("bộ số") for the next upcoming draw: a
"Bộ số dự đoán cho kỳ quay kế tiếp" section at the top of the generated
markdown, plus a log line per strategy via
:meth:`log_next_draw_numbers`.
"""

from pathlib import Path
from typing import ClassVar, List, Optional, Set, Tuple

import pendulum
import polars as pl
from loguru import logger

from machine_learning.render_prediction_base import BasePowerPredictionSummaryGenerator
from machine_learning.strategies import (
    AntiShareStrategy,
    ClusterStrategy,
    HybridStrategy,
    QuasiRandomStrategy,
    RandomModel,
    SkipRecentHotStrategy,
    SlotSamplerStrategy,
    SteinerStrategy,
)
from machine_learning.strategies.base import PredictModel


class Power535PredictionSummaryGenerator(BasePowerPredictionSummaryGenerator):
    """Power 5/35 prediction summary generator."""

    PRODUCT_NAME: ClassVar[str] = "power_535"
    TPD: ClassVar[int] = 4  # 4 mains × 4 specials (SPECIALS_TOP_N) = 16 tickets / draw
    BEST_THRESHOLD: ClassVar[int] = 3
    OUTPUT_NAME: ClassVar[str] = "readme_535.md"
    PRODUCT_DISPLAY: ClassVar[str] = "Power 5/35"
    INCLUDES_SOLO_BASELINES: ClassVar[bool] = True
    INCLUDES_PATTERN_HYBRID: ClassVar[bool] = True
    SPECIALS_TOP_N: ClassVar[int | None] = 4
    # Chế độ chọn số đặc biệt: "hot", "cold", "long_absence", "markov_steiner", "intersection_la_mc"
    SPECIALS_MODE: ClassVar[str] = (
        "long_absence"  # Khuyến nghị: "intersection_la_mc" (Top 1 cho dàn 4 số) hoặc "markov_steiner"
    )
    SPECIALS_LOOKBACK_DRAWS: ClassVar[int] = 60  # Cửa sổ lookback 60 kỳ quay
    SPECIALS_OFFSET_DRAWS: ClassVar[int] = 30  # Lùi 30 kỳ quay trước ngày hiện tại để bắt đầu lookback

    # Jackpot-split threshold (see :mod:`vietlott.config.prizes`).
    DD_FILTER_ENABLED: ClassVar[bool] = True
    DD_THRESHOLD: ClassVar[int] = 12_000_000_000  # 12B VND
    DD_FILTER_DISPLAY_SUFFIX: ClassVar[str] = " (Special: chỉ chơi kỳ chia giải Độc Đắc)"
    PRIZE_FILE: ClassVar[Path] = Path(__file__).resolve().parents[2] / "data" / "power535_prizes.jsonl"
    JACKPOT_PRIZE_NAME: ClassVar[str] = "Giải Độc Đắc"

    INVERSE_HYBRID_TOP_K: ClassVar[int] = 15

    def _scan_split_draws(self) -> Tuple[Set[str], Optional[str], Optional[str]]:
        """Find the jackpot-split draws using only information known before each draw.

        Returns
        -------
        (split_ids, pending_since, latest_id)
            ``pending_since`` is the date on which the jackpot passed the
            threshold when its split draw is not in the prize file yet,
            otherwise ``None``.  ``latest_id`` is the last draw in the file.
        """
        split_ids: Set[str] = set()
        pending: Optional[str] = None
        latest: Optional[str] = None
        if not self.PRIZE_FILE.exists():
            return split_ids, pending, latest

        records = {int(rec["id"]): rec for rec in pl.read_ndjson(self.PRIZE_FILE).to_dicts()}
        previous_id: Optional[int] = None
        for draw_id, rec in sorted(records.items()):
            # A missing draw may have been the winning or the split one, so
            # a trigger from before the gap can no longer be trusted.
            if previous_id is not None and draw_id != previous_id + 1:
                pending = None
            previous_id = draw_id
            jackpot = next((p for p in rec["prizes"] if p["prize_name"] == self.JACKPOT_PRIZE_NAME), None)
            if jackpot is None:
                continue
            latest = str(rec["id"])
            value = int(str(jackpot["prize_value"]).replace(".", "") or 0)
            won = int(str(jackpot["winners_count"]).replace(".", "") or 0) > 0
            # Two draws a day since launch: even ids are the 21:00 session.
            is_split = pending is not None and draw_id % 2 == 0 and pending < str(rec["date"])
            if is_split:
                split_ids.add(latest)
            if is_split or won:
                pending = None
            elif pending is None and value > self.DD_THRESHOLD:
                pending = str(rec["date"])
        return split_ids, pending, latest

    def _load_eligible_draw_ids(self, df: pl.DataFrame) -> Set[str] | None:
        """Return the jackpot-split draw ids, or ``None`` (all draws) when none match ``df``."""
        eligible, _, _ = self._scan_split_draws()
        df_ids = set(df["id"].cast(pl.String).to_list()) if "id" in df.columns else set()
        if not df_ids & eligible:
            logger.warning(f"{self.PRODUCT_DISPLAY}: no split draws found in the dataset; running on all draws.")
            return None
        logger.info(f"{self.PRODUCT_DISPLAY}: buying tickets on {len(eligible)}/{df.height} draws (split draws only).")
        return eligible

    def _jackpot_eligibility_line(self) -> Optional[str]:
        """Say whether a jackpot-split draw is coming up, per the crawled prize data."""
        if not self.DD_FILTER_ENABLED:
            return None
        _, pending, latest = self._scan_split_draws()
        if latest is None:
            return None
        split_at = pendulum.parse(pending, tz="Asia/Ho_Chi_Minh").add(days=1).at(21) if pending else None
        if split_at is None:
            verdict = "chưa có kỳ chia giải sắp tới, nên chờ"
        elif split_at > pendulum.now():
            verdict = f"kỳ 21h ngày {split_at:%Y-%m-%d} là kỳ chia giải, nếu trước đó chưa ai trúng Độc Đắc"
        else:
            verdict = (
                f"kỳ chia giải 21h ngày {split_at:%Y-%m-%d} đã qua, cần cập nhật dữ liệu giải để biết kỳ tiếp theo"
            )
        return f"Theo dữ liệu giải đến kỳ #{latest}: {verdict}."

    def _extra_strategy_defs(self, df_pd) -> List[Tuple[str, PredictModel]]:
        """Append the 5/35-specific ``AntiShare`` and ``Cluster Burst`` strategies.

        Anti-popularity selection fits 5/35: the jackpot is pari-mutuel
        and split draws share the pool per tier by winner count, so
        unpopular combinations keep more conditional value.  (Packing is
        deliberately excluded: its max-spread objective conflicts with
        the many-small-wins goal for this product.)

        Cluster Burst is the structural opposite of every other
        (diversifying) strategy: all tickets in a draw share a common
        core so that when the core hits, many tickets win simultaneously.
        Expected value is unchanged (linearity); only the shape of the
        outcome distribution becomes bursty, matching the product's
        many-simultaneous-small-wins objective.  Special numbers are
        handled by the standard ``predict_special`` override path.
        """
        return [
            (
                "Hybrid: Steiner (top 20) + Random",
                # Picked after a 611-variant sweep on the split draws.  Its
                # result depends on the random seed: over 400 seeds the median
                # ROI was about -43%, so one lucky run is no evidence of an edge.
                HybridStrategy(
                    base=self._make_voter(RandomModel, df_pd, self.TPD).apply_product_config(self.config),
                    steiner=self._make_voter(SteinerStrategy, df_pd, 1, lookback_days=365).apply_product_config(
                        self.config
                    ),
                    top_k=20,
                    time_predict=self.TPD,
                ),
            ),
            (
                "Skip Recent Hot (skip 45, window 10, top 10)",
                # Best-looking of 884 settings on the split draws, not a proven edge:
                # 75% of 150 seeds end in profit, but about 80% of the gains come from
                # draw 00054 and skipping 43 or 46 draws instead mostly loses.
                self._make_voter(SkipRecentHotStrategy, df_pd, self.TPD, skip_draws=45, window_draws=10, pool_size=10),
            ),
            (
                "AntiShare Strategy",
                self._make_voter(AntiShareStrategy, df_pd, self.TPD, lookback_days=365),
            ),
            (
                "Cluster Burst",
                self._make_voter(ClusterStrategy, df_pd, self.TPD, core_size=3),
            ),
            (
                "Slot Sampler",
                self._make_voter(SlotSamplerStrategy, df_pd, self.TPD),
            ),
            (
                "Quasi-Random Lattice",
                self._make_voter(QuasiRandomStrategy, df_pd, self.TPD),
            ),
        ]


def main():
    """Main entry point for Power 5/35 prediction summary generation."""
    generator = Power535PredictionSummaryGenerator()
    generator.save_prediction_summary()
    generator.log_next_draw_numbers()
    logger.info("Power 5/35 prediction summary generation completed successfully!")


if __name__ == "__main__":
    main()

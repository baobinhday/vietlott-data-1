"""Tests for the extra prize sources and their order in the prize crawler."""

import json
from pathlib import Path

import pytest

import crawl_prizes
import prize_sources

FIXTURES = Path(__file__).parent / "fixtures" / "prizes"
PRODUCTS = list(prize_sources.MEDIA_FEEDS)
LATEST_535 = {"id": "01104", "date": "2027-01-01", "result": [6, 9, 14, 16, 35, 8]}
SECOND_535 = {"id": "01103", "date": "2027-01-01", "result": [3, 5, 14, 26, 29, 4]}


def _feed(product: str) -> str:
    return (FIXTURES / f"{prize_sources.MEDIA_FEEDS[product]}.json").read_text(encoding="utf-8")


def _xskt() -> str:
    return (FIXTURES / "xskt.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("product", PRODUCTS)
def test_official_feed_and_xskt_agree(product: str) -> None:
    latest = prize_sources.parse_media_feed(product, _feed(product))
    listed = prize_sources.parse_xskt_page(product, _xskt())

    assert listed[latest["id"]]["prizes"] == latest["prizes"]
    assert listed[latest["id"]]["signature"] == latest["signature"]


@pytest.mark.parametrize("product", PRODUCTS)
def test_tier_names_match_existing_data(product: str) -> None:
    data_file = crawl_prizes.DATA_DIR / f"{product}_prizes.jsonl"
    official = [r for r in map(json.loads, data_file.read_text(encoding="utf-8").splitlines()) if "source" not in r]
    names = [p["prize_name"] for p in prize_sources.parse_media_feed(product, _feed(product))["prizes"]]

    assert names == [p["prize_name"] for p in official[-1]["prizes"]]


def test_split_draw_keeps_the_real_prize_values() -> None:
    prizes = prize_sources.parse_media_feed("power535", _feed("power535"))["prizes"]

    assert prizes[0] == {"prize_name": "Giải Độc Đắc", "winners_count": "0", "prize_value": "22.264.071.500"}
    assert prizes[1] == {"prize_name": "Giải Nhất", "winners_count": "4", "prize_value": "1.885.376.625"}


def test_unpublished_counts_are_rejected() -> None:
    feed = json.loads(_feed("power645"))
    feed["slg"] = [0, 0, 0]

    with pytest.raises(ValueError, match="not published"):
        prize_sources.parse_media_feed("power645", json.dumps(feed))


def test_check_page_yields_no_draws() -> None:
    assert prize_sources.parse_xskt_page("power655", "<title>Đang kiểm tra truy cập...</title>") == {}


def test_draw_with_different_numbers_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prize_sources, "_get", lambda url: _xskt())
    wrong = {**LATEST_535, "result": [1, 2, 3, 4, 5, 6]}

    assert list(prize_sources.fetch_xskt_prizes("power535", [wrong, SECOND_535])) == ["01103"]


def _run_crawl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, draws: list[dict], pages: dict) -> tuple[dict, list]:
    asked: list[str] = []

    def fetch_page(product: str, draw_id: str) -> list:
        asked.append(draw_id)
        return pages.get(draw_id, [])

    def get(url: str) -> str:
        return _feed("power535") if "media.vietlott.vn" in url else _xskt()

    monkeypatch.setattr(crawl_prizes, "DATA_DIR", tmp_path)
    monkeypatch.setattr(crawl_prizes, "fetch_draw_prizes", fetch_page)
    monkeypatch.setattr(prize_sources, "_get", get)
    (tmp_path / "power535.jsonl").write_text("".join(json.dumps(d) + "\n" for d in draws), encoding="utf-8")
    crawl_prizes.crawl_product_prizes("power535", max_workers=1)
    lines = (tmp_path / "power535_prizes.jsonl").read_text(encoding="utf-8").splitlines()
    return {r["id"]: r for r in map(json.loads, lines)}, asked


def test_crawl_falls_back_to_xskt_when_vietlott_page_is_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records, asked = _run_crawl(tmp_path, monkeypatch, [SECOND_535, LATEST_535], {})

    assert records["01104"]["source"] == "media.vietlott.vn"
    assert records["01103"]["source"] == "xskt.com.vn"
    assert asked == ["01103"]


def test_crawl_prefers_vietlott_page_over_xskt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    page = [{"prize_name": "Giải Độc Đắc", "winners_count": "0", "prize_value": "1"}]
    records, _ = _run_crawl(tmp_path, monkeypatch, [SECOND_535], {"01103": page})

    assert records["01103"]["prizes"] == page
    assert "source" not in records["01103"]


def test_crawl_stops_asking_vietlott_after_repeated_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    draws = [{**SECOND_535, "id": f"{i:05d}"} for i in range(1, 30)] + [SECOND_535]
    records, asked = _run_crawl(tmp_path, monkeypatch, draws, {})

    assert len(asked) == crawl_prizes.MAX_CONSECUTIVE_FAILURES
    assert list(records) == ["01103"]


def test_failures_are_counted_across_products(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(crawl_prizes, "DATA_DIR", tmp_path)
    monkeypatch.setattr(crawl_prizes, "fetch_draw_prizes", lambda product, draw_id: asked.append(product) or [])
    monkeypatch.setattr(prize_sources, "_get", lambda url: None)
    for product in PRODUCTS:
        draws = [{"id": f"{i:05d}", "date": "2027-01-01", "result": [1]} for i in range(3)]
        (tmp_path / f"{product}.jsonl").write_text("".join(json.dumps(d) + "\n" for d in draws), encoding="utf-8")

    crawl_prizes.main.callback(product="all", workers=1, limit=None)

    assert len(asked) == crawl_prizes.MAX_CONSECUTIVE_FAILURES


@pytest.mark.parametrize("raw", ["null", "[]", "{}", '"x"', '{"live_ky": "01104", "giai": null}', "<html></html>", ""])
def test_malformed_feed_does_not_stop_the_crawl(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prize_sources, "_get", lambda url: raw)

    for product in PRODUCTS:
        assert prize_sources.fetch_media_prizes(product, [LATEST_535]) == {}

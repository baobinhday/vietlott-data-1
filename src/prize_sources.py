"""
Extra sources for the prize table of a draw, used by crawl_prizes.py.

- media.vietlott.vn: official JSON feed, latest draw only.
- xskt.com.vn: third-party HTML lists of past draws, used when vietlott.vn has no answer.
"""

import json
import re
from typing import Any, Dict, List, Optional

import requests
from bs4 import BeautifulSoup, Tag
from loguru import logger

MEDIA_SOURCE = "media.vietlott.vn"
XSKT_SOURCE = "xskt.com.vn"
TIMEOUT_SECONDS = 15

MEDIA_URL = "https://media.vietlott.vn/vlp-results/draws/results/{name}.json"
MEDIA_FEEDS = {
    "power655": "power655",
    "power645": "mega645",
    "power535": "lotto535",
    "3d": "max3d",
    "3d_pro": "max3dpro",
}

XSKT_URL = "https://xskt.com.vn/{slug}/{days}-ngay"
XSKT_SLUGS = {
    "power655": "xspower",
    "power645": "xsmega645",
    "power535": "xslotto-5-35",
    "3d": "xsmax3d",
    "3d_pro": "xsmax3dpro",
}
XSKT_DAY_RANGES = (30, 200)

JACKPOT_NAMES = {
    "power655": ["Jackpot 1", "Jackpot 2"],
    "power645": ["Jackpot"],
    "power535": ["Giải Độc Đắc"],
    "3d": [],
    "3d_pro": [],
}

# Tier names after the jackpots, spelled and ordered like the existing data files.
# Max 3D lists its four basic tiers first, then the seven Max 3D+ tiers.
TIER_NAMES = {
    "power655": ["Giải Nhất", "Giải Nhì", "Giải Ba"],
    "power645": ["Giải Nhất", "Giải Nhì", "Giải Ba"],
    "power535": ["Giải Nhất", "Giải Nhì", "Giải Ba", "Giải Tư", "Giải Năm", "Giải Khuyến Khích"],
    "3d": ["Giải Đặc biệt", "Giải Nhất", "Giải Nhì", "Giải Ba"]
    + ["Giải Đặc biệt", "Giải Nhất", "Giải Nhì", "Giải Ba", "Giải tư", "Giải năm", "Giải sáu"],
    "3d_pro": ["Giải Đặc biệt", "Giải phụ Đặc biệt", "Giải Nhất", "Giải Nhì", "Giải Ba"]
    + ["Giải tư", "Giải năm", "Giải sáu"],
}
MAX3D_BASIC_TIERS = 4

XSKT_LABELS = {
    "power655": ["J.pot", "Jpot2", "G.1", "G.2", "G.3"],
    "power645": ["J.pot", "G.1", "G.2", "G.3"],
    "power535": ["J.pot", "G.1", "G.2", "G.3", "G.4", "G.5", "KK"],
}

UNITS = {"k": 1_000, "tr": 1_000_000, "tỷ": 1_000_000_000}


def draw_signature(product: str, result: Any) -> List[str]:
    """Return the numbers that identify a draw: sorted main numbers then the special one, or the Max 3D top prize."""
    if isinstance(result, dict):
        return sorted(str(n) for n in result["Giải Đặc biệt"])
    numbers = [int(n) for n in result]
    split = 5 if product == "power535" else 6
    return [str(n) for n in sorted(numbers[:split]) + numbers[split:]]


def _build_prizes(names: List[str], winners: List[int], values: List[int]) -> List[Dict[str, str]]:
    if not len(names) == len(winners) == len(values):
        raise ValueError(f"expected {len(names)} tiers, got {len(winners)} counts and {len(values)} values")
    # The lowest tier always has winners, so zero means the counts are not published yet.
    if winners[-1] <= 0 or min(winners) < 0 or min(values) <= 0:
        raise ValueError("winner counts or prize values are not published yet")
    return [
        {"prize_name": n, "winners_count": f"{w:,}".replace(",", "."), "prize_value": f"{v:,}".replace(",", ".")}
        for n, w, v in zip(names, winners, values)
    ]


def parse_media_feed(product: str, raw: str) -> Dict[str, Any]:
    """Parse an official feed into {"id", "signature", "prizes"}."""
    feed = json.loads(raw.lstrip("\ufeff"))
    if not isinstance(feed, dict):
        raise ValueError(f"feed is not a JSON object: {type(feed).__name__}")
    jackpot_winners = feed.get("slgj", [])
    if not isinstance(jackpot_winners, list):
        jackpot_winners = [jackpot_winners]
    jackpot_values = {
        "power655": lambda: [feed["gtks1"], feed["gtks2"]],
        "power645": lambda: [feed["gtks"]],
        "power535": lambda: [feed["gtks"]],
    }.get(product, list)()

    if not len(feed["giai"]) == len(feed["slg"]) == len(feed["gt"]):
        raise ValueError("feed tier lists have different lengths")
    tiers = {name.casefold(): (w, v) for name, w, v in zip(feed["giai"], feed["slg"], feed["gt"])}
    names = TIER_NAMES[product]
    keys = [f"{name} (Max 3D+)" if product == "3d" and i >= MAX3D_BASIC_TIERS else name for i, name in enumerate(names)]
    rows = [tiers[key.casefold()] for key in keys]

    numbers = feed["kq"]
    return {
        "id": str(feed["live_ky"]).zfill(5),
        "signature": draw_signature(
            product, {"Giải Đặc biệt": numbers["giai1"]} if isinstance(numbers, dict) else numbers
        ),
        "prizes": _build_prizes(
            JACKPOT_NAMES[product] + names,
            [int(w) for w in jackpot_winners] + [int(w) for w, _ in rows],
            [int(v) for v in jackpot_values] + [int(v) for _, v in rows],
        ),
    }


def _parse_count(text: str) -> int:
    digits = text.strip().replace(",", "").replace(".", "")
    if not digits.isdigit():
        raise ValueError(f"not a number: {text!r}")
    return int(digits)


def _parse_short_value(text: str) -> int:
    """Parse '350K', '40tr' or '1 tỷ' into VND."""
    match = re.search(r"(\d+)\s*(k|tr|tỷ)\b", text.casefold())
    if not match:
        raise ValueError(f"not a prize value: {text!r}")
    return int(match.group(1)) * UNITS[match.group(2)]


def _parse_xskt_numbers_box(product: str, box: Tag) -> Dict[str, Any]:
    numbers = [n for cell in box.select("td.megaresult") for n in re.findall(r"\d+", cell.get_text(" "))]
    rows = [[td.get_text(" ", strip=True) for td in tr.find_all("td")] for tr in box.select("table.trunggiai tr")]
    rows = [row for row in rows if len(row) == 4]
    labels = [row[0] for row in rows]
    if labels != XSKT_LABELS[product]:
        raise ValueError(f"unexpected tiers {labels}")
    return {
        "signature": draw_signature(product, numbers),
        "prizes": _build_prizes(
            JACKPOT_NAMES[product] + TIER_NAMES[product],
            [_parse_count(row[2]) for row in rows],
            [_parse_count(row[3]) for row in rows],
        ),
    }


def _parse_xskt_max3d_box(product: str, box: Tag) -> Dict[str, Any]:
    table = box.select_one("table.max3d")
    special = table.select_one("b.red")
    rows = [tr.select("td.name") for tr in table.find_all("tr")]
    rows = [cells for cells in rows if cells]
    if product == "3d":
        cells = [row[0] for row in rows if len(row) == 2] + [row[-1] for row in rows]
        value_cells = cells
    else:
        cells = [row[1] for row in rows]
        value_cells = [row[0] for row in rows]
    return {
        "signature": sorted(special.get_text(" ").split()),
        "prizes": _build_prizes(
            TIER_NAMES[product],
            [_parse_count(cell.find("em").get_text()) for cell in cells],
            [_parse_short_value(cell.get_text(" ")) for cell in value_cells],
        ),
    }


def parse_xskt_page(product: str, html_text: str) -> Dict[str, Dict[str, Any]]:
    """Parse an xskt.com.vn page into {draw_id: {"signature", "prizes"}}, skipping other products' boxes."""
    parse_box = _parse_xskt_max3d_box if product in ("3d", "3d_pro") else _parse_xskt_numbers_box
    path = re.compile(r"^/xslotto-(13h|21h|5-35)/" if product == "power535" else rf"^/{XSKT_SLUGS[product]}/")
    draws = {}
    for box in BeautifulSoup(html_text, "lxml").select("div.box-ketqua"):
        link = box.select_one(".kmt a")
        draw_id = re.search(r"#(\d+)", link.get_text()) if link and path.match(link.get("href", "")) else None
        if not draw_id:
            continue
        try:
            draws[draw_id.group(1).zfill(5)] = parse_box(product, box)
        except (ValueError, AttributeError, IndexError) as e:
            logger.warning(f"{XSKT_SOURCE}: skipped product={product} id={draw_id.group(1)}: {e}")
    return draws


def _get(url: str) -> Optional[str]:
    try:
        res = requests.get(url, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as e:
        logger.error(f"Error fetching {url}: {e}")
        return None
    if res.status_code != 200:
        logger.warning(f"Fetch failed {url} status={res.status_code}")
        return None
    return res.content.decode("utf-8", errors="replace")


def _matches(product: str, draw: Dict[str, Any], found: Dict[str, Any], source: str) -> bool:
    if draw_signature(product, draw["result"]) == found["signature"]:
        return True
    logger.warning(f"{source}: numbers differ from data/ for product={product} id={draw['id']}, ignored")
    return False


def fetch_media_prizes(product: str, draws: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, str]]]:
    """Return {draw_id: prizes} for the latest draw, if it is one of ``draws``."""
    raw = _get(MEDIA_URL.format(name=MEDIA_FEEDS[product]))
    if raw is None:
        return {}
    try:
        latest = parse_media_feed(product, raw)
    except (ValueError, KeyError, TypeError) as e:
        logger.warning(f"{MEDIA_SOURCE}: no usable prize table for product={product}: {e}")
        return {}
    return {
        d["id"]: latest["prizes"]
        for d in draws
        if d["id"] == latest["id"] and _matches(product, d, latest, MEDIA_SOURCE)
    }


def fetch_xskt_prizes(product: str, draws: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, str]]]:
    """Return {draw_id: prizes} for the ``draws`` listed on xskt.com.vn, reading the longer list only if needed."""
    found: Dict[str, List[Dict[str, str]]] = {}
    for days in XSKT_DAY_RANGES:
        remaining = [d for d in draws if d["id"] not in found]
        if not remaining:
            break
        html_text = _get(XSKT_URL.format(slug=XSKT_SLUGS[product], days=days))
        if html_text is None:
            break
        listed = parse_xskt_page(product, html_text)
        if not listed:
            logger.warning(f"{XSKT_SOURCE}: no prize table on the {days}-day page for product={product}")
            break
        for d in remaining:
            if d["id"] in listed and _matches(product, d, listed[d["id"]], XSKT_SOURCE):
                found[d["id"]] = listed[d["id"]]["prizes"]
    return found

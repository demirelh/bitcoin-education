"""Fetches the market ticker of the ALMANYA24 site into ``<data>/markets.json``.

Run every few minutes (cron). Visitors' browsers read the file from almanya24.de
itself, so no third party sees them. A failed fetch keeps the previous file.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

if __package__:
    from .paths import data_root
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from paths import data_root

TRUNCGIL = "https://finans.truncgil.com/v4/today.json"
BINANCE = "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCEUR"
#: Gold is quoted in TRY with its euro equivalent alongside.
WITH_EURO = {"ALTIN", "ÇEYREK"}
#: (label, Truncgil key, decimals)
TRUNCGIL_ITEMS = (
    ("DOLAR", "USD", 2),
    ("EURO", "EUR", 2),
    ("STERLİN", "GBP", 2),
    ("ALTIN", "GRA", 0),
    ("ÇEYREK", "CEYREKALTIN", 0),
    ("GÜMÜŞ", "GUMUS", 2),
    ("BIST", "XU100", 0),
)


def _get(url: str, attempts: int = 3) -> dict:
    # Truncgil drops a connection now and then; one dropped request must not cost a cycle.
    request = urllib.request.Request(url, headers={"User-Agent": "almanya24-ticker/1.0"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)
        except Exception:
            if attempt == attempts:
                raise
            time.sleep(3 * attempt)
    raise AssertionError("unreachable")


def collect(previous: dict | None = None) -> dict:
    fresh: dict[str, dict] = {}
    try:
        rates = _get(TRUNCGIL)
        for label, key, decimals in TRUNCGIL_ITEMS:
            entry = rates.get(key) or {}
            value = float(entry.get("Selling") or 0)
            if value > 0:
                fresh[label] = {
                    "label": label,
                    "value": value,
                    "change": float(entry.get("Change") or 0),
                    "decimals": decimals,
                }
        euro = float((rates.get("EUR") or {}).get("Selling") or 0)
        if euro > 0:
            for label in WITH_EURO & fresh.keys():
                fresh[label]["eur"] = round(fresh[label]["value"] / euro, 2)
    except Exception as exc:  # noqa: BLE001 - Bitcoin is still worth updating
        print(f"{_now()} truncgil failed: {exc}", file=sys.stderr)
    try:
        btc = _get(BINANCE)
        fresh["BITCOIN"] = {
            "label": "BITCOIN",
            "value": float(btc["lastPrice"]),
            "change": round(float(btc["priceChangePercent"]), 2),
            "decimals": 0,
            "unit": "€",
        }
    except Exception as exc:  # noqa: BLE001 - the other quotes are still worth showing
        print(f"{_now()} binance failed: {exc}", file=sys.stderr)
    if not fresh:
        raise RuntimeError("no source answered")
    # A source that failed this round keeps its last known quote rather than vanishing.
    old = {item["label"]: item for item in (previous or {}).get("items", [])}
    order = [label for label, _key, _decimals in TRUNCGIL_ITEMS] + ["BITCOIN"]
    items = [fresh.get(label) or old[label] for label in order if label in fresh or label in old]
    return {
        "updated_at": _now(),
        "source": "Truncgil Finans, Binance",
        "items": items,
    }


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def main() -> int:
    target = data_root() / "markets.json"
    try:
        previous = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    try:
        payload = collect(previous)
    except Exception as exc:  # noqa: BLE001
        print(f"{_now()} markets not updated: {exc}", file=sys.stderr)
        return 1
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".markets-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

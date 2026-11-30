"""Fetches the market ticker of the ALMANYA24 site into ``<data>/markets.json``.

Run every few minutes (cron). Visitors' browsers read the file from almanya24.de
itself, so no third party sees them. A failed fetch keeps the previous file.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

if __package__:
    from .paths import data_root
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from paths import data_root

TRUNCGIL = "https://finans.truncgil.com/v4/today.json"
BINANCE = "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCTRY"
#: (label, Truncgil key, decimals)
TRUNCGIL_ITEMS = (
    ("DOLAR", "USD", 2),
    ("EURO", "EUR", 2),
    ("STERLİN", "GBP", 2),
    ("ALTIN", "GRA", 0),
    ("GÜMÜŞ", "GUMUS", 2),
    ("BIST", "XU100", 0),
)


def _get(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "almanya24-ticker/1.0"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def collect() -> dict:
    items = []
    rates = _get(TRUNCGIL)
    for label, key, decimals in TRUNCGIL_ITEMS:
        entry = rates.get(key) or {}
        value = float(entry.get("Selling") or 0)
        if value > 0:
            items.append(
                {
                    "label": label,
                    "value": value,
                    "change": float(entry.get("Change") or 0),
                    "decimals": decimals,
                }
            )
    try:
        btc = _get(BINANCE)
        items.append(
            {
                "label": "BITCOIN",
                "value": float(btc["lastPrice"]),
                "change": round(float(btc["priceChangePercent"]), 2),
                "decimals": 0,
            }
        )
    except Exception as exc:  # noqa: BLE001 - the other quotes are still worth showing
        print(f"bitcoin skipped: {exc}", file=sys.stderr)
    if not items:
        raise RuntimeError("no quotes")
    return {
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": "Truncgil Finans, Binance",
        "items": items,
    }


def main() -> int:
    target = data_root() / "markets.json"
    try:
        payload = collect()
    except Exception as exc:  # noqa: BLE001
        print(f"markets not updated: {exc}", file=sys.stderr)
        return 1
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".markets-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

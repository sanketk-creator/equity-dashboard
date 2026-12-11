"""
Kite-vs-stored-bars parity: the cutover gate.

Before DATA_PROVIDER flips to kite, Kite's daily bars must reproduce the bars
the three books were built on (Dhan, in equity.db and strategies.db).
Otherwise ATR, the 200-day average, the scores and the ranks would move on
switch day. This compares, over the last N stored sessions:

  * every Strategy 1 constituent + holding, against equity.db
  * every Strategies 2 & 3 universe stock + holding, against strategies.db
  * NIFTY 50 (S1 benchmark) and the 9 S2/S3 indices

Per series: sessions compared, price mismatches (any of o/h/l/c off by more
than PRICE_TOL rupees), the worst close difference, and the Kite/stored
VOLUME ratio. The volume ratio is reported separately because Dhan's daily
volume is NOT back-adjusted for splits (the app scales volume_adj itself on a
corporate action) while Kite's may be — a ratio away from 1 before an ex-date
means applying the app's factor on top of Kite would double-adjust.

Read-only: nothing is written to either database. Uses its OWN Kite client,
so it runs while the strategies are still on Dhan.
"""
from __future__ import annotations

import logging
import statistics
import time
from datetime import datetime

from .. import config

log = logging.getLogger("equity.kite.parity")

PRICE_TOL = 0.011          # rupees; NSE prices are in 0.05/0.01 ticks


def compare_series(kite: list[dict], stored: list[dict], sessions: int) -> dict:
    """Pure comparison on the dates both sides have (newest `sessions`)."""
    k = {b["date"]: b for b in kite}
    s = {b["date"]: b for b in stored}
    dates = sorted(set(s) | set(k))[-sessions:]
    common = [d for d in dates if d in k and d in s]
    out = {"compared": len(common),
           "missing_in_kite": [d for d in dates if d in s and d not in k],
           "missing_in_store": [d for d in dates if d in k and d not in s],
           "price_mismatch_dates": [], "max_close_diff": 0.0, "max_price_diff": 0.0,
           "vol_ratio_median": None, "vol_ratio_min": None, "vol_ratio_max": None}
    ratios = []
    for d in common:
        kb, sb = k[d], s[d]
        diffs = [abs(float(kb[f]) - float(sb[f])) for f in ("o", "h", "l", "c")]
        out["max_price_diff"] = max(out["max_price_diff"], max(diffs))
        out["max_close_diff"] = max(out["max_close_diff"], diffs[3])
        if max(diffs) > PRICE_TOL:
            out["price_mismatch_dates"].append(
                {"date": d, "kite": [kb["o"], kb["h"], kb["l"], kb["c"]],
                 "stored": [sb["o"], sb["h"], sb["l"], sb["c"]]})
        sv, kv = float(sb.get("volume") or 0), float(kb.get("volume") or 0)
        if sv > 0:
            ratios.append(kv / sv)
    if ratios:
        out["vol_ratio_median"] = round(statistics.median(ratios), 6)
        out["vol_ratio_min"] = round(min(ratios), 6)
        out["vol_ratio_max"] = round(max(ratios), 6)
    out["max_close_diff"] = round(out["max_close_diff"], 4)
    out["max_price_diff"] = round(out["max_price_diff"], 4)
    return out


def summarise(rows: dict[str, dict]) -> dict:
    vals = list(rows.values())
    ok = [r for r in vals if "error" not in r]
    pm = sorted((n for n, r in rows.items() if r.get("price_mismatch_dates")),
                key=lambda n: -rows[n]["max_price_diff"])
    vm = sorted(n for n, r in rows.items()
                if r.get("vol_ratio_min") is not None
                and (abs(r["vol_ratio_min"] - 1) > 0.001 or abs(r["vol_ratio_max"] - 1) > 0.001))
    gaps = sorted(n for n, r in rows.items() if r.get("missing_in_kite"))
    return {"series": len(vals), "errors": sorted(n for n, r in rows.items() if "error" in r),
            "sessions_compared": sum(r["compared"] for r in ok),
            "price_mismatch_series": pm, "price_mismatch_count": len(pm),
            "volume_mismatch_series": vm, "volume_mismatch_count": len(vm),
            "missing_in_kite_series": gaps,
            "all_prices_match": not pm and not gaps and not any("error" in r for r in vals)}


async def run(rest, jobs: list[dict], sessions: int, progress: dict) -> dict:
    """jobs: [{name, token, stored: {db_label: [bars]}}]. One Kite fetch per
    series, compared against every store that holds it."""
    rows: dict[str, dict] = {}
    kite_bars: dict[str, list] = {}
    progress.update(total=len(jobs), done=0)
    for j in jobs:
        try:
            kb = await rest.daily_history(j["token"], sessions + 20)
            kite_bars[j["name"]] = [[b["date"], b["o"], b["h"], b["l"], b["c"], b["volume"]]
                                    for b in kb[-sessions:]]
            for label, stored in j["stored"].items():
                rows[f"{label}:{j['name']}"] = compare_series(kb, stored, sessions)
        except Exception as exc:  # noqa: BLE001
            for label in j["stored"]:
                rows[f"{label}:{j['name']}"] = {"error": f"{type(exc).__name__}: {exc}"}
        progress["done"] += 1
    return {"rows": rows, "kite_bars": kite_bars, "summary": summarise(rows),
            "finished_at": datetime.now(config.IST).isoformat(timespec="seconds"),
            "elapsed_s": None, "_t": time.time()}

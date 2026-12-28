"""'Possible offers': what you could post from your inventory that similar traders already got filled.

A recorded fill says: the poster gave G and received W. If you hold W you can post the same ad
from the other side (you give W, you get G) - an exact replay. If you don't, any of your items
(or a pair) worth about the same as W is a 'similar' offer for the same G.
"""
from __future__ import annotations

import statistics
from collections import Counter
from datetime import datetime, timezone
from itertools import combinations

from blox_trade_finder.core.fills import FillLedger
from blox_trade_finder.models import Listing

SITE_NAMES = {"gamersberg": "Gamersberg", "bloxfruitsvalues": "bloxfruitsvalues.com"}
WEIGHT = {"completed": 1.0, "gone": 0.5}


def _fmt(items: list[list]) -> str:
    return ", ".join(f"{n} x{q}" if q > 1 else n for n, q in items)


def _tier(score: float) -> str:
    return "High" if score >= 3 else "Medium" if score >= 1.5 else "Low"


def item_values(listings: list[Listing], basis: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for l in listings:
        for i in (*l.give, *l.want):
            v = i.value(basis)
            if v > 0:
                out[i.name.lower()] = v
    return out


def possible_offers(
    ledger: FillLedger, inv_counts: Counter, listings: list[Listing] | None = None, *,
    basis: str = "bloxfruitsvalues", max_days: float = 14, fair_band: float = 0.07, min_fills: int = 1,
    max_overpay: float = 0.10, limit: int = 100, now: datetime | None = None,
) -> list[dict]:
    """Rows sorted by how likely they are to fill. `max_overpay`: hide offers where you'd give
    more than that fraction above what you get (they'd fill, but you'd be giving value away)."""
    now = now or datetime.now(timezone.utc)
    vals = item_values(listings or [], basis)
    agg: dict[tuple, dict] = {}

    def add(kind, give, get, f, ratio, profit, key_extra=""):
        k = (kind, tuple(map(tuple, give)), tuple(map(tuple, get)))
        a = agg.setdefault(k, {"kind": kind, "give": give, "get": get, "score": 0.0, "n": 0, "conf": 0,
                               "ratios": [], "profits": [], "last": None, "sites": set(), "url": None, "gv": 0, "wv": 0})
        a["score"] += WEIGHT[f["how"]]
        a["n"] += 1
        a["conf"] += f["how"] == "completed"
        a["ratios"].append(ratio)
        a["profits"].append(profit)
        at = datetime.fromisoformat(f["at"])
        if a["last"] is None or at > a["last"]:
            a["last"], a["url"] = at, f.get("url")
        a["sites"].add(SITE_NAMES.get(f.get("src"), f.get("src") or "?"))
        a["gv"], a["wv"] = f.get("gv", 0), f.get("wv", 0)

    mine = [(n, q) for n, q in inv_counts.items() if q > 0]
    for f in ledger.fills.values():
        age = (now - datetime.fromisoformat(f["at"])).total_seconds() / 86400
        if age > max_days:
            continue
        need = Counter({n.lower(): q for n, q in f["wanted"]})
        gv, wv = f.get("gv", 0), f.get("wv", 0)       # poster's give value / want value
        ratio = gv / wv if wv else 0.0                # what you get / what you give
        if not wv or not gv:
            continue
        if all(inv_counts[n] >= q for n, q in need.items()):
            add("Exact replay", [[n, q] for n, q in f["wanted"]], f["gave"], f, ratio, gv - wv)
            continue
        # similar: one inventory item (or a pair) worth ~ the same as what the filled ad asked for
        for r in (1, 2):
            for combo in combinations(mine, r):
                v = sum(vals.get(n, 0) for n, _ in combo)
                if v and abs(v - wv) / wv <= fair_band:
                    give = [[n, 1] for n, _ in combo]
                    add("Similar value", give, f["gave"], f, gv / v, gv - v)

    rows = []
    for a in agg.values():
        if a["n"] < min_fills:
            continue
        ratio = statistics.median(a["ratios"])
        if ratio < 1 - max_overpay:
            continue
        ago = (now - a["last"]).total_seconds() / 3600
        rows.append({
            "Likelihood": _tier(a["score"]), "Type": a["kind"],
            "You give": _fmt(a["give"]), "You get": _fmt(a["get"]),
            "Profit": int(statistics.median(a["profits"])),
            "Similar ads filled": a["n"], "Confirmed": a["conf"],
            "Last filled": f"{ago:.0f}h ago" if ago >= 1 else "<1h ago",
            "Website": ", ".join(sorted(a["sites"])), "Link": a["url"] or "",
            "_score": a["score"] + (0.5 if a["kind"] == "Exact replay" else 0),
        })
    rows.sort(key=lambda r: (r["_score"], r["Profit"]), reverse=True)
    from blox_trade_finder.ui.table import format_value
    for r in rows:
        del r["_score"]
        r["Profit"] = format_value(r["Profit"])   # 120.00M, 4.20B, 350.0K
    return rows[:limit]

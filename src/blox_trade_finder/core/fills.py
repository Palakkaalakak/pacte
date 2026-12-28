"""Ledger of trade ads that appear to have been FILLED, learned from the feeds over time.

Neither site publishes a history of completed trades, so we infer it while scanning:
  * "completed" - Gamersberg flags an ad `completed` once someone accepts it (strong evidence).
  * "gone"      - an ad that was live, is newer than the oldest ad in the feed window we can
                  see now (so it should still be visible), has hours left before it expires,
                  and has vanished: it was accepted or taken down (weaker evidence).
Each fill is stored from the POSTER's side (gave / wanted) with values at the time. The
ledger lives in .cache/fills_ledger.json and grows with every scan.
"""
from __future__ import annotations

import json
import logging
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from blox_trade_finder.cache import CACHE_DIR
from blox_trade_finder.models import Listing

logger = logging.getLogger(__name__)

LEDGER_PATH = CACHE_DIR / "fills_ledger.json"
MIN_FEED_FOR_GONE = 20            # don't infer disappearances from a tiny/failed fetch
GONE_MIN_REMAINING = timedelta(hours=1)
KEEP_FILLS_DAYS = 30
MAX_FILLS = 20000


def _pack(items) -> list[list]:
    c = Counter(i.name for i in items)
    return [[n, q] for n, q in sorted(c.items())]


class FillLedger:
    def __init__(self, path: Path = LEDGER_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.live: dict[str, dict] = {}
        self.fills: dict[str, dict] = {}
        if path.exists():
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                self.live, self.fills = d.get("live", {}), d.get("fills", {})
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("fills ledger unreadable (%s) - starting empty", exc)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"live": self.live, "fills": self.fills}), encoding="utf-8")
        tmp.replace(self.path)

    def update(self, listings: list[Listing], completed: list[dict] | None = None,
               basis: str = "bloxfruitsvalues", now: datetime | None = None,
               track_gone: set[str] | None = None) -> int:
        """Fold one scan in. `completed` = [{"source","id","give":[...],"want":[...]}] for ads a
        site itself marked completed. Returns how many new fills were recorded."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            new = 0
            seen: dict[str, set[str]] = {}
            horizon: dict[str, datetime] = {}
            for l in listings:
                key = f"{l.source}:{l.id}"
                seen.setdefault(l.source, set()).add(key)
                h = horizon.get(l.source)
                if h is None or l.created_at < h:
                    horizon[l.source] = l.created_at
                if key in self.fills:
                    continue
                rec = self.live.get(key)
                if rec is None:
                    rec = self.live[key] = {
                        "src": l.source, "url": l.url, "gave": _pack(l.give), "wanted": _pack(l.want),
                        "gv": sum(i.value(basis) for i in l.give), "wv": sum(i.value(basis) for i in l.want),
                        "created": l.created_at.isoformat(),
                        "exp": l.expires_at.isoformat() if l.expires_at else None,
                    }
                rec["last"] = now.isoformat()
            for c in completed or []:
                key = f"{c['source']}:{c['id']}"
                rec = self.live.pop(key, None)
                if rec is None:
                    rec = {k: c[k] for k in ("src", "url", "gave", "wanted", "gv", "wv") if k in c}
                if rec.get("gave") and rec.get("wanted") and key not in self.fills:
                    self.fills[key] = {**rec, "how": "completed", "at": now.isoformat()}
                    new += 1
            for key, rec in list(self.live.items()):
                src = rec["src"]
                if src not in seen or len(seen[src]) < MIN_FEED_FOR_GONE or (track_gone is not None and src not in track_gone):
                    continue
                exp = datetime.fromisoformat(rec["exp"]) if rec.get("exp") else None
                if exp and exp < now:
                    del self.live[key]  # expired normally, never filled
                elif key not in seen[src]:
                    created = datetime.fromisoformat(rec["created"])
                    if created >= horizon[src] and (exp is None or exp - now > GONE_MIN_REMAINING):
                        del self.live[key]
                        self.fills[key] = {**rec, "how": "gone", "at": now.isoformat()}
                        new += 1
            cutoff = (now - timedelta(days=KEEP_FILLS_DAYS)).isoformat()
            self.fills = {k: v for k, v in self.fills.items() if v["at"] >= cutoff}
            if len(self.fills) > MAX_FILLS:
                keep = sorted(self.fills.items(), key=lambda kv: kv[1]["at"], reverse=True)[:MAX_FILLS]
                self.fills = dict(keep)
            self.save()
            if new:
                logger.info("fills ledger: +%d fill(s), %d total", new, len(self.fills))
            return new

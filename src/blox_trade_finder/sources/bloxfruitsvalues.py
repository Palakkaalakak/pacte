from __future__ import annotations

import logging
import time
from typing import Callable

import httpx

from blox_trade_finder.core.reference import ADS_VALUES, ALIASES
from blox_trade_finder.http_client import RateLimiter, make_client, request_with_retry
from blox_trade_finder.sources.age import to_epoch
from blox_trade_finder.sources.base import TradeSource

logger = logging.getLogger(__name__)

BASE_URL = "https://bloxfruitsvalues.com"
REFERER = "https://bloxfruitsvalues.com/trades"
GAME_TYPE = "bloxfruits"
# Site v2 (Dec 2026): the v1 /api/v1/tradeads feed is gone. The only unauthenticated listing
# endpoint is the newest page (max 50 ads); cursor pagination and server-side item filters are
# behind the site's browser check, so we fetch the newest page and filter client-side.
LISTINGS_PATH = f"/api/v2/games/{GAME_TYPE}/listings"
V2_MAX_LIMIT = 50

TTL_SECONDS = 0  # a manual scan reads a single fresh public page
MAX_WORKERS = 5  # legacy constructor default; the feed no longer needs per-item workers

# The inventory uses Gamersberg names. A permanent Magnet is named separately there.
_BFV_TO_INVENTORY = {name: original.title() for original, name in ALIASES.items()}
_BFV_TO_INVENTORY.update({"eagle glacier": "Glacier Eagle", "eagle matrix": "Matrix Eagle",
                          "eagle requiem": "Requiem Eagle", "vibe (frame break)": "Vibes (Frame Break)"})
_PERMANENT_NAMES = {"magnet": "Magnet"}


def _match_name(name: str) -> str:
    """Same comparison key for a BFV line and an inventory name, retaining the variant."""
    name = name.strip().lower()
    if name.startswith("permanent "):
        base = name.removeprefix("permanent ")
        return f"permanent {ALIASES.get(base, base)}"
    return ALIASES.get(name, name)


def _num(x) -> int:
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return 0


def _adapt_item(it: dict) -> dict:
    """v2 listing line item -> the v1 trade-ad item shape the normalizer understands."""
    mid = _num(it.get("mid"))
    if mid > 0 and it.get("name"):
        perm = str(it.get("valueKey") or "").lower().startswith("permanent")
        ADS_VALUES[("permanent " if perm else "") + it["name"].strip().lower()] = mid
    meta = {"regValue": mid, "value": mid, "regDemand": it.get("demand") or 0, "regTrend": "unknown"}
    name = (it.get("name") or "Unknown Item").strip()
    permanent = str(it.get("valueKey") or "").lower().startswith("permanent")
    if permanent:
        meta.update(__fruitType="permanent", permValue=mid, permDemand=meta["regDemand"])
    key = name.lower()
    name = (_PERMANENT_NAMES.get(key) if permanent else None) or _BFV_TO_INVENTORY.get(key, name)
    return {
        "name": name,
        "count": it.get("quantity") or 1,
        "itemId": it.get("entityId"),
        "image": it.get("image"),
        "metadata": meta,
    }


def adapt_listing(l: dict) -> dict:
    """One v2 listing -> the v1 raw trade-ad dict (offered_items / requested_items / status ...)."""
    poster = l.get("poster") or {}
    open_ad = l.get("state", "live") == "live" and not l.get("held") and not l.get("full") and l.get("openToOffers", True)
    return {
        "id": l.get("id"),
        "status": "active" if open_ad else "inactive",
        "fixed_terms": not (l.get("options") or l.get("constraints")) and all(
            item.get("entityId") and not item.get("amount")
            for side in ("gives", "wants") for item in l.get(side) or []
        ),
        "created_at": l.get("listedAt") or l.get("postedAt"),
        "expires_at": l.get("expiresAt"),
        "user_username": poster.get("handle") or poster.get("name"),
        "offered_items": [_adapt_item(i) for i in l.get("gives") or []],
        "requested_items": [_adapt_item(i) for i in l.get("wants") or []],
    }


class BloxFruitsValuesSource(TradeSource):
    id = "bloxfruitsvalues"
    ttl_seconds = TTL_SECONDS

    def __init__(self, request_interval: float = 1.0, max_workers: int = MAX_WORKERS) -> None:
        # max_workers is accepted for callers from before the switch to a shared feed.
        self._client = make_client(BASE_URL, REFERER)
        self._client.headers.pop("origin", None)
        # Own rate limiter — independent of Gamersberg's, so scanning both
        # sites concurrently doesn't cross-throttle two unrelated hosts.
        self._rate_limiter = RateLimiter(request_interval)
        # Fast (live) mode: a flaky request is retried quickly and then skipped — the next scan
        # is seconds away, so it isn't worth waiting 1s+2s+4s for one failing item.
        self._retry = {"max_retries": 2, "backoff_base": 0.25} if request_interval < 1.0 else {}

    def close(self) -> None:
        self._client.close()

    def fetch_listings_raw(
        self,
        *,
        item_names: list[str] | None = None,
        fresh: bool = False,
        on_item_done: Callable[[str], None] | None = None,
        max_pages: int | None = None,
        max_age_minutes: float | None = None,
    ) -> list[dict]:
        """Fetch the anonymous newest page once, then filter locally by inventory.

        The public feed always returns a single page, regardless of max_pages.
        on_item_done reports local filtering progress in inventory order.
        """
        if not item_names:
            return []
        ads = self.fetch_public_raw()

        cutoff = time.time() - max_age_minutes * 60 if max_age_minutes else None
        by_want: dict[str, list[dict]] = {}
        for ad in ads:
            epoch = to_epoch(ad.get("created_at"))
            if cutoff is not None and epoch is not None and epoch < cutoff:
                continue
            for item in ad["requested_items"]:
                name = item["name"]
                if item["metadata"].get("__fruitType") == "permanent" and not name.lower().startswith("permanent "):
                    name = f"Permanent {name}"
                by_want.setdefault(_match_name(name), []).append(ad)

        by_id: dict[str, dict] = {}
        for name in item_names:
            for ad in by_want.get(_match_name(name), []):
                by_id.setdefault(ad["id"], ad)
            if on_item_done is not None:
                on_item_done(name)
        logger.info("bloxfruitsvalues: %d inventory candidates from %d public ads", len(by_id), len(ads))
        return list(by_id.values())

    def fetch_public_raw(self) -> list[dict]:
        """Read the whole public page; other sources remain usable on BFV failure."""
        try:
            return self._fetch_newest(**self._retry)
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            logger.warning("bloxfruitsvalues: public feed unavailable (%s)", exc)
            return []

    def _fetch_newest(self, timeout: float | None = None, **kw) -> list[dict]:
        extra = {"timeout": timeout} if timeout is not None else {}
        resp = request_with_retry(
            self._client, "GET", LISTINGS_PATH,
            params={"sort": "newest", "limit": V2_MAX_LIMIT},
            rate_limiter=self._rate_limiter, **kw, **extra,
        )
        resp.raise_for_status()
        try:
            body = resp.json()
            listings = body["listings"]
            if not isinstance(listings, list):
                raise TypeError("expected a listings array")
            return [adapt_listing(ad) for ad in listings if ad.get("id")]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise httpx.DecodingError("Unexpected BFV listings response", request=resp.request) from exc

    def fetch_latest_raw(self, page_size: int = V2_MAX_LIMIT) -> list[dict]:
        """The site's newest-first feed. Live polling uses a short timeout and no retries."""
        return self._fetch_newest(timeout=4.0, max_retries=1, backoff_base=0.0)[:page_size]

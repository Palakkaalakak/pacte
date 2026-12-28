"""Shared scan pipeline used by the CLI, the Streamlit UI, and the watcher.

One entry point — run_scan() — fetches the selected sources concurrently,
normalizes their raw trades against the Gamersberg catalog, and matches them
against the user's inventory and goals.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from typing import Callable

from blox_trade_finder.core.matcher import find_matches
from blox_trade_finder.core.normalize import (
    build_listings,
    build_listings_bfv,
    check_inventory_names,
    inventory_counts,
    resolved_inventory_name,
)
from blox_trade_finder.core.overrides import apply_overrides
from blox_trade_finder.core.reference import apply_reference, get_reference
from blox_trade_finder.models import Goals, Inventory, Match
from blox_trade_finder.sources.bloxfruitsvalues import BloxFruitsValuesSource
from blox_trade_finder.sources.extra_sites import EXTRA_SITES, PERIPHERY_SITES
from blox_trade_finder.sources.gamersberg import GamersbergSource
from blox_trade_finder.store import TradeStore

logger = logging.getLogger(__name__)

BFV_STORE_MAX = 3000
VALID_SOURCES = ("gamersberg", "bloxfruitsvalues", *EXTRA_SITES)
DEFAULT_SOURCES = tuple(s for s in VALID_SOURCES if s not in PERIPHERY_SITES)  # periphery sites are opt-in

# Hard ceiling on how long we wait for either source's fetch thread. Every
# individual HTTP request already has its own timeout + bounded retries, but a
# stuck thread (pathological network on a hosted runtime, e.g. Streamlit
# Cloud) must never hang callers forever.
SOURCE_FETCH_TIMEOUT_SECONDS = 15 * 60


@dataclass
class ScanResult:
    matches: list[Match]
    name_warnings: list[str]
    gamersberg_raw_count: int = 0
    bfv_raw_count: int = 0
    listings_count: int = 0
    listings: list = field(default_factory=list)  # all normalized listings (used by chain search)


@dataclass
class ScanProgress:
    """Optional progress callbacks. All fire from worker threads — keep them
    cheap and exception-safe on the caller side."""
    on_phase: Callable[[str], None] | None = None
    on_bfv_item_done: Callable[[str, int, int], None] | None = None  # (name, done, total)
    on_gb_page_done: Callable[[int, int], None] | None = None  # (page, new_to_store)


def _phase(progress: ScanProgress | None, name: str) -> None:
    if progress and progress.on_phase:
        progress.on_phase(name)


def run_scan(
    inventory: Inventory,
    goals: Goals,
    *,
    sources: list[str] | None = None,
    deep: bool = True,
    fresh: bool = False,
    store: TradeStore | None = None,
    progress: ScanProgress | None = None,
    gb_max_pages: int | None = None,
    custom_values: dict | None = None,
    request_interval: float = 1.0,
    bfv_workers: int = 5,
    bfv_max_pages: int | None = None,
    bfv_store: dict | None = None,
    catalog_fresh: bool | None = None,
    bfv_latest: int | None = None,
    bfv_full_book: bool = False,
    extra_latest: bool = False,
    max_age_minutes: float | None = None,
    reference: str | None = None,
) -> ScanResult:
    """Fetch, normalize and match. `sources` defaults to all of VALID_SOURCES."""
    if sources is None:
        sources = list(DEFAULT_SOURCES)
    unknown = [s for s in sources if s not in VALID_SOURCES]
    if unknown:
        raise ValueError(f"Unknown source(s): {unknown}. Valid: {list(VALID_SOURCES)}")
    use_gb = "gamersberg" in sources
    use_bfv = "bloxfruitsvalues" in sources

    gamersberg = GamersbergSource(request_interval)
    bfv = BloxFruitsValuesSource(request_interval, bfv_workers)
    extras = {sid: EXTRA_SITES[sid](max(request_interval, 0.25)) for sid in sources if sid in EXTRA_SITES}
    try:
        item_names = [resolved_inventory_name(entry) for entry in inventory.items]

        def _fetch_gb() -> list[dict]:
            if not use_gb:
                return []
            if deep:
                gb_store = store if store is not None else TradeStore()
                return gamersberg.fetch_listings_raw(
                    fresh=fresh,
                    deep=True,
                    store=gb_store,
                    on_page_done=progress.on_gb_page_done if progress else None,
                    max_pages=gb_max_pages,
                    max_age_minutes=max_age_minutes,
                )
            return gamersberg.fetch_listings_raw(fresh=fresh)

        def _fetch_bfv() -> list[dict]:
            if use_bfv and (bfv_latest or bfv_full_book):
                # Live polling: one request for the site's newest ads (any item); the matcher
                # still only keeps trades YOU can make from your inventory.
                if bfv_full_book and not bfv_latest:
                    return bfv.fetch_public_raw()
                return bfv.fetch_latest_raw(bfv_latest) if bfv_latest else []
            if not (use_bfv and item_names):
                return []

            def _on_item_done(name: str, _count: list[int] = [0]) -> None:
                _count[0] += 1
                if progress and progress.on_bfv_item_done:
                    progress.on_bfv_item_done(name, _count[0], len(item_names))

            return bfv.fetch_listings_raw(
                item_names=item_names, fresh=fresh, on_item_done=_on_item_done, max_pages=bfv_max_pages, max_age_minutes=max_age_minutes,
            )

        # The two hosts are unrelated (each source has its own rate limiter),
        # so fetch them concurrently; the (fast, usually cached) Gamersberg
        # catalog fetch happens on the main thread meanwhile.
        # NOT a `with` block: exiting the context manager joins worker threads,
        # so a stuck fetch would hang there even after our timeout fired.
        # shutdown(wait=False) lets us abandon a wedged thread instead.
        executor = ThreadPoolExecutor(max_workers=2 + len(extras))
        try:
            f_gb = executor.submit(_fetch_gb)
            f_bfv = executor.submit(_fetch_bfv)
            f_extra = {sid: executor.submit(site.fetch_raw, extra_latest, max_age_minutes) for sid, site in extras.items()}

            _phase(progress, "catalog")
            # Catalog always comes from Gamersberg regardless of trade sources —
            # it's the item/value database both normalizers resolve against.
            catalog = gamersberg.fetch_catalog(fresh=fresh if catalog_fresh is None else catalog_fresh)
            name_warnings = check_inventory_names(inventory, catalog)

            try:
                gamersberg_raw = f_gb.result(timeout=SOURCE_FETCH_TIMEOUT_SECONDS)
                bfv_raw = f_bfv.result(timeout=SOURCE_FETCH_TIMEOUT_SECONDS)
            except FutureTimeoutError:
                f_gb.cancel()
                f_bfv.cancel()
                raise TimeoutError(
                    "Source fetch did not finish within "
                    f"{SOURCE_FETCH_TIMEOUT_SECONDS // 60} minutes — the trading "
                    "sites may be blocking this server or very slow right now."
                ) from None
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        if bfv_store is not None:
            # Incremental mode: newest-page fetches are merged into a persistent store so
            # older ads found by an earlier full fetch are kept (expired ones are skipped
            # later by the normalizer).
            for ad in bfv_raw:
                bfv_store[ad["id"]] = ad
            if len(bfv_store) > BFV_STORE_MAX:  # keep only the newest ads
                newest = sorted(bfv_store.values(), key=lambda a: a.get("created_at") or "", reverse=True)
                bfv_store.clear()
                bfv_store.update({a["id"]: a for a in newest[:BFV_STORE_MAX]})
            bfv_raw = list(bfv_store.values())

        _phase(progress, "matching")
        listings = build_listings(gamersberg_raw, catalog) + build_listings_bfv(bfv_raw, catalog)
        for sid, site in extras.items():
            # An extra site being down must never break the scan of the others.
            try:
                site_listings = site.build(f_extra[sid].result(timeout=SOURCE_FETCH_TIMEOUT_SECONDS), catalog)
                logger.info("%s: %d usable listings", sid, len(site_listings))
                listings += site_listings
            except Exception as exc:
                logger.warning("%s failed: %s: %s", sid, type(exc).__name__, exc)
        listings = apply_reference(listings, reference or get_reference())  # every item on the reference's scale
        listings = apply_overrides(listings, custom_values)  # user-forced values replace the sites'
        if (reference or get_reference()) == "bloxfruitsvalues":
            # One scale only: a trade with an item bloxfruitsvalues.com has no value for would be
            # priced half on another site's numbers (fake profit / fake 0 profit), so drop it.
            _n = len(listings)
            listings = [l for l in listings if all(i.values.get("bloxfruitsvalues", 0) > 0 for i in (*l.give, *l.want))]
            if _n != len(listings):
                logger.info("scan: dropped %d listing(s) with an item that has no bloxfruitsvalues.com value", _n - len(listings))
        _record_fills(listings, gamersberg_raw, catalog, full_feeds={"gamersberg"} | ({"bloxfruitsvalues"} if (bfv_latest or bfv_full_book) else set()))
        inv_counts = inventory_counts(inventory)
        matches = find_matches(listings, inv_counts, goals)
        logger.info(
            "scan: %d gamersberg raw, %d bfv raw, %d listings, %d matches",
            len(gamersberg_raw), len(bfv_raw), len(listings), len(matches),
        )
        return ScanResult(
            matches=matches,
            name_warnings=name_warnings,
            gamersberg_raw_count=len(gamersberg_raw),
            bfv_raw_count=len(bfv_raw),
            listings_count=len(listings),
            listings=listings,
        )
    finally:
        gamersberg.close()
        bfv.close()
        for site in extras.values():
            site.close()


def _record_fills(listings, gamersberg_raw, catalog, full_feeds=None) -> None:
    """Feed the fills ledger (what 'Possible offers' learns from). Never breaks a scan."""
    try:
        from blox_trade_finder.core.fills import FillLedger
        from blox_trade_finder.core.normalize import TRADING_URL_BASE
        basis = get_reference()
        known = {i.name.lower(): i.values.get("bloxfruitsvalues", 0) for l in listings for i in (*l.give, *l.want)}

        def _bfv(i) -> int:  # fills are priced on bloxfruitsvalues.com's scale, like everything else
            return known.get(i.name.lower(), 0)

        completed = []
        by_id = catalog.by_id
        for raw in gamersberg_raw:
            if not raw.get("completed"):
                continue
            give = [by_id[i] for i in raw.get("sentItems") or [] if i in by_id]
            want = [by_id[i] for i in raw.get("receivedItems") or [] if i in by_id]
            if give and want and all(_bfv(i) > 0 for i in (*give, *want)):
                from blox_trade_finder.core.fills import _pack
                completed.append({
                    "source": "gamersberg", "id": raw["id"], "src": "gamersberg",
                    "url": f"{TRADING_URL_BASE}/{raw['id']}",
                    "gave": _pack(give), "wanted": _pack(want),
                    "gv": sum(_bfv(i) for i in give), "wv": sum(_bfv(i) for i in want),
                })
        FillLedger().update(listings, completed, basis=basis, track_gone=full_feeds)
    except Exception as exc:  # pragma: no cover
        logger.warning("fills ledger update failed: %s: %s", type(exc).__name__, exc)

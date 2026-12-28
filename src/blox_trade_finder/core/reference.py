"""Reference values: which site's numbers every comparison is measured against.

The app can use bloxfruitsvalues.com (default) or Gamersberg as the reference. Gamersberg's catalog is
always fetched (it names every item), but when the reference is bloxfruitsvalues.com each item in
every scanned listing gets bloxfruitsvalues.com's value for it (`apply_reference`), so matching,
profit, chains, arbitrage, gaps and account value all speak the same scale.
"""
from __future__ import annotations

import html as _html
import json
import logging
import re
import threading
import time

import httpx

from blox_trade_finder.cache import CACHE_DIR
from blox_trade_finder.http_client import USER_AGENT
from blox_trade_finder.models import CatalogItem, Listing

logger = logging.getLogger(__name__)

BFV = "bloxfruitsvalues"
GB = "gamersberg"
REFERENCES = (BFV, GB)
DEFAULT_REFERENCE = BFV
REFERENCE_LABELS = {BFV: "bloxfruitsvalues.com", GB: "Gamersberg"}

# Gamersberg's base name -> bloxfruitsvalues.com's name, where the two spell an item differently.
ALIASES: dict[str, str] = {
    "doghouse frame break": "doghouse (frame break)",
    "ember dragon": "ember west dragon",
    "galaxy kitsune": "galaxy empyrean kitsune",
    "magnet fruit": "magnet",
    "meme fruit": "meme-meme",
    "parrot skin": "parrot",
    "eclipse chromatic": "eclipse",

}

_OLD_ALIASES = {"glacier eagle": "eagle glacier", "matrix eagle": "eagle matrix",
                "requiem eagle": "eagle requiem", "vibes (frame break)": "vibe (frame break)"}

_current = DEFAULT_REFERENCE

# bloxfruitsvalues.com's own value for each item as shown on its current trade ads (name lower ->
# value; "permanent x" for permanent forms). Fills the gaps in its value list (e.g. Moonstone Ice,
# Hellfire Gas), so every item stays on ONE scale: the site's.
ADS_VALUES: dict[str, int] = {}
# Every price seen is also saved with its date, so blocked pages and restarts don't lose it.
BOOK_PATH = CACHE_DIR / "bfv_values.json"
STARTER_PATH = CACHE_DIR.parent / "config" / "bfv_values.json"
OLD_PRICE_DAYS = 7      # older than this gets flagged in the app
_book_at: dict[str, float] = {}
_book = {"loaded": False, "saved": 0.0}
_book_lock = threading.RLock()


def load_bfv_book() -> None:
    """Load saved prices once per process: the app's own file plus the starter set shipped with it,
    newest price per item. Old prices are kept (see `bfv_price_age_days`), since a last known price
    beats none when the site is blocking us."""
    with _book_lock:
        if _book["loaded"]:
            return
        _book["loaded"] = True
        for path in (BOOK_PATH, STARTER_PATH):
            try:
                for name, (value, at) in json.loads(path.read_text(encoding="utf-8")).items():
                    if value > 0 and float(at) > _book_at.get(name, 0.0):
                        ADS_VALUES[name], _book_at[name] = int(value), float(at)
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                logger.warning("saved BFV prices unreadable (%s): %s", path.name, exc)


def bfv_price_age_days(name: str) -> float | None:
    """How old the saved price used for `name` is, in days (None = no saved price)."""
    load_bfv_book()
    key = _saved_key(name)
    return None if key is None else max(0.0, time.time() - _book_at.get(key, time.time())) / 86400


def record_bfv_values(values: dict[str, int], force_save: bool = False) -> None:
    """Remember bloxfruitsvalues.com prices ({name: value}); the newest one seen wins."""
    now = time.time()
    with _book_lock:
        load_bfv_book()
        for name, value in values.items():
            if value > 0:
                key = name.strip().lower()
                ADS_VALUES[key], _book_at[key] = int(value), now
        if not values or (not force_save and now - _book["saved"] < 15):
            return      # live polling: don't rewrite the file many times a second
        _book["saved"] = now
        try:
            BOOK_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = BOOK_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({n: [v, _book_at.get(n, now)] for n, v in ADS_VALUES.items()}), encoding="utf-8")
            tmp.replace(BOOK_PATH)
        except OSError as exc:
            logger.warning("could not save BFV prices: %s", exc)


def feed_params(limit: int = 50) -> dict:
    """Query for the public listings feed. Without `fresh` (which the site's own page sends too) its
    cache can repeat the same ads for minutes. Rounded to 15s so quick polling still uses the cache."""
    at = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() // 15 * 15))
    return {"sort": "newest", "limit": limit, "fresh": at}


def listing_values(listings: list[dict]) -> dict[str, int]:
    """{item name: value} from raw v2 listings."""
    out: dict[str, int] = {}
    for ad in listings:
        for it in (*(ad.get("gives") or []), *(ad.get("wants") or [])):
            try:
                mid = int(float(it.get("mid")))
            except (TypeError, ValueError):
                continue
            name = (it.get("name") or "").strip().lower()
            if mid > 0 and name:
                perm = str(it.get("valueKey") or "").lower().startswith("permanent")
                out[name if not perm or name.startswith("permanent ") else f"permanent {name}"] = mid
    return out


def collect_bfv_values(names: list[str], seconds: float = 90) -> list[str]:
    """Keep reading the live ads until every name has a price or time runs out; returns those without one."""
    table = dict(fetch_bfv_table())
    end = time.time() + seconds
    while True:
        missing = [n for n in names if bfv_value(n, table)[0] <= 0]
        if not missing or time.time() + 15 > end:
            return missing
        time.sleep(15)
        _seed_ads_values()


def import_bfv_page(page: str) -> int:
    """Load prices from a copy of the value-list page the user saved in their browser."""
    """Accepts a saved value list (embedded data and/or the cards on screen) or a single item page."""
    values = parse_bfv_cards(page)
    values.update(_table_values(parse_bfv_value_list(page)))
    if not values:
        item = parse_bfv_item_page(page)
        if item and item["name"]:
            values = _table_values({item["name"].lower(): item})
    record_bfv_values(values, force_save=True)
    return len(values)


def parse_bfv_cards(page: str) -> dict[str, int]:
    """Read the value cards as the browser drew them: a list saved with Ctrl+S after scrolling keeps
    cards that were loaded later and so are not in the page's embedded data."""
    out: dict[str, int] = {}
    body = re.sub(r"<(script|style)\b.*?</\1>", " ", page, flags=re.S | re.I)
    for card in re.split(r'data-slot="one-line-name"', body)[1:]:
        name = re.match(r'[^>]*?title="([^"]+)"', card)
        value = re.search(r'data-testid="list-reading"[^>]*?data-value="' + _NUM_RE + '"', card, re.I)
        if name and value and _parse_value(*value.groups()) > 0:
            out[_html.unescape(name.group(1)).strip().lower()] = _parse_value(*value.groups())
    return out


def bfv_item_url(name: str) -> str:
    base = re.sub(r"^permanent\s+", "", name.strip(), flags=re.I)
    return f"{BFV_URL}/items/{_slug(ALIASES.get(base.lower(), base))}"


def _words(name: str) -> tuple[str, ...]:
    return tuple(sorted(re.findall(r"[a-z0-9]+", name.lower())))


def _table_values(table: dict[str, dict]) -> dict[str, int]:
    out = {n: e["reg"] for n, e in table.items() if e["reg"] > 0}
    out.update({f"permanent {n}": e["perm"] for n, e in table.items() if e["perm"] > 0})
    return out


def get_reference() -> str:
    """The reference every comparison is measured against (process-wide; the app sets it)."""
    return _current


def set_reference(name: str) -> None:
    global _current
    if name not in REFERENCES:
        raise ValueError(f"reference must be one of {REFERENCES}, got {name!r}")
    _current = name


_TABLE_TTL = 600
_cache: dict = {"at": 0.0, "table": {}}
_table_lock = threading.Lock()
BFV_URL = "https://bloxfruitsvalues.com"


_NUM_RE = r"(\d[\d,]*(?:\.\d+)?)\s*([KMBTQ]?)\b"
_SUFFIX = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000, "T": 1_000_000_000_000, "Q": 10**15}


def _parse_value(num: str, suffix: str) -> int:
    try:
        return int(float(num.replace(",", "")) * _SUFFIX[suffix.upper()])
    except (ValueError, KeyError):
        return 0


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def parse_bfv_item_page(page: str) -> dict | None:
    """One bloxfruitsvalues.com item page (/bloxfruits/items/<slug>) -> {"name", "reg", "perm",
    "reg_demand", "perm_demand"}, or None if the page shows no value (a missing item or a
    browser-check page). "name" is the item the page itself says it is about (from its title),
    so callers can check they landed on the right item."""
    title_name, reg = "", 0
    m = re.search(r"<title[^>]*>\s*(.*?)\s+Value in Blox Fruits:\s*" + _NUM_RE, page, re.I | re.S)
    if m:
        title_name, reg = _html.unescape(m.group(1)).strip(), _parse_value(m.group(2), m.group(3))
    m = re.search(r"content=\"([^\"<>]{1,80}?) is worth\s+" + _NUM_RE + r"\s+in Blox Fruits", page, re.I)
    if m:
        title_name = title_name or _html.unescape(m.group(1)).strip()
        reg = reg or _parse_value(m.group(2), m.group(3))
    text = _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(
        r"<(script|style)\b.*?</\1>", " ", page, flags=re.S | re.I))))
    form = text[text.find("Every form"):][:600] if "Every form" in text else ""
    perm = 0
    if form:
        r = re.search(r"\bRegular\s+" + _NUM_RE, form)
        p = re.search(r"\bPermanent\s+" + _NUM_RE, form)
        if r and not reg:
            reg = _parse_value(r.group(1), r.group(2))
        if p:
            perm = _parse_value(p.group(1), p.group(2))
    if not reg:
        return None
    d = re.search(r"\bDemand\s+(\d+)\s*/\s*10\b", text)
    demand = int(d.group(1)) if d else None
    return {"name": title_name, "reg": reg, "perm": perm, "reg_demand": demand,
            "perm_demand": None}


_page_cache: dict[str, tuple[float, dict | None]] = {}
_page_status: dict[str, str] = {}      # slug -> why the last lookup gave no value ("" when it did)
_page_lock = threading.Lock()
_down = {"until": 0.0, "fails": 0}     # 3 network errors in a row: skip the site for a minute
_PAGE_HEADERS = {
    "user-agent": USER_AGENT,
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
}


def bfv_status(name: str) -> str:
    """Why bloxfruitsvalues.com gave no value for `name` on the last try ("" = it did, or never tried)."""
    lower = name.strip().lower()
    base = lower[len("permanent "):] if lower.startswith("permanent ") else lower
    with _page_lock:
        return _page_status.get(_slug(ALIASES.get(base, base)), "") or _page_status.get(_slug(base), "")


def fetch_bfv_item(name: str) -> dict | None:
    """bloxfruitsvalues.com's numbers for one item, read from its item page. Cached 10 minutes
    (misses too); None if the site has no page or no value for it, never an exception.
    The reason for a miss is kept for `bfv_status`, so the app can show it."""
    slug = _slug(name)
    if not slug:
        return None
    with _page_lock:
        hit = _page_cache.get(slug)
    if hit and time.time() - hit[0] < _TABLE_TTL:
        return hit[1]
    if time.time() < _down["until"]:
        return None
    entry, status = None, ""
    url = f"{BFV_URL}/items/{slug}"
    for attempt in range(2):
        try:
            r = httpx.get(url, headers=_PAGE_HEADERS, timeout=20.0, follow_redirects=True)
        except Exception as exc:
            status = f"site unreachable ({type(exc).__name__})"
            if attempt == 0:
                time.sleep(1.0)
                continue
            with _page_lock:
                _page_status[slug] = status
            _down["fails"] += 1
            if _down["fails"] >= 3:
                _down.update(until=time.time() + 60, fails=0)
            logger.warning("bloxfruitsvalues item page %s: %s", slug, status)
            return None             # not cached, so the next lookup tries again
        _down["fails"] = 0
        if r.status_code in (429, 500, 502, 503, 504) and attempt == 0:
            time.sleep(2.0)
            continue
        if r.status_code == 404:
            status = "no page on the site"
        elif r.status_code != 200:
            status = f"site answered HTTP {r.status_code}"
            if r.status_code in (401, 403):   # the site's browser check: don't hammer it per item
                _down.update(until=time.time() + 600, fails=0)
        else:
            entry = parse_bfv_item_page(r.text)
            if entry is None:
                status = "page had no value (likely the site's browser check)"
            elif entry["name"] and _norm(entry["name"]) != _norm(name):
                # Landed on another item (a redirect, or a slug the site uses for something else).
                status = f"page is for {entry['name']}, not {name}"
                entry = None
        break
    if status:
        logger.warning("bloxfruitsvalues item page %s: %s", slug, status)
    with _page_lock:
        _page_cache[slug] = (time.time(), entry)
        _page_status[slug] = status
    return entry


def parse_bfv_value_list(page: str) -> dict[str, dict]:
    """Read the value-list cards embedded in the public Next.js page, including their alternate faces."""
    chunks = re.finditer(r'self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)', page)
    wire = "".join(json.loads(m[1]) for m in chunks)
    decoder = json.JSONDecoder()
    table = {}

    def number(face):
        match = re.fullmatch(_NUM_RE, str(face.get("value", "")).strip(), re.I)
        return _parse_value(*match.groups()) if match else 0

    for match in re.finditer(r'"items"\s*:\s*(?=\[\{)', wire):
        try:
            cards, _ = decoder.raw_decode(wire, match.end())
        except ValueError:
            continue
        for card in cards:
            if not isinstance(card, dict) or not str(card.get("href", "")).startswith(("/bloxfruits/items/", "/items/")):
                continue
            name = card.get("name")
            if not isinstance(name, str):
                continue
            faces = card.get("faces") or {}
            regular, permanent = faces.get("Regular") or card, faces.get("Permanent") or {}
            reg, perm = number(regular), number(permanent)
            if reg or perm:
                table[name.strip().lower()] = {"name": name, "reg": reg, "perm": perm,
                                               "reg_demand": regular.get("demand"),
                                               "perm_demand": permanent.get("demand")}
    return table


class BfvPageTable(dict):
    """Public bulk prices, with cached individual-page lookups for missing items."""

    def __bool__(self) -> bool:
        return True

    def get(self, key, default=None):
        if key not in self:
            entry = fetch_bfv_item(key)
            if entry is None:
                return default
            self[key] = entry
        return dict.get(self, key, default)


_list_blocked = {"until": 0.0}


def _seed_ads_values() -> None:
    """Fill ADS_VALUES from the site's open v2 listings feed (no browser check on it), so items
    still get bloxfruitsvalues.com values when its value-list page is blocked."""
    if ADS_VALUES and time.time() - _ads_seed["at"] < 15:
        return
    _ads_seed["at"] = time.time()
    try:
        d = httpx.get(f"{BFV_URL}/api/v2/games/bloxfruits/listings", params=feed_params(),
                      headers=_PAGE_HEADERS, timeout=8.0).raise_for_status().json()
        record_bfv_values(listing_values(d.get("listings") or []))
    except Exception as exc:
        logger.warning("BFV open listings unavailable: %s", exc)


_ads_seed = {"at": 0.0}


def fetch_bfv_table(force: bool = False) -> BfvPageTable:
    with _table_lock:
        if not force and _cache["table"] and time.monotonic() - _cache["at"] < _TABLE_TTL:
            return _cache["table"]
        if not force and time.monotonic() < _list_blocked["until"]:
            _seed_ads_values()
            return _cache["table"] or BfvPageTable()
        try:
            response = httpx.get(f"{BFV_URL}/value-list", headers=_PAGE_HEADERS, timeout=8.0, follow_redirects=True)
            table = BfvPageTable(parse_bfv_value_list(response.raise_for_status().text))
            record_bfv_values(_table_values(table), force_save=True)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
            logger.warning("BFV public value list unavailable (%s) - using the values on the site's open trade ads", exc)
            _list_blocked["until"] = time.monotonic() + 600   # its browser check: retry in 10 minutes, not every scan
            _seed_ads_values()
            table = BfvPageTable()
        if not len(table) and len(_cache["table"]):
            table = _cache["table"]  # keep last successful prices during a transient failure
        _cache.update(at=time.monotonic(), table=table)
        return table


def _saved_key(name: str) -> str | None:
    """The saved-price key for `name`, trying its aliases, then ignoring punctuation
    ("Hellfire Gas" / "Hellfire (Gas)")."""
    lower = name.strip().lower()
    pre = "permanent " if lower.startswith("permanent ") else ""
    base = lower[len(pre):]
    keys = [pre + ALIASES.get(base, base), lower, pre + _OLD_ALIASES.get(base, base)]
    for key in keys:
        if ADS_VALUES.get(key, 0) > 0:
            return key
    priced = [k for k, v in list(ADS_VALUES.items()) if v > 0]
    wanted = {_norm(k) for k in keys}
    hit = next((k for k in priced if _norm(k) in wanted), None)
    if hit:
        return hit
    words = {_words(k) for k in keys}      # same words, other order: "Diamond (Rose Quartz)"
    return next((k for k in priced if _words(k) in words), None)


def bfv_value(name: str, table: dict[str, dict]) -> tuple[int, int | None]:
    """(value, demand) bloxfruitsvalues.com gives the item `name`, or (0, None) if it has no number."""
    lower = name.strip().lower()
    perm = lower.startswith("permanent ")
    base = lower[len("permanent "):] if perm else lower
    keys = (ALIASES.get(base, base), base, _OLD_ALIASES.get(base, base), lower)
    for key in dict.fromkeys(keys):
        entry = table.get(key)
        if entry:
            form = "perm" if perm and key != lower else "reg"
            if entry[form] > 0:
                return entry[form], entry[f"{form}_demand"]
    load_bfv_book()
    key = _saved_key(name)
    return (ADS_VALUES[key], None) if key else (0, None)


def apply_reference(listings: list[Listing], reference: str, table: dict[str, dict] | None = None) -> list[Listing]:
    """For reference == bloxfruitsvalues.com: stamp every item with that site's value (and demand).
    Copies (the originals are shared catalog objects). Items the site doesn't price are left alone."""
    if reference != BFV:
        return listings
    cache: dict[str, CatalogItem] = {}

    def stamp(item: CatalogItem, source: str) -> CatalogItem:
        # A BFV listing already carries BFV's exact variant price and demand.
        # Only look up a value when the feed did not provide one or the listing is from another site.
        nonlocal table
        if source == BFV and item.values.get(BFV, 0) > 0:
            return item
        if table is None:
            table = dict(fetch_bfv_table())  # scans must not issue per-item HTTP requests
        hit = cache.get(item.name)
        if hit is None:
            value, demand = bfv_value(item.name, table)
            if value <= 0:
                hit = item
            else:
                update = {"values": {**item.values, BFV: value}}
                if demand is not None:
                    update["demand"] = int(demand)
                hit = item.model_copy(update=update)
            cache[item.name] = hit
        return hit

    return [
        listing.model_copy(update={
            "give": [stamp(item, listing.source) for item in listing.give],
            "want": [stamp(item, listing.source) for item in listing.want],
        })
        for listing in listings
    ]

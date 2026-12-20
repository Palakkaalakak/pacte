"""bloxfruitsvalues.com v2: values come from each item's own page (/api/v1/items is gone)."""
import httpx

from blox_trade_finder.core import reference as ref

PAGE = """<html><head><meta name="description" content="Dough is worth 30M in Blox Fruits. Track value...">
<script>var x = "Permanent 9B";</script></head><body>
<h2>Every form</h2><div><span>Regular</span><span>30M</span></div>
<div><span>Permanent</span><span>2.37B</span></div>
<div>Demand</div><div>10/10</div><div>Very high</div></body></html>"""


def test_parse_item_page_reads_regular_permanent_and_demand() -> None:
    assert ref.parse_bfv_item_page(PAGE) == {"name": "Dough", "reg": 30_000_000, "perm": 2_370_000_000, "reg_demand": 10, "perm_demand": 10}


def test_parse_item_page_without_value_is_none() -> None:
    assert ref.parse_bfv_item_page("<html><title>Making sure you're human</title></html>") is None


def test_slugs() -> None:
    assert ref._slug("T-Rex") == "t-rex" and ref._slug("Rose Quartz Diamond") == "rose-quartz-diamond"


def test_page_table_fetches_on_demand_and_feeds_bfv_value(monkeypatch) -> None:
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if url.endswith("/dough"):
            return httpx.Response(200, text=PAGE)
        return httpx.Response(404, text="not found")

    monkeypatch.setattr(ref.httpx, "get", fake_get)
    ref._page_cache.clear(); ref._page_status.clear(); ref._down.update(until=0.0, fails=0)
    table = ref.BfvPageTable()
    assert table
    assert ref.bfv_value("Dough", table) == (30_000_000, 10)
    assert ref.bfv_value("Permanent Dough", table) == (2_370_000_000, 10)
    assert ref.bfv_value("Nothing Here", table) == (0, None)
    n = len(calls)
    ref.bfv_value("Dough", table)
    assert len(calls) == n                      # cached


def test_fetch_table_falls_back_to_item_pages_when_list_api_is_gone(monkeypatch) -> None:
    class Dead:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, *a, **k): return httpx.Response(404, request=httpx.Request("GET", "https://x/api/v1"))

    monkeypatch.setattr(ref.httpx, "Client", Dead)
    assert isinstance(ref.fetch_bfv_table(force=True), ref.BfvPageTable)


def test_blocked_page_reason_is_kept_for_the_app(monkeypatch) -> None:
    monkeypatch.setattr(ref.httpx, "get", lambda url, **kw: httpx.Response(403, text="denied"))
    ref._page_cache.clear(); ref._page_status.clear(); ref._down.update(until=0.0, fails=0)
    assert ref.bfv_value("Venom", ref.BfvPageTable()) == (0, None)
    assert ref.bfv_status("Venom") == "site answered HTTP 403"
    assert ref.bfv_status("Permanent Venom") == "site answered HTTP 403"


SKIN = """<html><head><title>Yellow Lightning Value in Blox Fruits: 340M (December 2026)</title>
<meta name="description" content="Yellow Lightning is worth 340M in Blox Fruits, updated 19 December 2026."></head>
<body><p>Yellow Lightning is a Limited skin in Blox Fruits, worth 340M.</p>
<div>Recent trades</div><div>Yellow Lightning Worth 340M</div><div>Hellfire Gas Worth 520M</div>
<div>4 Dec: Regular 120M &rarr; 130M</div><div>Demand</div><div>10/10</div></body></html>"""


def test_skin_page_uses_headline_value_not_trades_or_history() -> None:
    e = ref.parse_bfv_item_page(SKIN)
    assert e["name"] == "Yellow Lightning" and e["reg"] == 340_000_000 and e["perm"] == 0 and e["reg_demand"] == 10


def test_page_for_another_item_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(ref.httpx, "get", lambda url, **kw: httpx.Response(200, text=SKIN))
    ref._page_cache.clear(); ref._page_status.clear(); ref._down.update(until=0.0, fails=0)
    assert ref.bfv_value("Green Lightning", ref.BfvPageTable()) == (0, None)
    assert ref.bfv_status("Green Lightning") == "page is for Yellow Lightning, not green lightning"
    assert ref.bfv_value("Yellow Lightning", ref.BfvPageTable()) == (340_000_000, 10)

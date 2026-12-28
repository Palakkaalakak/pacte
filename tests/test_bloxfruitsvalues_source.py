from datetime import datetime, timedelta, timezone

import httpx
import pytest

from blox_trade_finder.models import Catalog, Goals, Inventory
from blox_trade_finder.scan import run_scan
from blox_trade_finder.sources.bloxfruitsvalues import BASE_URL, LISTINGS_PATH, BloxFruitsValuesSource
from blox_trade_finder.sources.gamersberg import GamersbergSource

MAGNET_TRADE = "7cb5f3b6-accf-41cf-b95e-41b61533c856"
EMBER_TRADE = "b6ecc586-3d67-47a8-9265-771106c15075"
PORTAL_TRADE = "b9a9b824-cb28-4dba-9058-53945c028aa5"


def line(name, value_key=None, quantity=1, value="320000000", demand=8):
    return {"name": name, "entityId": name.lower(), "valueKey": value_key,
            "quantity": quantity, "mid": value, "demand": demand}


def ad(id, gives, wants, *, age=1):
    now = datetime.now(timezone.utc)
    return {"id": id, "state": "live", "poster": {"handle": "test"},
            "listedAt": (now - timedelta(minutes=age)).isoformat(),
            "expiresAt": (now + timedelta(days=1)).isoformat(), "gives": gives, "wants": wants}


@pytest.fixture
def mock_feed(monkeypatch):
    def configure(*, payload=None, status=200):
        calls = []

        def respond(request):
            calls.append(request)
            assert request.url.path == LISTINGS_PATH
            params = dict(request.url.params)
            fresh = datetime.fromisoformat(params.pop("fresh").replace("Z", "+00:00"))
            assert fresh.second % 15 == 0 and abs(datetime.now(timezone.utc) - fresh) < timedelta(seconds=30)
            assert params == {"sort": "newest", "limit": "50"}
            return httpx.Response(status, json=payload)

        def make_client(*args):
            return httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(respond))

        monkeypatch.setattr("blox_trade_finder.sources.bloxfruitsvalues.make_client", make_client)
        return calls
    return configure


def known_trades():
    return [
        ad(MAGNET_TRADE, [line("Hellfire Gas")], [line("Magnet")]),
        ad(EMBER_TRADE, [line("West Dragon", quantity=2), line("East Dragon"), line("Kitsune")],
           [line("Ember West Dragon")]),
        ad(PORTAL_TRADE, [line("Control", "Regular.", quantity=2), line("Werewolf"), line("Hellfire Gas")],
           [line("Portal", "Permanent.", value="2300000000")]),
    ]


@pytest.mark.parametrize("latest", [None, 50], ids=["manual-scan", "live-poll"])
def test_scan_matches_real_v2_trade_shapes(mock_feed, monkeypatch, latest):
    trades = known_trades()
    trades += [ad("physical-portal", [line("Kitsune")], [line("Portal", "Regular.")])]
    calls = mock_feed(payload={"listings": trades, "next": "requires-session"})
    monkeypatch.setattr(GamersbergSource, "fetch_catalog", lambda *a, **kw: Catalog(version=1, fetched_at=datetime.now(timezone.utc), items=[]))
    def unexpected_lookup():
        pytest.fail("Listings already contain variant-specific BFV prices")
    monkeypatch.setattr("blox_trade_finder.core.reference.fetch_bfv_table", unexpected_lookup)
    inventory = Inventory(items=[{"name": "Magnet Fruit"}, {"name": "Ember Dragon"},
                                 {"name": "Portal", "variant": "Permanent"}])
    result = run_scan(inventory, Goals(any=True), sources=["bloxfruitsvalues"],
                      fresh=True, reference="bloxfruitsvalues", bfv_latest=latest)
    matches = {match.listing.id: match.listing for match in result.matches}
    assert set(matches) == {MAGNET_TRADE, EMBER_TRADE, PORTAL_TRADE}
    assert matches[MAGNET_TRADE].want[0].name == "Magnet Fruit"
    assert [item.name for item in matches[EMBER_TRADE].give].count("West Dragon") == 2
    portal = matches[PORTAL_TRADE].want[0]
    assert portal.name == "Permanent Portal"
    assert portal.value("bloxfruitsvalues") == 2_300_000_000
    assert portal.demand == 8
    assert len(calls) == 1


def test_shared_feed_deduplicates_filters_by_age_and_reports_progress(mock_feed):
    both = ad("both", [line("Kitsune")], [line("Magnet"), line("Portal")])
    old = ad("old", [line("Kitsune")], [line("Portal")], age=10)
    calls = mock_feed(payload={"listings": [both, old]})
    source = BloxFruitsValuesSource()
    try:
        names = ["Magnet Fruit", "Portal", "Unknown"]
        done = []
        assert source.fetch_listings_raw() == []
        assert not calls
        result = source.fetch_listings_raw(item_names=names, max_age_minutes=5, on_item_done=done.append)
        assert [trade["id"] for trade in result] == ["both"]
        assert done == names
        assert len(calls) == 1
    finally:
        source.close()


@pytest.mark.parametrize("status,payload", [(401, {}), (200, {"error": "unavailable"})])
def test_unavailable_feed_reports_progress_and_leaves_other_sources_usable(mock_feed, caplog, status, payload):
    calls = mock_feed(status=status, payload=payload)
    source = BloxFruitsValuesSource()
    try:
        done = []
        assert source.fetch_listings_raw(item_names=["Portal"], on_item_done=done.append) == []
        assert done == ["Portal"]
        assert "public feed unavailable" in caplog.text
        assert len(calls) == 1
    finally:
        source.close()

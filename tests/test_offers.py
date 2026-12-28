from collections import Counter
from datetime import datetime, timedelta, timezone

from blox_trade_finder.core.fills import FillLedger
from blox_trade_finder.core.offers import possible_offers
from blox_trade_finder.models import CatalogItem, Listing

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def item(name, v):
    return CatalogItem(id=abs(hash(name)) % 1000, name=name, values={"gamersberg": v})


def lst(i, give, want, age_min):
    return Listing(id=str(i), source="gamersberg", url="u", poster_name="p", poster_rating=0,
                   give=give, want=want, wfl={}, created_at=NOW - timedelta(minutes=age_min),
                   expires_at=NOW + timedelta(days=3))


def test_gone_and_completed_fills_become_offers(tmp_path):
    led = FillLedger(tmp_path / "l.json")
    kit, dough = item("Kitsune", 100), item("Dough", 100)
    filler = [lst(100 + n, [item(f"X{n}", 5)], [item(f"Y{n}", 5)], 1 + n) for n in range(25)]
    ads = [lst(1, [kit], [dough], 5), lst(2, [kit], [dough], 6)] + filler
    led.update(ads, basis="gamersberg", now=NOW)
    assert not led.fills
    # ad 1 vanishes (newer than the oldest visible ad) -> "gone"; ad 2 gets completed
    led.update(filler + [lst(3, [item("Z", 5)], [item("W", 5)], 1)], basis="gamersberg", now=NOW + timedelta(minutes=10),
               completed=[{"source": "gamersberg", "id": "2", "src": "gamersberg", "gave": [["Kitsune", 1]],
                           "wanted": [["Dough", 1]], "gv": 100, "wv": 100}])
    assert {f["how"] for f in led.fills.values()} == {"gone", "completed"}
    rows = possible_offers(led, Counter({"dough": 1}), [], now=NOW + timedelta(hours=1))
    assert rows[0]["Type"] == "Exact replay"
    assert rows[0]["You give"] == "Dough" and rows[0]["You get"] == "Kitsune"
    assert rows[0]["Similar ads filled"] == 2 and rows[0]["Confirmed"] == 1
    # a different item of the same value gets a 'similar' offer
    rows = possible_offers(led, Counter({"portal": 1}), [lst(9, [item("Portal", 98)], [kit], 1)], now=NOW + timedelta(hours=1))
    assert rows and rows[0]["Type"] == "Similar value" and rows[0]["You give"] == "portal"

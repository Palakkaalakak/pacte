import json
import time

from blox_trade_finder.core import reference as ref


def _restart():
    ref.ADS_VALUES.clear(); ref._book_at.clear()
    ref._book.update(loaded=False, saved=0.0)


def test_prices_survive_a_restart_and_match_name_variants():
    ref.record_bfv_values({"Hellfire (Gas)": 240, "Eagle Glacier": 30, "Permanent Portal": 9}, force_save=True)
    _restart()
    assert ref.bfv_value("Hellfire Gas", {})[0] == 240
    assert ref.bfv_value("Glacier Eagle", {})[0] == 30
    assert ref.bfv_value("Permanent Portal", {})[0] == 9
    assert ref.bfv_value("Portal", {})[0] == 0      # a permanent price is never used for the regular item


def test_old_prices_expire():
    ref.BOOK_PATH.write_text(json.dumps({"dough": [30, time.time() - ref.BOOK_MAX_AGE - 1], "venom": [120, time.time()]}))
    assert ref.bfv_value("Dough", {})[0] == 0
    assert ref.bfv_value("Venom", {})[0] == 120


def test_import_saved_value_list_page():
    wire = json.dumps({"items": [{"name": "Portal", "href": "/items/portal", "value": "10M",
                                  "faces": {"Regular": {"value": "10M"}, "Permanent": {"value": "2.4B"}}}]})
    page = f"<script>self.__next_f.push([1,{json.dumps(wire)}])</script>"
    assert ref.import_bfv_page(page) == 2
    assert ref.bfv_value("Portal", {})[0] == 10_000_000
    assert ref.bfv_value("Permanent Portal", {})[0] == 2_400_000_000
    assert ref.import_bfv_page("<title>Making sure you're human</title>") == 0


def test_collect_keeps_reading_until_every_item_is_priced(monkeypatch):
    feeds = iter([{"venom": 120}, {"shadow": 6}])
    monkeypatch.setattr(ref, "fetch_bfv_table", lambda: {})
    monkeypatch.setattr(ref, "_seed_ads_values", lambda: ref.record_bfv_values(next(feeds)))
    monkeypatch.setattr(ref.time, "sleep", lambda s: None)
    assert ref.collect_bfv_values(["Venom", "Shadow"]) == []

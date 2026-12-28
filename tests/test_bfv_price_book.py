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


def test_blocked_site_keeps_last_known_prices_and_newest_file_wins():
    now, day = time.time(), 86400
    ref.STARTER_PATH.write_text(json.dumps({"dough": [30, now - 30 * day], "venom": [100, now - 5 * day]}))
    ref.BOOK_PATH.write_text(json.dumps({"venom": [120, now]}))
    assert ref.bfv_value("Dough", {})[0] == 30
    assert round(ref.bfv_price_age_days("Dough")) == 30     # so the app can flag it as old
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


def test_import_reads_drawn_cards_item_pages_and_reordered_names():
    card = ('<span data-slot="one-line-name" title="Diamond (Rose Quartz)"><span>x</span></span>'
            '<span data-testid="list-reading" data-value="180M">180M</span>')
    assert ref.import_bfv_page(card) == 1
    assert ref.bfv_value("Rose Quartz Diamond", {})[0] == 180_000_000
    item = "<title>Emerald Diamond Value in Blox Fruits: 150M</title>"
    assert ref.import_bfv_page(item) == 1
    assert ref.bfv_value("Emerald Diamond", {})[0] == 150_000_000

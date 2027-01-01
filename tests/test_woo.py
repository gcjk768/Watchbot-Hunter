"""Dealer product feeds (sources/woo.py): the parser on real feed shapes, the paged sweep through the polite
fetcher, and how collect.py stores, adopts and ends what the feed lists."""
import json

import httpx
import pytest

from conftest import fixture_json
from watchbot import collect, refs, web
from watchbot.sources import woo
from watchbot.sources.base import mentions_ref
from watchbot.sources.woo import Woo, parse_product
from watchbot.web import Fetcher

FX = httpx.MockTransport(lambda r: httpx.Response(200, json={"rates": {"USD": 0.78}}))
TF, HM = "thefinesttime.com", "horologymaison.com"
R = lambda ref, *aliases: {"ref": ref, "aliases": list(aliases)}


def by_id(name, pid):
    return next(p for p in fixture_json(name) if p["id"] == pid)


def test_structured_attributes_give_condition_year_and_set():
    used = parse_product(by_id("woo_thefinesttime.json", 47658), R("126234"), TF, 2027, "The Finest Time")
    assert (used.price, used.currency, used.condition, used.year, used.full_set) == (14000, "SGD", "excellent", 2026, True)
    assert used.source == TF and used.source_id == "47658" and used.seller_type == "dealer" and used.seller_country == "SG"
    assert used.url.startswith("https://thefinesttime.com/product/") and used.condition_text == "Used · Like new condition"
    new = parse_product(by_id("woo_thefinesttime.json", 47573), R("124060"), TF, 2027)
    assert (new.condition, new.year, new.full_set) == ("new", 2026, True)
    no_box = parse_product(by_id("woo_thefinesttime.json", 47653), R("226570"), TF, 2027)
    assert (no_box.condition, no_box.year, no_box.full_set) == ("excellent", 2021, False)


def test_reference_only_in_the_attribute_still_matches():
    item = by_id("woo_thefinesttime.json", 50001)
    assert parse_product(item, R("310.30.42.50.01.001"), TF, 2027).price == 8900
    assert parse_product(item, R("310.30.42.50.01.002"), TF, 2027) is None


def test_name_prefix_description_and_minor_units():
    new = parse_product(by_id("woo_horologymaison.json", 20425), R("126610LN"), HM, 2027)
    assert (new.price, new.condition, new.year, new.full_set) == (19200, "new", 2026, True)
    mint = parse_product(by_id("woo_horologymaison.json", 21928), R("126610LN"), HM, 2027)
    assert (mint.price, mint.condition, mint.year) == (17450, "excellent", 2024)
    lv = parse_product(by_id("woo_horologymaison.json", 23292), R("126610LV"), HM, 2027)
    assert lv.title.endswith("MK 1 “Starbucks”") and lv.condition == "good" and lv.full_set is False and lv.year == 2021
    assert parse_product(by_id("woo_horologymaison.json", 23292), R("126610LN"), HM, 2027) is None   # LV is another watch


def test_model_number_line_matches_a_reference_the_name_shortens():
    tudor = parse_product(by_id("woo_horologymaison.json", 99002), R("M79030N"), HM, 2027)
    assert tudor.price == 5200 and tudor.condition == "new"


def test_the_name_wins_over_a_mistyped_model_number_line():
    it = {"id": 9, "name": "New Rolex Land-Dweller Stainless Steel 127334", "prices": {"price": "2780000", "currency_minor_unit": 2},
          "description": "<p>Model number: 126334<br />Dial Color: White</p>"}      # as the dealer really published it
    assert parse_product(it, R("127334"), HM, 2027).price == 27800
    assert parse_product(it, R("126334"), HM, 2027) is None


def test_out_of_stock_unpriced_and_junk_prices_are_skipped():
    assert parse_product(by_id("woo_thefinesttime.json", 50003), R("126234"), TF, 2027) is None          # out of stock
    assert parse_product(by_id("woo_horologymaison.json", 99001), R("126334"), HM, 2027) is None         # S$9
    assert parse_product({"id": 1, "name": "Rolex 126334", "prices": {"price": ""}}, R("126334"), HM, 2027) is None
    assert parse_product("not a product", R("126334"), HM, 2027) is None


@pytest.mark.parametrize("text,ref,hit", [
    ("Rolex Datejust 126334 2021 Full Set", "126334", True),         # a year after the reference used to hide it
    ("rolex-submariner-124060-41mm-2023", "124060", True),
    ("Rolex Datejust 36 126234-0051 Mint", "126234", True),
    ("Rolex Oyster Perpetual 1243000", "124300", False),             # a longer number is another reference
    ("Rolex 9126334", "126334", False),
    ("Rolex OP41 124300 LNIB 2022", "124300", True),                 # a word after a space is just a word
    ("Rolex 126610LV Starbucks", "126610LN", False),
    ("Omega 310-30-42-50-01-001 moonwatch", "310.30.42.50.01.001", True),
    ("Omega 31030425001001", "310.30.42.50.01.001", True),
    ("Rolex M126334-0002", "126334", True),
])
def test_reference_matching_reads_neighbours_as_written(text, ref, hit):
    assert mentions_ref(text, ref) is hit


def feed_site(calls, pages, robots="User-agent: *\nDisallow: /wp-admin/\n", status=None):
    """A dealer site: robots.txt, then the feed page by page (`pages` is a list of lists of products)."""
    def h(req):
        calls.append(str(req.url))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=robots)
        n = int(req.url.params["page"])
        if status and n in status:
            return httpx.Response(status[n], text="<html>Just a moment...</html>")
        return httpx.Response(200, json=pages[n - 1] if n <= len(pages) else [])
    return h


def test_sweep_pages_until_a_short_page_and_asks_only_once(db, lim, s, monkeypatch):
    monkeypatch.setattr(woo, "PER_PAGE", 2)
    rows, calls = fixture_json("woo_thefinesttime.json"), []
    f = Fetcher(db, lim, s, transport=httpx.MockTransport(feed_site(calls, [rows[:2], rows[2:4], rows[4:5]])))
    src = Woo(f, TF, s.rules["sg_dealers"][TF])
    ls, complete, n = src.search(R("126234"))
    assert complete and n == 1 and ls[0].source_id == "47658" and src.note == ""
    assert [l.source_id for l in src.search(R("124060"))[0]] == ["47573"]
    feed = [c for c in calls if "/wp-json/" in c]
    assert len(feed) == 3 and "per_page=2&page=1&_fields=id,name" in feed[0]      # three pages, read once for both refs


def test_feed_query_is_sent_for_the_dealer_that_sets_one(db, lim, s, monkeypatch):
    calls = []
    monkeypatch.setattr(web, "browser_get", lambda url, timeout: (calls.append(url), (
        200, "text/plain", b"User-agent: *\nDisallow: /wp-admin/\n", url) if url.endswith("robots.txt") else (
        200, "application/json", json.dumps(fixture_json("woo_horologymaison.json")).encode(), url))[1])
    src = Woo(Fetcher(db, lim, s), HM, s.rules["sg_dealers"][HM])
    ls, complete, _ = src.search(R("126610LN"))
    assert complete and sorted(l.price for l in ls) == [17450, 19200]
    assert calls[0] == "https://horologymaison.com/robots.txt" and calls[1].endswith("&min_price=50000&stock_status=instock")


def test_a_block_mid_sweep_keeps_what_was_read_but_is_not_complete(db, lim, s, monkeypatch):
    monkeypatch.setattr(woo, "PER_PAGE", 2)
    rows, calls = fixture_json("woo_thefinesttime.json"), []
    f = Fetcher(db, lim, s, transport=httpx.MockTransport(feed_site(calls, [rows[:2], rows[2:4]], status={2: 403})))
    src = Woo(f, TF, s.rules["sg_dealers"][TF])
    ls, complete, _ = src.search(R("126234"))
    assert len(ls) == 1 and complete is False and "stopped at page 2" in src.note and "cooldown" in src.note
    assert lim.cooldown("web", TF)                                   # a 403 rests the host for a day: no retry


def test_a_web_page_in_place_of_the_feed_rests_the_host(db, lim, s):
    def h(req):
        return httpx.Response(200, text="User-agent: *\nAllow: /\n" if req.url.path == "/robots.txt" else "<html>verify you are human</html>")
    src = Woo(Fetcher(db, lim, s, transport=httpx.MockTransport(h)), TF, s.rules["sg_dealers"][TF])
    assert src.search(R("126234")) == ([], False, 0)
    assert "not the product feed" in src.note and lim.cooldown("web", TF)


def test_unverified_dealer_is_never_read(db, lim, s):
    calls = []
    f = Fetcher(db, lim, s, transport=httpx.MockTransport(feed_site(calls, [[]])))
    src = Woo(f, "kimwatch.sg", s.rules["sg_dealers"]["kimwatch.sg"])
    assert src.search(R("126234")) == ([], False, 0) and calls == [] and "terms: unverified" in src.note


def run_feed(s, db, lim, rows, refs_only, monkeypatch):
    monkeypatch.setattr(woo, "PER_PAGE", 50)
    f = Fetcher(db, lim, s, transport=httpx.MockTransport(feed_site([], [rows])))
    return collect.run(s, db, lim, sources=[Woo(f, TF, s.rules["sg_dealers"][TF])], refs_only=refs_only, transport=FX)


def test_collect_stores_feed_listings_tracks_price_and_ends_the_sold_ones(s, db, lim, clock, monkeypatch):
    rows = fixture_json("woo_thefinesttime.json")
    c = run_feed(s, db, lim, rows, ["126234", "124060"], monkeypatch)["per_ref"]
    assert c["126234"]["new"] == 1 and c["124060"]["new"] == 1 and c["126234"]["by_source"] == {TF: 1}
    row = db.execute("SELECT source, source_id, price_sgd, condition, year, full_set FROM listings WHERE ref='126234'").fetchone()
    assert tuple(row) == (TF, "47658", 14000, "excellent", 2026, 1)
    clock.t += 86400
    rows[0]["prices"]["price"] = "13400"                              # the dealer cuts the price
    c = run_feed(s, db, lim, rows[:1], ["126234", "124060"], monkeypatch)["per_ref"]
    assert c["126234"]["price"] == 1 and c["124060"]["ended"] == 0    # one miss is not yet an end
    clock.t += 86400
    c = run_feed(s, db, lim, rows[:1], ["126234", "124060"], monkeypatch)["per_ref"]
    assert c["124060"]["ended"] == 1
    assert db.execute("SELECT end_label FROM listings WHERE ref='124060'").fetchone()[0] == "likely sold"
    ev = [tuple(r) for r in db.execute("SELECT kind, old, new FROM listing_events WHERE kind='price'")]
    assert ev == [("price", 14000, 13400)]


def test_a_row_discovery_found_is_adopted_not_duplicated(s, db, lim, monkeypatch):
    refs.seed(db, s)
    db.execute("INSERT INTO listings(source, source_id, ref, title, price, currency, price_sgd, url, first_seen, last_seen, "
               "ended_at, end_label) VALUES('discover','abc','126234','old title',14600,'SGD',14600,?, '2026-12-01', "
               "'2026-12-20','2026-12-20','not seen')",
               ("https://www.thefinesttime.com/product/Rolex-Datejust-36-126234-white-roman-126234-roman-white-jubilee",))
    lid = db.execute("SELECT id FROM listings").fetchone()[0]
    db.execute("INSERT INTO alerted(listing_id, at) VALUES(?, '2026-12-01')", (lid,))
    c = run_feed(s, db, lim, fixture_json("woo_thefinesttime.json"), ["126234"], monkeypatch)["per_ref"]["126234"]
    rows = db.execute("SELECT id, source, source_id, first_seen, price_sgd, ended_at, end_label FROM listings WHERE ref='126234'").fetchall()
    assert len(rows) == 1 and tuple(rows[0]) == (lid, TF, "47658", "2026-12-01", 14000, None, None)
    # same row, nothing new to announce. The 14,600 came from a search result and the feed says 14,000: that is a
    # correction, not a price cut, so no price event is stored (an event here would post a false price-drop card)
    assert c["new"] == 0 and c["price"] == 0
    assert db.execute("SELECT COUNT(*) FROM listing_events WHERE kind='price'").fetchone()[0] == 0


def test_collect_reads_only_feeds_whose_terms_allow_it(s, db, lim, monkeypatch):
    from watchbot.sources import retail
    monkeypatch.setattr(retail, "refresh", lambda *a, **k: {})
    s.sources.ebay.enabled = False
    seen = []

    def browser(url, timeout):
        seen.append(url)
        return 200, "application/json", (b"User-agent: *\nAllow: /\n" if url.endswith("robots.txt") else b"[]"), url
    monkeypatch.setattr(web, "browser_get", browser)
    f = Fetcher(db, lim, s, transport=httpx.MockTransport(feed_site([], [fixture_json("woo_thefinesttime.json")])))
    out = collect.run(s, db, lim, fetcher=f, refs_only=["126234"], transport=FX)
    assert out["per_ref"]["126234"]["by_source"] == {TF: 1, HM: 0}       # the two allowed feeds, no unverified dealer
    assert seen and all("horologymaison.com" in u for u in seen)           # the browser is used for that dealer only
    s.sources.sg_dealers.enabled = False
    assert collect.run(s, db, lim, fetcher=f, refs_only=["126234"], transport=FX)["per_ref"]["126234"]["by_source"] == {}

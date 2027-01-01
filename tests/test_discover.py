"""Discovery's own rules: what counts as one watch's page, which hosts it may open, whose turn it is, and the clean up."""
import json

from watchbot import ai, claude, refs

SUB = {"ref": "126610LN", "aliases": []}


def test_only_one_watchs_own_page_is_a_listing(s):
    ok = lambda url, title="": ai.is_listing(s, url, title, SUB)
    assert ok("https://shop.sg/products/rolex-submariner-126610ln-2023")
    assert ok("https://shop.sg/product/126610ln")                                   # the path says product
    for url in ("https://shop.sg/brand/rolex/126610ln-page", "https://shop.sg/search?q=126610LN",
                "https://shop.sg/collections/rolex-126610ln", "https://shop.sg/rolex/submariner/126610ln",
                "https://shop.sg/product-category/rolex/126610ln-x", "https://shop.sg/en-my/products/rolex-126610ln-x",
                "https://shop.sg/products/rolex-submariner-126610lv", "https://shop.sg/?s=126610LN", ""):
        assert not ok(url), url
    # an authorised dealer's new watch is retail, its certified pre owned watch is a listing
    assert not ok("https://www.thehourglass.com/en-sg/product/rolex/m126610ln-0001")
    assert ok("https://www.thehourglass.com/en-sg/product/rolex/m126610ln-0001", "Rolex Certified Pre-Owned Submariner")


def test_hosts_discovery_leaves_alone_or_never_opens(s):
    assert ai.feed_hosts(s) == ["horologymaison.com", "thefinesttime.com"]
    hosts = ai.no_fetch_hosts(s)
    assert {"carousell.sg", "facebook.com", "chrono24.sg", "watchcharts.com", "watchexchange.sg", "watchbook.sg"} <= set(hosts)
    assert "thefinesttime.com" not in hosts and "ebay.com.sg" not in hosts and len(hosts) == len(set(hosts))


def test_references_searched_longest_ago_go_first(db):
    for ref, day in (("A", "2026-12-31"), ("C", "2026-12-30")):
        db.execute("INSERT INTO kv(key, value) VALUES(?,?)", (f"discover_tried:{ref}", day))
    assert ai.priority_refs(db, [{"ref": r} for r in "ABC"], 2) == ["B", "C"]


def row(db, source, sid, url, last_seen, title="t"):
    db.execute("INSERT INTO listings(source, source_id, ref, title, price, currency, price_sgd, url, first_seen, last_seen) "
               "VALUES(?,?,'126610LN',?,16000,'SGD',16000,?,'2026-12-01',?)", (source, sid, title, url, last_seen))


def test_prune_closes_junk_and_stale_discovery_rows_only(s, db):
    refs.seed(db, s)
    s.run.discover_stale_days = 14
    good = "https://shop.sg/products/rolex-submariner-126610ln-2023"
    row(db, "discover", "keep", good, "2026-12-30")
    row(db, "discover", "junk", "https://shop.sg/rolex/submariner/126610ln/", "2026-12-31")
    row(db, "discover", "stale", good + "-b", "2026-12-10")
    row(db, "ebay", "ebay", "https://www.ebay.com.sg/itm/1", "2026-12-10")
    assert ai.prune(s, db, "2027-01-01") == {"not a listing": 1, "not seen": 1}
    got = {r["source_id"]: r["end_label"] for r in db.execute("SELECT source_id, end_label FROM listings")}
    assert got == {"keep": None, "junk": "not a listing", "stale": "not seen", "ebay": None}
    assert ai.prune(s, db, "2027-01-01") == {"not a listing": 0, "not seen": 0}


def test_discover_skips_feed_shops_and_category_pages(s, db, lim, monkeypatch):
    refs.seed(db, s)
    sent = {}
    db.execute("UPDATE refs SET retail_sgd=NULL WHERE ref='SBGA211'")
    item = lambda url, **kw: {"ref": "126610LN", "title": "Sub", "price": 16000, "currency": "SGD", "url": url,
                              "condition": "excellent", "seller_type": "dealer", "seller_country": "SG", **kw}

    def call(s_, lim_, system, stdin, schema, **kw):
        sent.update(stdin=stdin, **kw)
        return {"listings": [item("https://shop.sg/products/rolex-126610ln-a"),
                             item("https://thefinesttime.com/product/rolex-126610ln-b"),
                             item("https://shop.sg/rolex/126610ln/"), item("https://shop.sg/products/rolex-126610ln-c", ref="NOPE"),
                             item("https://shop.com/products/rolex-126610ln-d", seller_country="MY")],
                "retail": [{"ref": "SBGA211", "price_sgd": 8700, "url": "https://www.grand-seiko.com/sg-en/collections/sbga211g"}],
                "news": [], "run_note": "n"}
    monkeypatch.setattr(claude, "call", call)
    out = ai.discover(s, db, lim, "2027-01-01")
    assert (out["listings"], out["dropped"], out["skipped"]) == (1, 1, 2)
    assert [r["url"] for r in db.execute("SELECT url FROM listings")] == ["https://shop.sg/products/rolex-126610ln-a"]
    assert refs.get(db, "SBGA211")["retail_sgd"] == 8700       # a brand's collection page is fine for a list price
    assert "watchbook.sg" in sent["no_fetch"] and sent["stdin"]["skip_domains"] == ["horologymaison.com", "thefinesttime.com"]
    first = sent["stdin"]["priority_refs"]
    assert len(first) == 25 and not set(first) & set(ai.priority_refs(db, refs.watched(db), 25))   # the next day: others
    json.dumps(sent["stdin"])


def test_a_failed_discovery_keeps_its_turn(s, db, lim, monkeypatch):
    import pytest
    refs.seed(db, s)

    def fail(*a, **k):
        raise claude.ClaudeFailure("error", "x")
    monkeypatch.setattr(claude, "call", fail)
    with pytest.raises(claude.ClaudeFailure):
        ai.discover(s, db, lim, "2027-01-01")
    assert db.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'discover_tried:%'").fetchone()[0] == 0

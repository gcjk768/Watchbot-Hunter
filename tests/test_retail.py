from watchbot.sources.retail import parse_price_sgd


def test_json_ld_sgd():
    html = '<script type="application/ld+json">{"@type":"Product","offers":{"price":"15950","priceCurrency":"SGD"}}</script>'
    assert parse_price_sgd(html) == 15950


def test_other_currency_is_never_taken():
    html = '<script type="application/ld+json">{"@type":"Product","offers":{"price":"4790","priceCurrency":"USD"}}</script>'
    assert parse_price_sgd(html) is None


def test_meta_tags():
    html = '<meta property="product:price:amount" content="8,700.00"><meta property="product:price:currency" content="SGD">'
    assert parse_price_sgd(html) == 8700


def test_no_price():
    assert parse_price_sgd("<html><body>Price on request</body></html>") is None


def test_a_single_sgd_row_in_the_pages_own_data():
    row = '{"_id":"a","Price":%s,"Currency":"%s","Region":"%s"}'   # The Hour Glass: one row per country
    page = '<script id="__NEXT_DATA__" type="application/json">{"prices":[%s]}</script>'
    assert parse_price_sgd(page % ",".join([row % (28200, "AUD", "au"), row % (15950, "SGD", "sg")])) == 15950
    assert parse_price_sgd(page % (row % (28200, "AUD", "au"))) is None
    two_watches = ",".join([row % (15950, "SGD", "sg"), row % (16750, "SGD", "sg")])
    assert parse_price_sgd(page % two_watches) is None    # which one is this page's? never guessed


def test_one_resting_site_does_not_stop_the_others_but_a_spent_budget_does(db):
    from watchbot.ratelimit import BudgetExhausted, InCooldown
    from watchbot.sources.retail import refresh
    from watchbot.web import Page
    for ref in ("A", "B", "C", "D"):
        db.execute("INSERT INTO refs(ref, retail_url, retail_sgd) VALUES(?,?,1)", (ref, f"https://{ref}.sg/x"))
    html = '<script type="application/ld+json">{"offers":{"price":"8700","priceCurrency":"SGD"}}</script>'
    asked = []

    class F:
        def get(self, url):
            asked.append(url[8])
            if url[8] == "A":
                raise InCooldown("web", "a.sg", 9e9, "HTTP 403")
            if url[8] == "C":
                raise BudgetExhausted("web: spent")
            return Page(url, 200, html)
    out = refresh(db, F(), "2027-01-01")
    assert asked == ["A", "B", "C"] and "cooldown" in out["A"] and out["C"].startswith("skipped")
    assert db.execute("SELECT retail_sgd FROM refs WHERE ref='B'").fetchone()[0] == 8700


def test_the_one_price_the_hour_glass_shows():
    page = ('<div class="block-sku">5726/1A-014</div><div class="block-price"><span>%s</span><p>*SUGGESTED RETAIL PRICE</p></div>'
            '<script>{"sku":"5205G-013","currency":"SGD","price":96200,"price_formatted":"SGD 96,200"}</script>')
    assert parse_price_sgd(page % "SGD 89,800") == 89800    # not the related watch in the page's data
    assert parse_price_sgd(page % "Price on request") is None
    assert parse_price_sgd(page % "AUD 98,050") is None
    assert parse_price_sgd(page % "SGD 12,850 - SGD 17,100") is None and parse_price_sgd(page % "SGD 12,850 – 17,100") is None
    other = '{"Price":7470,"Currency":"SGD"}'    # two blocks without a price never fall through to another watch's row
    assert parse_price_sgd((page % "Price on request") * 2 + other) is None


def test_a_dated_figure_is_not_read_again_and_its_card_says_the_year(db):
    from watchbot import cards, refs
    from watchbot.sources.retail import refresh
    db.execute("INSERT INTO refs(ref, retail_url, retail_sgd, retail_date, facts_json) VALUES('A','https://a.sg/x',47900,"
               "'2022-04-27','{\"retail_confidence\": \"estimate\", \"retail_fixed\": true}')")
    assert refresh(db, None, "2027-01-01") == {}    # no fetcher is touched
    assert cards.retail(refs.get(db, "A")) == "Retail about $47,900 (est., 2022)"


def test_every_figure_in_refdata_says_where_it_comes_from():
    from watchbot import refs
    for ref, d in refs.refdata().items():
        if d.get("retail_confidence") in ("page", "estimate"):
            assert d["retail_sgd"] and d["retail_url"] and d["retail_date"], ref
        if d.get("retail_confidence") == "estimate":
            assert d["retail_note"], ref


def _dated(db, ref="A", fixed=True):
    import json

    from watchbot import refs
    db.execute("INSERT INTO refs(ref, brand, model, retail_sgd, retail_date, facts_json, watched) VALUES(?,'Omega','Speedmaster',"
               "44500,'2018-04-16',?,1)", (ref, json.dumps({"retail_confidence": "estimate", "retail_fixed": fixed})))
    return refs.get(db, ref)


def test_a_dated_figure_gives_no_verdict_and_no_sort_place(db, s):
    from watchbot import cards, config, market, serve
    old, now = _dated(db), _dated(db, "B", fixed=False)
    l = {"price_sgd": 60000, "source": "x", "url": "https://a.sg/x"}
    card = cards.listing_block(1, l, old, None)
    assert "Retail about $44,500 (est., 2018)" in card and "vs retail" not in card and "🔴" not in card
    assert "vs retail" in cards.listing_block(1, l, now, None) and "vs market" in cards.listing_block(1, l, old, 50000)
    assert serve._discount((l, old, None)) == 9.9 and serve._discount((l, now, None)) < 2
    s.focus = [config.Cfg(title="T", refs=["A", "B"])]
    mv = {r: {"value": 50000, "label": "market", "n": 6} for r in "AB"}
    rows = market.focus(s, db, mv, "2027-01-01")[0]["refs"]
    assert [r["premium_pct"] for r in rows] == [None, 12.4]


def test_a_dated_figure_never_reaches_the_lesson(db, s, lim, monkeypatch):
    from watchbot import ai, claude
    _dated(db)
    sent = {}
    monkeypatch.setattr(claude, "call", lambda s, lim, system, stdin, schema: sent.update(stdin)
                        or {"title": "t", "body": "The list price is $44,500.", "action": "a"})
    import pytest
    with pytest.raises(ValueError, match="rule check"):
        ai.lesson(s, db, lim, "2027-01-01")
    assert [r["retail_sgd"] for r in sent["references"] if r["ref"] == "A"] == [None]
    assert not [n for n in sent["allowed_numbers"] if "44" in n and "500" in n]


def test_add_keeps_what_kind_of_figure_it_is(db):
    from watchbot import refs
    db.execute("DELETE FROM refs WHERE ref='5711/1A'")
    refs.add(db, "5711/1A")
    f = refs.get(db, "5711/1A")["facts"]
    assert f["retail_confidence"] == "estimate" and f["retail_fixed"] is True and f["retail_note"]

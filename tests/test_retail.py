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

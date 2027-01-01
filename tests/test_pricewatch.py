"""The owner's shopping list (config price_watch): reading a shop page, and a card only on a change."""
import json

from watchbot import cards, pricewatch
from watchbot.ratelimit import InCooldown
from watchbot.web import Page

BODY, LENS = 10499, 6639


def page(price, stock="InStock", currency="SGD"):
    ld = [{"@type": "BreadcrumbList"}, {"@context": "https://schema.org/", "@type": "Product", "name": "X", "offers": {
        "@type": "Offer", "priceCurrency": currency, "price": f"{price}.00", "availability": f"http://schema.org/{stock}"}}]
    return "<html>" + "".join(f'<script type="application/ld+json">{json.dumps(x)}</script>' for x in ld) + "</html>"


class Shop:
    def __init__(self, s):
        self.body, self.lens = (i.url for i in s.price_watch)
        self.pages = {self.body: page(BODY), self.lens: page(LENS)}

    def get(self, url):
        if isinstance(self.pages[url], Exception):
            raise self.pages[url]
        return Page(url, 200, self.pages[url])


def test_read_takes_an_sgd_offer_only():
    assert pricewatch.read(page(BODY)) == {"price": 10499, "stock": "InStock"}
    assert pricewatch.read(page(BODY, "OutOfStock"))["stock"] == "OutOfStock"
    assert pricewatch.read(page(7999, currency="USD")) is None and pricewatch.read("<html>S$10,499</html>") is None


def test_a_card_only_when_price_or_stock_changes(s, db):
    shop = Shop(s)

    def check():
        out = pricewatch.check(s, db, shop, "2027-01-01")
        pricewatch.save(db, out["changes"])
        return out
    assert len(pricewatch.check(s, db, shop, "2027-01-01")["changes"]) == 2   # not saved (the send failed): told again
    out = check()
    assert len(out["changes"]) == 2 and out["total"] == 17138
    first = cards.price_watch(out)[0]
    assert "now tracking 2" in first and "$10,499" in first and "All 2 together</b> · $17,138" in first and "in stock" in first
    assert check()["changes"] == []
    shop.pages[shop.body] = page(9999)
    out = check()
    assert [c["old"]["price"] for c in out["changes"]] == [BODY] and out["total"] == 9999 + LENS
    fell = cards.price_watch(out)[0]
    assert "🟢 <i>DROP ▼500</i>" in fell and "$9,999 · was $10,499" in fell and "1 change" in fell
    shop.pages[shop.lens] = page(LENS, "OutOfStock")
    gone = cards.price_watch(check())[0]
    assert "🔴 <i>STOCK out of stock</i>" in gone and "out of stock · was in stock" in gone


def test_an_unreadable_page_keeps_the_stored_figures(s, db):
    shop = Shop(s)
    pricewatch.save(db, pricewatch.check(s, db, shop, "2027-01-01")["changes"])
    shop.pages = {shop.body: InCooldown("web", "x", 9e9, "HTTP 403"), shop.lens: "<html>verify you are human</html>"}
    out = pricewatch.check(s, db, shop, "2027-01-02")
    assert out == {"changes": [], "total": 17138, "count": 2}
    shop.pages = {shop.body: page(BODY), shop.lens: page(LENS)}
    assert pricewatch.check(s, db, shop, "2027-01-03")["changes"] == []


def test_card_escapes():
    out = cards.price_watch({"changes": [{"name": "A<b>&", "url": "https://x.sg/?a=1&b=2", "emoji": None, "price": 5,
                                          "stock": "<i>", "old": None}], "total": 5, "count": 1})[0]
    assert "A&lt;b&gt;&amp;" in out and "&lt;i&gt;" in out and "a=1&amp;b=2" in out and "together" not in out

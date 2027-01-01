"""The owner's shopping list (config price_watch): reading a shop page, and a card only on a change."""
import json

from watchbot import cards, config, pricewatch
from watchbot.ratelimit import InCooldown
from watchbot.web import Page

BODY, LENS = 10499, 6639
KIT = {"kit": "Camera and lens", "total": BODY + LENS, "count": 2}
CAR = "http://<LAN_IP>:8786/live/wanted/car.html"   # a page on the home network (the car tracker's)
SELLER = "https://cars.example/new/1"


def page(price, stock="InStock", currency="SGD", url=None):
    offer = {"@type": "Offer", "priceCurrency": currency, "price": f"{price}.00", "availability": f"http://schema.org/{stock}"}
    ld = [{"@type": "BreadcrumbList"}, {"@context": "https://schema.org/", "@type": "Product", "name": "X",
                                        "offers": {**offer, **({"url": url} if url else {})}}]
    return "<html>" + "".join(f'<script type="application/ld+json">{json.dumps(x)}</script>' for x in ld) + "</html>"


def og(price, currency="SGD"):
    return (f'<html><head><script type="application/ld+json"></script><meta property="product:price:amount" content="{price}" >'
            f'<meta property="product:price:currency" content="{currency}" ></head></html>')


class Shop:
    """The test's own list, not the live config's: a camera and its lens in one kit."""

    def __init__(self, s, *more):
        self.body, self.lens = "https://shop.example/body", "https://shop.example/lens"
        s.price_watch = [config.wrap(x) for x in ({"name": "Body", "url": self.body, "kit": KIT["kit"]},
                                                  {"name": "Lens", "url": self.lens, "kit": KIT["kit"]}, *more)]
        self.pages = {self.body: page(BODY), self.lens: page(LENS)}

    def get(self, url):
        body = self.pages[url]
        if isinstance(body, Exception):
            raise body
        return Page(url, *body) if isinstance(body, tuple) else Page(url, 200, body)


def test_read_takes_an_sgd_offer_only():
    assert pricewatch.read(page(BODY)) == {"price": 10499, "stock": "InStock", "link": None}
    assert pricewatch.read(page(BODY, "OutOfStock"))["stock"] == "OutOfStock"
    assert pricewatch.read(page(7999, currency="USD")) is None and pricewatch.read("<html>S$10,499</html>") is None
    assert pricewatch.read(page(BODY, url=SELLER))["link"] == SELLER and pricewatch.read(page(BODY, url="javascript:x"))["link"] is None


def test_read_falls_back_to_open_graph_product_tags():
    assert pricewatch.read(og("9969.00")) == {"price": 9969, "stock": "", "link": None}   # the shop states no stock status
    assert pricewatch.read(og("9969.00", "USD")) is None


def test_a_card_only_when_price_or_stock_changes(s, db):
    shop = Shop(s)

    def check():
        out = pricewatch.check(s, db, shop, "2027-01-01")
        pricewatch.save(db, out["changes"])
        return out
    assert len(pricewatch.check(s, db, shop, "2027-01-01")["changes"]) == 2   # not saved (the send failed): told again
    out = check()
    assert len(out["changes"]) == 2 and out["totals"] == [KIT]
    first = cards.price_watch(out)[0]
    assert "now tracking 2" in first and "$10,499" in first and "Camera and lens together</b> · $17,138" in first and "in stock" in first
    assert check()["changes"] == []
    shop.pages[shop.body] = page(9999)
    out = check()
    assert [c["old"]["price"] for c in out["changes"]] == [BODY] and out["totals"][0]["total"] == 9999 + LENS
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
    assert out == {"changes": [], "totals": [KIT]}
    shop.pages = {shop.body: page(BODY), shop.lens: og(LENS)}   # the offer block missing for a day: stock is not forgotten
    assert pricewatch.check(s, db, shop, "2027-01-03")["changes"] == []
    shop.pages[shop.lens] = og(6000)
    assert [(c["price"], c["stock"]) for c in pricewatch.check(s, db, shop, "2027-01-03")["changes"]] == [(6000, "InStock")]


def test_an_item_outside_a_kit_is_not_added_up_and_a_home_network_page_links_to_the_seller(s, db):
    shop = Shop(s, {"name": "Car", "url": CAR, "emoji": "🚗"})
    shop.pages[CAR] = "<html><p>Car: no current Singapore list price.</p></html>"   # not sold here yet: nothing to tell
    out = pricewatch.check(s, db, shop, "2027-01-01")
    assert [c["name"] for c in out["changes"]] == ["Body", "Lens"] and out["totals"] == [KIT]
    pricewatch.save(db, out["changes"])
    shop.pages[CAR] = page(304888, url=SELLER)                                     # its first price is the news
    out = pricewatch.check(s, db, shop, "2027-01-02")
    assert [(c["name"], c["old"], c["link"]) for c in out["changes"]] == [("Car", None, SELLER)]
    card = cards.price_watch(out)[0]
    assert SELLER in card and CAR not in card and "$304,888" in card and "together" not in card   # the kit did not change
    pricewatch.save(db, out["changes"])
    shop.pages[shop.body] = page(BODY, url="https://elsewhere.example/x")           # a shop's own https page keeps its link
    assert pricewatch.check(s, db, shop, "2027-01-03")["changes"] == []
    shop.pages[shop.body] = page(9999, url="https://elsewhere.example/x")
    assert pricewatch.check(s, db, shop, "2027-01-03")["changes"][0]["link"] is None


def test_a_thing_not_sold_here_yet_is_told_when_the_brands_own_page_shows_it(s, db):
    site, d9 = "https://brand.example/sg/", '<html><a href="/sg/d9">D9</a>'
    shop = Shop(s, {"name": "Car on the brand's site", "url": site, "appears": "/sg/z9|z9[ -]?gt"})
    shop.pages[site] = d9 + "</html>"
    out = pricewatch.check(s, db, shop, "2027-01-01")
    assert [c["name"] for c in out["changes"]] == ["Body", "Lens"]            # never shown: nothing to tell
    pricewatch.save(db, out["changes"])
    shop.pages[site] = d9 + '<a href="/sg/z9gt">Z9GT</a></html>'
    out = pricewatch.check(s, db, shop, "2027-01-02")
    assert [(c["price"], c["stock"], c["old"]) for c in out["changes"]] == [(None, "listed", None)]
    card = cards.price_watch(out)[0]
    assert "🆕 <i>NEW on the page</i>" in card and "the page now shows it" in card and "1 change" in card
    assert "💰" not in card and "Buy at" not in card and "Open brand.example" in card
    pricewatch.save(db, out["changes"])
    # told once: a page that did not load, one without the model (a consent page reads the same as a removal) and
    # the model back again all say nothing more
    for body in ((503, "<html>down for maintenance</html>"), d9 + "</html>", d9 + "<p>Z9 GT</p></html>"):
        shop.pages[site] = body
        out = pricewatch.check(s, db, shop, "2027-01-03")
        assert out["changes"] == []
        pricewatch.save(db, out["changes"])


def test_card_escapes():
    out = cards.price_watch({"changes": [{"name": "A<b>&", "url": "https://x.sg/?a=1&b=2", "emoji": None, "price": 5,
                                          "stock": "<i>", "old": None}], "totals": []})[0]
    assert "A&lt;b&gt;&amp;" in out and "&lt;i&gt;" in out and "a=1&amp;b=2" in out and "together" not in out

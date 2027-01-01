"""Things the owner is thinking of buying (config `price_watch`): one page each, read once a day through the polite
fetcher (terms, robots.txt, per-domain gap, daily budget). The last price and stock status are kept in kv, and the
caller posts a card only when one of them changed, or when an item is tracked for the first time.

An item with `appears` has no price yet: it is not sold here. Its page (the brand's own site) is watched for that
text instead, and one card says when it first shows up there.
"""
from __future__ import annotations

import json
import logging
import re

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from .ratelimit import LimitError
from .sources.retail import _num, _offers, parse_price_sgd
from .web import Blocked

log = logging.getLogger(__name__)


def read(page_html: str) -> dict | None:
    """{"price": SGD price, "stock": "InStock" | "OutOfStock" | ... | "", "link": the https page the offer names or
    None} from the page's JSON-LD offer, else the price alone from its meta tags (Open Graph, itemprop: some shops
    state it only there). None when the page states no SGD price: a currency is never guessed."""
    for sc in HTMLParser(page_html).css('script[type="application/ld+json"]'):
        try:
            data = json.loads(sc.text() or "")
        except ValueError:
            continue
        for o in _offers(data):
            price = _num(o.get("price") or o.get("lowPrice"))
            if price and str(o.get("priceCurrency", "")).upper() == "SGD":
                link = str(o.get("url") or "")
                return {"price": price, "stock": str(o.get("availability") or "").rstrip("/").rsplit("/", 1)[-1],
                        "link": link if link.startswith("https://") else None}
    price = parse_price_sgd(page_html)
    return {"price": price, "stock": "", "link": None} if price else None


def check(s, db, fetcher, today: str) -> dict:
    """Read every tracked page. Returns {"changes": [...], "totals": [{"kit", "total", "count"}]}: one total for each
    `kit` name that two or more items share (a camera and its lens), when every one of them has a price.
    A change is {name, url, link, kit, emoji, price, stock, old} with old None the first time. `link` is set only for
    a page on the home network (the car tracker's, http): a phone outside cannot open that, so the card points at the
    seller's page the offer names. For an `appears` item the price is None and stock is "listed": a change once,
    the first time the page shows the text. A page without it says nothing, before or after (a consent page or a
    redesign reads the same as a removal). A page that cannot be read (blocked, cooling down, budget spent, no price
    on it) changes nothing and keeps the stored figures. Nothing is stored here: the caller posts the card and then
    calls `save`, so a failed send is reported again next time."""
    changes, kits = [], {}
    for it in s.get("price_watch") or []:
        key = f"pricewatch:{it.url}"
        row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        old = json.loads(row[0]) if row else None
        now = None
        try:
            page = fetcher.get(it.url)
            if page.status != 200:
                log.warning("price watch: %s not read (HTTP %s)", it.name, page.status)
            elif it.get("appears"):
                if re.search(it.appears, page.text, re.I):
                    now = {"price": None, "stock": "listed", "link": None}
            elif not (now := read(page.text)):
                log.warning("price watch: no SGD price read for %s (HTTP %s)", it.name, page.status)
        except (Blocked, LimitError) as ex:
            log.warning("price watch: %s not read: %s", it.name, ex)
        if now and old and not now["stock"]:
            now["stock"] = old["stock"]   # a read with no stock status (meta tags only) never replaces a stated one
        if it.get("kit"):
            kits.setdefault(it.kit, []).append(now["price"] if now else old["price"] if old else None)
        if now and (old is None or old["price"] != now["price"] or old["stock"] != now["stock"]):
            changes.append({"name": it.name, "url": it.url, "emoji": it.get("emoji"), "kit": it.get("kit"),
                            "price": now["price"], "stock": now["stock"],
                            "link": None if it.url.startswith("https://") else now["link"], "old": old, "date": today})
    return {"changes": changes,
            "totals": [{"kit": k, "total": sum(p), "count": len(p)} for k, p in kits.items() if len(p) > 1 and all(p)]}


def save(db, changes: list[dict]) -> None:
    for c in changes:
        db.execute("INSERT OR REPLACE INTO kv(key, value) VALUES(?,?)",
                   (f"pricewatch:{c['url']}", json.dumps({k: c[k] for k in ("price", "stock", "date")})))

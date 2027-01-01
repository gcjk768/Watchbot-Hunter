"""Things the owner is thinking of buying (config `price_watch`): one dealer page each, read once a day through
the polite fetcher (terms, robots.txt, per-domain gap, daily budget). The last price and stock status are kept in
kv, and the caller posts a card only when one of them changed, or when an item is tracked for the first time.
"""
from __future__ import annotations

import json
import logging

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from .ratelimit import LimitError
from .sources.retail import _num, _offers
from .web import Blocked

log = logging.getLogger(__name__)


def read(page_html: str) -> dict | None:
    """{"price": SGD price, "stock": "InStock" | "OutOfStock" | ... | ""} from the page's JSON-LD offer.
    None when the page states no SGD price: a currency is never guessed."""
    for sc in HTMLParser(page_html).css('script[type="application/ld+json"]'):
        try:
            data = json.loads(sc.text() or "")
        except ValueError:
            continue
        for o in _offers(data):
            price = _num(o.get("price") or o.get("lowPrice"))
            if price and str(o.get("priceCurrency", "")).upper() == "SGD":
                return {"price": price, "stock": str(o.get("availability") or "").rstrip("/").rsplit("/", 1)[-1]}
    return None


def check(s, db, fetcher, today: str) -> dict:
    """Read every tracked page. Returns {"changes": [...], "total": sum of all current prices or None, "count": n}.
    A change is {name, url, emoji, price, stock, old} with old None the first time. A page that cannot be read
    (blocked, cooling down, budget spent, no price on it) changes nothing and keeps the stored figures. Nothing is
    stored here: the caller posts the card and then calls `save`, so a failed send is reported again next time."""
    items = s.get("price_watch") or []
    changes, prices = [], []
    for it in items:
        key = f"pricewatch:{it.url}"
        row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        old = json.loads(row[0]) if row else None
        now = None
        try:
            page = fetcher.get(it.url)
            now = read(page.text) if page.status == 200 else None
            if not now:
                log.warning("price watch: no SGD price read for %s (HTTP %s)", it.name, page.status)
        except (Blocked, LimitError) as ex:
            log.warning("price watch: %s not read: %s", it.name, ex)
        if not now:
            prices.append(old["price"] if old else None)
            continue
        prices.append(now["price"])
        if old is None or old["price"] != now["price"] or old["stock"] != now["stock"]:
            changes.append({"name": it.name, "url": it.url, "emoji": it.get("emoji"), **now, "old": old, "date": today})
    return {"changes": changes, "total": sum(prices) if prices and all(prices) else None, "count": len(items)}


def save(db, changes: list[dict]) -> None:
    for c in changes:
        db.execute("INSERT OR REPLACE INTO kv(key, value) VALUES(?,?)",
                   (f"pricewatch:{c['url']}", json.dumps({k: c[k] for k in ("price", "stock", "date")})))

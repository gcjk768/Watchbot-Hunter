"""A Singapore dealer's own product feed: the WooCommerce Store API its shop front reads (public JSON, no key).

One sweep of the catalogue per collect, a hundred products a page, through the polite fetcher (terms verdict,
robots.txt, per-domain gap, daily budget, 403/429 cooldown). Every watched reference is then matched locally, so a
dealer costs a handful of requests a day however long the watchlist is. Only dealers marked `terms: allowed` and
`feed: woo` in rules.yaml are read (collect.py).
"""
from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime
from urllib.parse import urlparse

from ..ratelimit import LimitError
from ..web import Blocked
from .base import Listing, condition_from_text, detect_set, detect_year, mentions_ref, names_another_ref

log = logging.getLogger(__name__)
FIELDS = "id,name,permalink,prices,is_in_stock,sku,categories,attributes,description"
PER_PAGE = 100
MAX_PAGES = 30          # ponytail: 3,000 products a dealer; raise it when a dealer's priced stock outgrows that
MIN_PRICE = 500         # in the dealer's currency: below this it is a strap, a deposit or a typing slip, not a watch
TAGS = re.compile(r"<[^>]+>")
USED = re.compile(r"\bused\b|pre[\s-]*owned", re.I)


def slug(url: str) -> str:
    """The last path segment of a product link: a WooCommerce product slug is unique within its shop."""
    return urlparse(url or "").path.rstrip("/").rsplit("/", 1)[-1].lower()


def _attrs(it: dict) -> dict[str, str]:
    """Attribute name (lower case) -> its terms joined: {"new or used": "Used", "full set": "Yes, ..."}."""
    out = {}
    for a in it.get("attributes") or []:
        terms = ", ".join(t.get("name") or "" for t in a.get("terms") or [] if isinstance(t, dict))
        if a.get("name") and terms:
            out[html.unescape(a["name"]).strip().lower()] = html.unescape(terms)
    return out


def feed_condition(at: dict, name: str, cats: str) -> str | None:
    """The dealer's own words, most structured first: the New or Used attribute, the Condition attribute, the
    product name ("New ...", "Preowned ...", "Mint ..."), then a category such as "Submariner Used"."""
    nu = (at.get("new or used") or "").strip().lower()
    graded = condition_from_text(at.get("condition") or "")
    if nu == "new":
        return "new"
    if nu:
        return graded if graded in ("excellent", "good") else "good"
    if c := graded or condition_from_text(name):
        return c
    if re.match(r"\W*new\b", name, re.I):
        return "new"
    if USED.search(cats):
        return "good"
    return "new" if re.search(r"\bnew\b", cats, re.I) else None


def _yes_no(v: str | None) -> bool | None:
    v = (v or "").strip().lower()
    return True if v.startswith("yes") else False if v.startswith("no") else None


def feed_set(at: dict, text: str) -> bool | None:
    """Box and papers: the Full Set attribute, else box and certificate both stated, else the usual words."""
    full, box, cert = _yes_no(at.get("full set")), _yes_no(at.get("original box")), _yes_no(at.get("original certificate"))
    if full is not None:
        return full
    if box is False or cert is False:
        return False
    if box and cert:
        return True
    return detect_set(text)


def parse_product(it: dict, ref: dict, domain: str, now_year: int, dealer: str = "") -> Listing | None:
    """One Store API product -> Listing, or None when it is not this reference, not in stock or not priced."""
    if not isinstance(it, dict) or it.get("is_in_stock") is False:
        return None
    name, at = html.unescape(it.get("name") or ""), _attrs(it)
    desc = " ".join(TAGS.sub(" ", html.unescape(it.get("description") or "")).split())
    model_no = re.search(r"Model number\s*:?\s*([^:]{0,100})", desc, re.I)   # the dealer's own words, up to the next field
    # each field on its own: joined, a stock code after a reference would read as a longer, different reference
    fields = (name, it.get("sku") or "", at.get("reference", ""), model_no.group(1) if model_no else "")
    if not any(mentions_ref(t, ref["ref"], ref.get("aliases") or ()) for t in fields):
        return None
    if names_another_ref(name, ref["ref"], ref.get("aliases") or ()):   # the name wins over a mistyped model number line
        return None
    prices = it.get("prices") or {}
    try:
        price = int(prices["price"]) / 10 ** int(prices.get("currency_minor_unit") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    if price < MIN_PRICE:
        return None
    cats = " ".join(html.unescape(c.get("name") or "") for c in it.get("categories") or [] if isinstance(c, dict))
    dated = re.search(r"\bDated\s*:?\s*(.{0,24})", desc, re.I)
    year = (detect_year(at.get("date of purchase") or "", now_year) or detect_year(dated.group(1) if dated else "", now_year)
            or detect_year(name, now_year))
    return Listing(
        source=domain, source_id=str(it.get("id")), ref=ref["ref"], title=name, price=price,
        currency=prices.get("currency_code") or "SGD", url=it.get("permalink") or "", site=domain,
        condition=feed_condition(at, name, cats),
        condition_text=" · ".join(x for x in (at.get("new or used"), at.get("condition")) if x),
        year=year, full_set=feed_set(at, f"{name} {desc}"), seller_type="dealer", seller_name=dealer or domain,
        seller_country="SG", item_country="SG", text=desc[:500])


class Woo:
    """The listing source collect.py loops over: `search(ref)` like the eBay source, `source` is the dealer's domain."""

    def __init__(self, fetcher, domain: str, d: dict):
        self.f, self.source, self.d = fetcher, domain, d
        self.note = ""
        self._items: list[dict] | None = None
        self._complete = False

    def _url(self, page: int) -> str:
        q = f"per_page={PER_PAGE}&page={page}&_fields={FIELDS}"
        if self.d.get("feed_query"):
            q += "&" + self.d["feed_query"]
        return f"https://{self.source}/wp-json/wc/store/v1/products?{q}"

    def _sweep(self) -> None:
        """Read the catalogue once. Never raises: a block, a cooldown or a spent budget ends the sweep with a note
        and `complete` stays False, so collect.py does not mistake the unread products for sold ones."""
        self._items = []
        for page in range(1, MAX_PAGES + 1):
            try:
                p = self.f.get(self._url(page))
            except (Blocked, LimitError) as ex:
                self.note = f"stopped at page {page}: {ex}"
                return
            rows = None
            if p.status == 200 and p.text.lstrip()[:1] == "[":
                try:
                    rows = json.loads(p.text)
                except ValueError:
                    rows = None
            elif p.status == 200:
                # a page of HTML where the feed should be is a challenge or a login wall: rest the host, no retry
                self.f.lim.trip("web", urlparse(p.url).hostname or self.source, "product feed answered with a web page")
            if not isinstance(rows, list):
                self.note = f"stopped at page {page}: HTTP {p.status}, not the product feed"
                return
            self._items += rows
            if len(rows) < PER_PAGE:
                self._complete = True
                return
        self.note = f"stopped after {MAX_PAGES} pages, the catalogue is longer"

    def search(self, ref: dict) -> tuple[list[Listing], bool, int]:
        if self._items is None:
            self._sweep()
        year = datetime.now().year
        out = [l for l in (parse_product(it, ref, self.source, year, self.d.get("name") or "") for it in self._items or []) if l]
        return out, self._complete, len(out)

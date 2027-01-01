"""The two claude -p jobs: daily discovery (web search for Singapore listings and news) and the daily lesson."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date, timedelta
from urllib.parse import urlparse

from . import claude, collect, refs as refsmod, region, textcheck, vault, web
from .sources.base import Listing, mentions_ref, norm_ref

FOREIGN_LOCALE = re.compile(r"/(?:(?!sg-)[a-z]{2}-(?!sg/)[a-z]{2})(?:/|$)", re.I)   # /en-my/, /en-vn/: another country's price
CATEGORY_PARTS = {"brand", "brands", "category", "categories", "product-category", "search", "q", "tag", "tags"}
PRODUCT_PARTS = {"product", "products", "p", "itm", "item"}
PRE_OWNED = re.compile(r"pre[\s_-]*owned|certified|\bcpo\b|second[\s_-]*hand|\bused\b", re.I)


def names_ref(url: str, ref: dict) -> bool:
    """The link names this exact reference and is not another country's locale. Enough for a retail page."""
    return bool(url) and not FOREIGN_LOCALE.search(url) and mentions_ref(url, ref["ref"], ref.get("aliases") or ())


def buyable(url: str, ref: dict) -> bool:
    """A discovered link is kept only when it is one watch's own page for this exact reference in Singapore: the URL
    names the reference, is not another country's locale, and is not a brand, category, collection or search page
    (those list many watches and quote the cheapest one)."""
    if not names_ref(url, ref):
        return False
    parts = [p for p in urlparse(url).path.lower().split("/") if p]
    if not parts or CATEGORY_PARTS & set(parts) or (len(parts) > 1 and parts[-2] == "collections"):
        return False
    # a last segment that is nothing but the reference is the shop's page for the model, unless the path says product
    names = {norm_ref(r) for r in (ref["ref"], *(ref.get("aliases") or ()))}
    return norm_ref(parts[-1]) not in names or bool(PRODUCT_PARTS & set(parts))


def _dealers(s) -> dict:
    return (s.rules or {}).get("sg_dealers") or {}


def is_listing(s, url: str, title: str, ref: dict) -> bool:
    """One watch's own page for this reference and an offer on the secondary market. An authorised dealer's price
    for a new watch is the retail price (it belongs in `retail`), so only its pre owned pages count."""
    if not buyable(url, ref):
        return False
    host = web.host_of(url)
    return not any(d.get("authorised") and web.matches(host, [domain]) and not PRE_OWNED.search(f"{url} {title}")
                   for domain, d in _dealers(s).items())


def feed_hosts(s) -> list[str]:
    """Dealers whose own product feed collect.py reads: discovery leaves them alone."""
    return [domain for domain, d in _dealers(s).items() if d.get("feed") and d.get("terms") == "allowed"]


def no_fetch_hosts(s) -> list[str]:
    """Hosts discovery may quote from a search result but must never open: the never_fetch list, every source whose
    terms are not confirmed as allowing automated access, and the dealers whose terms forbid it."""
    sources = (s.rules or {}).get("sources") or {}
    out = list(s.never_fetch_domains)
    for source, hosts in web.TERMS_HOSTS.items():
        if (sources.get(source) or {}).get("verdict", "unverified") != "allowed":
            out += hosts
    out += [domain for domain, d in _dealers(s).items() if d.get("terms") == "forbidden"]
    return list(dict.fromkeys(out))


def priority_refs(db, watched: list[dict], n: int) -> list[str]:
    """The references discovery searches first today: the ones it was sent to longest ago, so the whole watchlist
    is covered every few days instead of the same popular references every day."""
    tried = {r["key"].split(":", 1)[1]: r["value"] for r in db.execute(
        "SELECT key, value FROM kv WHERE key LIKE 'discover_tried:%'")}
    return [r["ref"] for r in sorted(watched, key=lambda r: tried.get(r["ref"], ""))[:n]]


def prune(s, db, today: str) -> dict:
    """Close discovery's own rows that should not count as open listings: the ones that are not one watch's page
    under today's rules ('not a listing', also left out of the market value), and the ones no search has shown
    again for run.discover_stale_days ('not seen'). Feed and eBay rows are never touched: they end through
    collect.mark_missing. A row that turns up again is reopened by collect.upsert."""
    known = {r["ref"]: r for r in refsmod.watched(db)}
    feeds = feed_hosts(s)
    cutoff = (date.fromisoformat(today) - timedelta(days=s.run.get("discover_stale_days", 90))).isoformat()
    out = {"not a listing": 0, "not seen": 0}
    for r in db.execute("SELECT id, ref, url, title, last_seen, price_sgd FROM listings WHERE source='discover' "
                        "AND ended_at IS NULL").fetchall():
        url = r["url"] or ""
        ref = known.get(r["ref"]) or {"ref": r["ref"]}
        if not web.matches(web.host_of(url), feeds) and not is_listing(s, url, r["title"] or "", ref):
            label = "not a listing"
        elif (r["last_seen"] or "") < cutoff:
            label = "not seen"
        else:
            continue
        db.execute("UPDATE listings SET ended_at=?, end_label=? WHERE id=?", (r["last_seen"], label, r["id"]))
        db.execute("INSERT INTO listing_events(listing_id, date, kind, old, label) VALUES(?,?,'ended',?,?)",
                   (r["id"], today, r["price_sgd"], label))
        out[label] += 1
    return out


log = logging.getLogger(__name__)
TOPICS = ["reading a reference number", "box and papers and why sets sell faster", "service intervals and costs",
          "authorised dealer, grey market and pre owned", "warning signs of a fake and how to get a watch checked",
          "liquidity: which references sell fast in Singapore", "condition grades: unworn, excellent, good",
          "selling channels and their fees in Singapore", "retail price increases and what they do to used prices",
          "GST and when trading becomes taxable income", "bracelets, stretch and polishing", "discontinued references"]


def _prompt(s, name: str) -> tuple[str, dict]:
    p = s.root / "prompts"
    return str(p / f"{name}_system.md"), json.loads((p / f"{name}_schema.json").read_text(encoding="utf-8"))


def discover(s, db, lim, today: str) -> dict:
    """One web search call for the watched references, the ones searched longest ago first. Listings pass the
    one-watch-page rule and the Singapore filter, news is stored once.
    Returns {"listings": kept, "dropped": not Singapore, "skipped": not a listing, "news": [new rows], "note": run_note}."""
    system, schema = _prompt(s, "discover")
    watched = refsmod.watched(db)
    feeds, no_fetch = feed_hosts(s), no_fetch_hosts(s)
    first = priority_refs(db, watched, s.run.get("discover_priority_refs", 25))
    stdin = {"today": today, "country": "Singapore",
             "refs": [{"brand": r["brand"], "model": r["model"], "ref": r["ref"], "aliases": r["aliases"]} for r in watched],
             "priority_refs": first,
             "allowed_domains": [".sg sites", "ebay.com.sg", *(d for d in _dealers(s) if d not in feeds)],
             "skip_domains": feeds,
             "never_fetch_domains": no_fetch,
             "refs_need_retail": [r["ref"] for r in watched if not r["retail_sgd"]],
             "already_done": vault.recent(1500)}
    out = claude.call(s, lim, system, stdin, schema, web=True, model=s.claude.discover_model, no_fetch=no_fetch)
    for ref in first:   # only after a call that answered: a failed run keeps its turn
        db.execute("INSERT OR REPLACE INTO kv(key, value) VALUES(?,?)", (f"discover_tried:{ref}", today))
    known = {r["ref"]: r for r in watched}
    found, skipped = [], 0
    for x in out.get("listings") or []:
        if x.get("ref") not in known or not x.get("price"):
            continue
        url = x.get("url") or ""
        if web.matches(web.host_of(url), feeds) or not is_listing(s, url, x.get("title") or "", known[x["ref"]]):
            skipped += 1
            continue
        sid = hashlib.sha1(f"{x['ref']}|{x.get('url') or x.get('title')}".encode()).hexdigest()[:16]
        found.append(Listing(source="discover", source_id=sid, ref=x["ref"], title=x.get("title") or "",
                             price=float(x["price"]), currency=x.get("currency") or "SGD", url=x.get("url") or "",
                             site=x.get("site") or "", condition=x.get("condition"), year=x.get("year"),
                             full_set=x.get("full_set"), seller_type=x.get("seller_type"),
                             seller_country=x.get("seller_country"), item_country=x.get("seller_country"),
                             from_search=bool(x.get("from_search"))))
    kept, dropped = region.keep_sg(found, s)
    for l in kept:
        collect.upsert(db, l, today)
    for x in out.get("retail") or []:   # brand new list price: only for refs without one, only from a page naming the ref
        r = known.get(x.get("ref"))
        if r and not r["retail_sgd"] and (x.get("price_sgd") or 0) > 0 and names_ref(x.get("url") or "", r):
            db.execute("UPDATE refs SET retail_sgd=?, retail_url=?, retail_date=? WHERE ref=?",
                       (float(x["price_sgd"]), x["url"], today, r["ref"]))
    news = []
    for n in out.get("news") or []:
        if n.get("url") and db.execute("INSERT OR IGNORE INTO news(ref_or_brand, headline, gist, url, date, found_at) "
                                       "VALUES(?,?,?,?,?,?)", (n["ref_or_brand"], textcheck.undash(n["headline"]),
                                                               textcheck.undash(n["gist"]), n["url"], n.get("date"),
                                                               today)).rowcount:
            news.append(n)
    return {"listings": len(kept), "dropped": len(dropped), "skipped": skipped, "news": news,
            "note": out.get("run_note", "")}


def lesson(s, db, lim, today: str) -> dict:
    """Next topic in the rotation, deeper each cycle. Raises claude.ClaudeFailure or ValueError (rule check)."""
    system, schema = _prompt(s, "lesson")
    n = db.execute("SELECT COUNT(*) FROM lessons").fetchone()[0]
    topic, cycle = TOPICS[n % len(TOPICS)], n // len(TOPICS) + 1
    refs = [{"brand": r["brand"], "model": r["model"], "ref": r["ref"], "retail_sgd": refsmod.retail_now(r)}
            for r in refsmod.watched(db)]
    fees = {k: v for k, v in s.costs.sell_fees_pct.items()}
    numbers = [cycle, s.costs.authentication_sgd, s.rules.get("tax", {}).get("gst_rate_pct", {}).get("value", 9),
               *[r["retail_sgd"] for r in refs if r["retail_sgd"]], *fees.values(),
               *s.costs.service_reserve_sgd.__dict__.values()]
    numbers = [f"{x:,.0f}" if isinstance(x, float) else str(x) for x in numbers]
    # Reference numbers and model names (126610LN, Black Bay 58) are facts the bot itself supplies, so the lesson may
    # quote their digits; only invented prices, fees and counts are rejected by the rule check.
    numbers += [str(r[f]) for r in refs for f in ("ref", "model", "brand") if any(c.isdigit() for c in str(r[f]))]
    stdin = {"topic": topic, "cycle": cycle, "references": refs, "sell_fees_pct": fees,
             "service_reserve_sgd": dict(s.costs.service_reserve_sgd.items()),
             "authentication_sgd": s.costs.authentication_sgd, "allowed_numbers": numbers,
             "already_taught": [r[0] for r in db.execute("SELECT title FROM lessons ORDER BY id DESC LIMIT 30")]}
    out = claude.call(s, lim, system, stdin, schema)
    out = {k: textcheck.undash(v) for k, v in out.items()}
    bad = [p for k in ("title", "body", "action") for p in textcheck.problems(out[k], numbers)]
    if bad:
        raise ValueError("lesson failed the rule check: " + "; ".join(bad))
    db.execute("INSERT INTO lessons(topic, cycle, title, body_json, posted_at) VALUES(?,?,?,?,?)",
               (topic, cycle, out["title"], json.dumps(out, ensure_ascii=False), today))
    return {**out, "topic": topic, "cycle": cycle}



def ask(s, db, lim, question: str, context: str) -> str:
    """One question about the owner's own tracker data (listings, market values, deals). Claude answers from `context`
    only; the same rule check as the lesson applies (no figure that is not in the data, no promises, no links).
    Raises claude.ClaudeFailure or ValueError (rule check)."""
    system, schema = _prompt(s, "ask")
    out = claude.call(s, lim, system, {"question": question[:500], "data": context[:9000]}, schema, bucket="ask")
    answer = textcheck.undash(out["answer"])
    bad = textcheck.problems(answer, [context, question])
    if bad:
        raise ValueError("answer failed the rule check: " + "; ".join(bad))
    return answer

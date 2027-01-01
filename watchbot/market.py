"""Market value per reference from Singapore asking prices, and the deal maths after every cost.

Market value = trimmed median of the asking prices (SGD) seen in the last comparables_days, times
asking_to_sale_discount, since asks sit above what watches actually sell for. Labelled "market" with at least
min_comparables asks, "thin" below that (shown, never used for deals).

New and unworn watches ask 10 to 25 percent more than worn ones of the same reference (measured on the stored
asks, 2027-01-01), so each reference also gets a value per class, "new" and "used", and a listing is judged
against its own class only.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from statistics import median, quantiles

from . import refs as refsmod

SURELY_NEW = re.compile(r"\b(brand[\s-]*new|unworn|never[\s-]*worn|nos|new\s+old\s+stock|bnib|unused|sealed|stickered)\b")
USED_WORDS = re.compile(r"\b(used|pre[\s-]*owned|worn|mint|excellent|good|fair|second[\s-]*hand|lnib)\b"
                        r"|\b(like|almost|as|near|nearly)[\s-]*new\b")


def cond_class(condition: str | None) -> str | None:
    """'new' or 'used' from a listing's condition words, None when they do not say. The sources write it freely
    (new, unworn, mint, lnib, pre-owned ...): an unworn watch is new whatever else is said, "like new" and "mint"
    are worn watches, and a bare "new" counts only when no used word stands beside it."""
    c = (condition or "").strip().lower()
    if SURELY_NEW.search(c):
        return "new"
    if USED_WORDS.search(c):
        return "used"
    return "new" if re.search(r"\bnew\b", c) else None


def trimmed_median(prices: list[float], trim_pct: float) -> float:
    p = sorted(prices)
    k = int(len(p) * trim_pct / 100)
    return median(p[k:len(p) - k] if len(p) > 2 * k else p)


def spread_pct(prices: list[float]) -> float | None:
    """How far apart the asks sit: the middle half's width as a percentage of the median. None under four asks."""
    if len(prices) < 4:
        return None
    q1, mid, q3 = quantiles(prices, n=4)
    return round((q3 - q1) / mid * 100, 1) if mid else None


def values(s, db, today: str) -> dict[str, dict]:
    """Compute and store today's values for every watched reference.
    ref -> {value, label, n, spread_pct, move_pct, by: {"new": {value, label, n, spread_pct}, "used": {...}}}.
    The top level is every ask together (what the market card shows); `by` holds the classes deals are judged on."""
    since = (date.fromisoformat(today) - timedelta(days=s.run.comparables_days)).isoformat()
    week_ago = (date.fromisoformat(today) - timedelta(days=7)).isoformat()
    out = {}
    for r in refsmod.watched(db):
        rows = db.execute("SELECT price_sgd, condition FROM listings WHERE ref=? AND price_sgd>0 AND last_seen>=? "
                          "AND COALESCE(end_label, '')<>'not a listing'", (r["ref"], since)).fetchall()
        if not rows:
            continue
        groups: dict[str, list[float]] = {"any": [row[0] for row in rows]}
        for price, condition in rows:
            if k := cond_class(condition):
                groups.setdefault(k, []).append(price)
        g = {}
        for k, prices in groups.items():
            value = round(trimmed_median(prices, s.run.trim_pct) * s.run.asking_to_sale_discount)
            label = "market" if len(prices) >= s.run.min_comparables else "thin"
            db.execute("INSERT OR REPLACE INTO market_daily(ref, date, condition, set_type, value_sgd, label, "
                       "n_comparables) VALUES(?,?,?,'any',?,?,?)", (r["ref"], today, k, value, label, len(prices)))
            g[k] = {"value": value, "label": label, "n": len(prices), "spread_pct": spread_pct(prices)}
        prev = db.execute("SELECT value_sgd FROM market_daily WHERE ref=? AND date<=? AND label='market' "
                          "AND condition='any' ORDER BY date DESC LIMIT 1", (r["ref"], week_ago)).fetchone()
        move = round((g["any"]["value"] / prev[0] - 1) * 100, 1) if prev and prev[0] else None
        out[r["ref"]] = {**g.pop("any"), "move_pct": move, "by": g}
    return out


def basis(s, m: dict | None, listing: dict) -> tuple[dict, str] | None:
    """The asks one listing may be judged against, and their name for the card: its own class when the listing
    says new or used, every ask when it does not. None unless that group is solid: at least min_comparables asks
    that sit close enough together (run.max_spread_pct) to be one market and not a mix of variants."""
    if not m:
        return None
    cls = cond_class(listing.get("condition"))
    g = m["by"].get(cls) if cls else m
    if not g or g["label"] != "market":
        return None
    if g["spread_pct"] is not None and g["spread_pct"] > s.run.get("max_spread_pct", 20):
        return None
    return g, cls or ""


def value_for(m: dict | None, listing: dict) -> float | None:
    """The market value a listing card compares with: its class's value when that is solid, else every ask's."""
    if not m:
        return None
    g = m["by"].get(cond_class(listing.get("condition")) or "")
    g = g if g and g["label"] == "market" else m
    return g["value"] if g["label"] == "market" else None


def evaluate(s, listing: dict, ref: dict, market_value: float) -> dict:
    """Landed cost, best exit channel and net result for one listing. All SGD."""
    c, p = s.costs, listing["price_sgd"]
    raw = json.loads(listing.get("raw_json") or "{}")
    ship = raw.get("shipping")
    ship_sgd = ship * p / listing["price"] if ship and listing.get("price") else c.local_delivery_sgd
    age = date.today().year - listing["year"] if listing.get("year") else None
    needs_service = raw.get("service_record") is not True and (age is None or age >= s.run.service_age_years)
    reserve = c.service_reserve_sgd.get(ref.get("brand") or "", c.service_reserve_sgd.default) if needs_service else 0
    costs = {"price": p, "delivery": round(ship_sgd), "payment": round(p * c.payment_fee_pct / 100),
             "insurance": round(p * c.insurance_pct / 100), "authentication": c.authentication_sgd, "service": reserve}
    landed = sum(costs.values())
    exits = {}
    for ch in s.me.sell_channel:
        sale = market_value * (1 - c.dealer_buyback_discount_pct / 100) if ch == "dealer_buyback" else market_value
        exits[ch] = sale * (1 - c.sell_fees_pct.get(ch, 0) / 100)
    channel = max(exits, key=exits.get)
    net = exits[channel] - landed
    flags = []
    if p < market_value * (1 - s.run.too_good_pct / 100):
        flags.append("too good: far below market, a warning sign")
    if listing.get("full_set") == 0:
        flags.append("watch only, no box and papers")
    if listing.get("seller_type") == "private":
        fb = json.loads(listing.get("feedback_json") or "{}")
        if fb.get("score", 0) < 10:
            flags.append("private seller with little feedback")
    return {"landed": round(landed), "costs": costs, "channel": channel, "exit": round(exits[channel]),
            "net": round(net), "margin_pct": round(net / landed * 100, 1), "flags": flags,
            "below_market_pct": round((1 - p / market_value) * 100, 1)}


def find_deals(s, db, mv: dict[str, dict]) -> list[dict]:
    """Open listings seen in the last 3 days that clear the margin and profit floors against a solid market value
    of their own class (`basis`), best first. Too good to be true listings are kept so the card can warn about them."""
    out = []
    for r in refsmod.watched(db):
        m = mv.get(r["ref"])
        if not m:
            continue
        for l in db.execute("SELECT * FROM listings WHERE ref=? AND ended_at IS NULL AND price_sgd>0 "
                            "AND last_seen>=date('now', '-3 day')", (r["ref"],)):
            l = dict(l)
            b = basis(s, m, l)
            if not b:
                continue
            e = evaluate(s, l, r, b[0]["value"])
            if e["net"] >= s.me.min_net_profit_sgd and e["margin_pct"] >= s.me.min_net_margin_pct:
                out.append({"listing": l, "ref": r, "market": b[0]["value"], "basis": b[1], "asks": b[0]["n"], **e})
    return sorted(out, key=lambda d: d["margin_pct"], reverse=True)


def new_deals(db, deals: list[dict], run_id: str, today: str) -> list[dict]:
    """Only deals never alerted before (one row per listing in the deals table), recorded as they pass."""
    fresh = []
    for d in deals:
        lid = d["listing"]["id"]
        if db.execute("SELECT 1 FROM deals WHERE listing_id=?", (lid,)).fetchone():
            continue
        db.execute("INSERT INTO deals(listing_id, run_id, costs_json, score, flags_json, label, created_at) "
                   "VALUES(?,?,?,?,?,?,?)", (lid, run_id, json.dumps(d["costs"]), d["margin_pct"],
                                             json.dumps(d["flags"]), "asking", today))
        fresh.append(d)
    return fresh


def trend(db, ref: str, today: str, days: int = 30) -> dict | None:
    """Latest solid market value against the one `days` ago (else the oldest we hold). None until two dated values exist."""
    rows = db.execute("SELECT date, value_sgd FROM market_daily WHERE ref=? AND label='market' AND condition='any' "
                      "AND date<=? ORDER BY date", (ref, today)).fetchall()
    if len(rows) < 2:
        return None
    cutoff = (date.fromisoformat(today) - timedelta(days=days)).isoformat()
    old = next((r for r in reversed(rows) if r[0] <= cutoff), rows[0])
    new = rows[-1]
    if old[0] == new[0] or not old[1]:
        return None
    return {"since": old[0], "old": old[1], "new": new[1], "pct": round((new[1] / old[1] - 1) * 100, 1)}


def focus(s, db, mv: dict[str, dict], today: str) -> list[dict]:
    """Per focus model: its watched refs with market, retail premium and trend, plus the cheapest open listing."""
    out = []
    for f in s.get("focus") or []:
        if f.get("refs"):
            by = {r["ref"]: r for r in refsmod.watched(db)}
            rs = [by[x] for x in f.refs if x in by]
        else:
            rs = [r for r in refsmod.watched(db) if r["brand"] == f.brand and f.match.lower() in (r["model"] or "").lower()]
        rows = []
        for r in rs:
            m = mv.get(r["ref"])
            value = m["value"] if m and m["label"] == "market" else None
            base = refsmod.retail_now(r)
            rows.append({"ref": r, "market": value, "n": m["n"] if m else 0, "trend": trend(db, r["ref"], today),
                         "premium_pct": round((value / base - 1) * 100, 1) if value and base else None})
        cheapest = None
        if rs:
            q = ",".join("?" * len(rs))
            l = db.execute(f"SELECT * FROM listings WHERE ref IN ({q}) AND ended_at IS NULL AND price_sgd>0 "
                           "AND last_seen>=date('now', '-3 day') ORDER BY price_sgd LIMIT 1", [r["ref"] for r in rs]).fetchone()
            if l:
                cheapest = dict(l)
        out.append({"title": f.title, "refs": rows, "cheapest": cheapest})
    return out

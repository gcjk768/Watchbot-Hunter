"""The reference table: facts and retail for every watched reference, seeded from refdata.yaml."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from . import config

REFDATA = Path(__file__).resolve().parent / "refdata.yaml"
RETAIL_FACTS = ("retail_confidence", "retail_note", "retail_fixed")


def refdata() -> dict:
    return yaml.safe_load(REFDATA.read_text(encoding="utf-8")) or {}


def seed(db, s) -> int:
    """Insert every watchlist reference once, and return how many were new. For one that is already in the table,
    a retail figure in refdata.yaml dated later than the table's replaces it (a source that moved, a price looked up
    by hand). A figure retail.py has refreshed since carries a later date and is never overwritten."""
    data, n = refdata(), 0
    for w in config.watchlist(s):
        d = data.get(w["ref"], {})
        row = db.execute("SELECT retail_date, facts_json FROM refs WHERE ref=?", (w["ref"],)).fetchone()
        if row and not (d.get("retail_date") and (row["retail_date"] or "") < d["retail_date"]):
            continue
        facts = {**(json.loads(row["facts_json"] or "{}") if row else {}), **(d.get("facts") or {})}
        for k in RETAIL_FACTS:
            facts.pop(k, None)
            if d.get(k):
                facts[k] = d[k]
        retail = (json.dumps(facts, ensure_ascii=False), d.get("retail_sgd"), d.get("retail_url"), d.get("retail_date"))
        if row:
            db.execute("UPDATE refs SET facts_json=?, retail_sgd=?, retail_url=?, retail_date=? WHERE ref=?",
                       (*retail, w["ref"]))
            continue
        db.execute("INSERT INTO refs(ref, brand, model, facts_json, retail_sgd, retail_url, retail_date, aliases_json, "
                   "watched) VALUES(?,?,?,?,?,?,?,?,1)",
                   (w["ref"], w["brand"] or d.get("brand", ""), w["model"] or d.get("model", ""), *retail,
                    json.dumps(d.get("aliases") or [])))
        n += 1
    return n


def get(db, ref: str) -> dict | None:
    r = db.execute("SELECT * FROM refs WHERE ref=?", (ref,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["facts"] = json.loads(d.pop("facts_json") or "{}")
    d["aliases"] = json.loads(d.pop("aliases_json") or "[]")
    return d


def retail_now(ref: dict | None) -> float | None:
    """The list price a verdict may rest on (a percentage, a colour, a sort place, a lesson). None for a dated
    estimate (retail_fixed): a card shows that one with its year, and nothing is measured against it."""
    ref = ref or {}
    return None if (ref.get("facts") or {}).get("retail_fixed") else ref.get("retail_sgd")


def watched(db) -> list[dict]:
    return [get(db, r["ref"]) for r in db.execute("SELECT ref FROM refs WHERE watched=1 ORDER BY rowid")]


def add(db, ref: str, brand: str = "", model: str = "") -> bool:
    d = refdata().get(ref, {})
    cur = db.execute("UPDATE refs SET watched=1 WHERE ref=?", (ref,)).rowcount
    if cur:
        return True
    db.execute("INSERT INTO refs(ref, brand, model, facts_json, retail_sgd, retail_url, retail_date, aliases_json, watched) "
               "VALUES(?,?,?,?,?,?,?,?,1)", (ref, brand or d.get("brand", ""), model or d.get("model", ""),
                                             json.dumps({**(d.get("facts") or {}), **{k: d[k] for k in RETAIL_FACTS if d.get(k)}},
                                                        ensure_ascii=False), d.get("retail_sgd"), d.get("retail_url"),
                                             d.get("retail_date"), json.dumps(d.get("aliases") or [])))
    return True


def remove(db, ref: str) -> bool:
    return db.execute("UPDATE refs SET watched=0 WHERE ref=?", (ref,)).rowcount > 0

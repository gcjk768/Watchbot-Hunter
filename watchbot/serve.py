"""The container: APScheduler jobs (daily collect, discovery, lesson and market card; new deals, price drops and new
listings post when a run finds them) and the Telegram command listener. Every job opens its own SQLite connection, logs to the vault, and alerts the admin
chat on failure instead of crashing."""
from __future__ import annotations

import logging
import threading
import time
from functools import wraps

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import cards, market, refs as refsmod, vault
from .alerts import Alerts
from .telegram import Telegram

log = logging.getLogger(__name__)
BUTTONS = [("🔄 Run again", "watchlistings"), ("💎 Deals", "watchdeals"), ("📈 Market", "watchmarket"), ("🎯 Focus", "watchfocus"), ("📰 News", "watchnews")]
CALLBACKS = {"watchlistings", "watchmarket", "watchfocus", "watchnews", "watchbuy", "watchdeals", "watchstatus"}   # cheap commands only, never a Claude call
HELP = "\n".join([
    cards.header("hello", "Singapore watch market"), "",
    "/watchlistings · the latest Singapore listings with buy links",
    "/watchmarket · market value per watched reference",
    "/watchfocus · Omega Speedmaster and Rolex Submariner: cheapest now, appreciation or depreciation",
    "/watchbuy · first purchase guide: Omega for you, Rolex for your parents",
    "/watchnews · the latest watch market news",
    "/watchdeals · open deals that clear your margin",
    "/watchask <code>question</code> · ask about your listings, market values and deals (10 a day)",
    "/watchlist · the watchlist with retail prices",
    "/watchadd <code>REF Brand Model</code> · watch a reference",
    "/watchdel <code>REF</code> · stop watching it",
    "/watchstatus · budgets, cooldowns, data held",
    "<i>Every day: dealer feeds 05:07, web discovery 05:30, lesson 08:00, market card 08:30 (SGT). New deals, "
    "price drops and new listings post when a run finds them.</i>"])


class Ctx:
    """One job's or the listener's own connection, limiter, fetcher, Telegram client and alerts."""

    def __init__(self, s):
        from .cli import context
        self.s = s
        self.db, self.lim, self.fetcher = context(s)
        self.tg = Telegram(s.bot_token, s, self.lim) if s.bot_token else None
        self.alerts = Alerts(self.tg, s.telegram.admin_chat_id, s.telegram.chat_id)

    def post(self, texts: list[str], buttons=BUTTONS) -> None:
        if self.tg:
            self.tg.post(texts, buttons)
        else:
            log.info("no TELEGRAM_BOT_TOKEN; would post:\n%s", "\n\n".join(texts))


def job(name: str):
    def deco(fn):
        @wraps(fn)
        def run(s, *a, **kw):
            x = Ctx(s)
            try:
                return fn(x, *a, **kw)
            except Exception as ex:   # a job never kills the scheduler; the admin hears about it once
                log.exception("%s failed", name)
                vault.log_event("❌", f"{name} failed", f"{type(ex).__name__}: {ex}"[:300])
                x.alerts.send(name, f"{type(ex).__name__}: {ex}"[:1000])
            finally:
                x.db.close()
        return run
    return deco


def deal_cards(x, only_new: bool, run_id: str = "manual") -> list[str]:
    mv = market.values(x.s, x.db, x.lim.today())
    ds = market.find_deals(x.s, x.db, mv)
    if only_new:
        ds = market.new_deals(x.db, ds, run_id, x.lim.today())
    ds = ds[: x.s.run.deals_per_alert]
    for d in ds:
        vault.log_event("💎", "deal found", f"{d['ref']['ref']} {cards.money(d['listing']['price_sgd'])}, net "
                        f"{cards.money(d['net'])} ({d['margin_pct']}%)", vault.watch_note(d["ref"]))
        vault.history(vault.watch_note(d["ref"]), f"deal {cards.money(d['listing']['price_sgd'])} vs market "
                      f"{cards.money(d['market'])}, net {cards.money(d['net'])}, {d['listing'].get('url') or ''}")
    return cards.deals(ds) if ds else []


def _discount(item) -> float:
    """Price over its reference (market value, else retail): lowest first puts the best priced listing on top.
    Without either, or with only a dated estimate, it goes last."""
    l, ref, mval = item
    base = mval or refsmod.retail_now(ref)
    return l["price_sgd"] / base if base else 9.9


def new_finds(x) -> list[str]:
    """🆕 cards for open Singapore listings never sent before (deals already have their own card). Every one is
    marked as sent, the run.listings_per_alert best priced are shown and the rest are counted on the card."""
    rows = [dict(r) for r in x.db.execute(
        "SELECT * FROM listings WHERE ended_at IS NULL AND price_sgd>0 AND id NOT IN (SELECT listing_id FROM alerted) "
        "AND id NOT IN (SELECT listing_id FROM deals) ORDER BY id")]
    if not rows:
        return []
    mv = market.values(x.s, x.db, x.lim.today())
    items = []
    for l in rows:
        x.db.execute("INSERT OR IGNORE INTO alerted(listing_id, at) VALUES(?,?)", (l["id"], x.lim.today()))
        ref = refsmod.get(x.db, l["ref"])
        items.append((l, ref, market.value_for(mv.get(l["ref"]), l)))
        vault.log_event("🆕", "new listing", f"{l['ref']} {cards.money(l['price_sgd'])} {l.get('url') or ''}",
                        vault.watch_note(ref))
    items.sort(key=_discount)
    cap = x.s.run.get("listings_per_alert", 10)
    return cards.listings(items[:cap], new=True, more=len(items) - cap)


def drop_cards(x) -> tuple[list[str], int]:
    """🟢 cards for open listings whose asking price fell by run.drop_alert_pct or more since the last look.
    Returns the cards and the place reached in listing_events; alert_new keeps that place in kv once the cards are
    out, so each change is reported once and a failed send is tried again. The first look only sets the place."""
    row = x.db.execute("SELECT value FROM kv WHERE key='drop_event_id'").fetchone()
    top = x.db.execute("SELECT COALESCE(MAX(id), 0) FROM listing_events").fetchone()[0]
    if row is None:
        return [], top
    latest = {}   # one card per listing: its latest change in the window, the price before taken from the first
    for r in x.db.execute(
            "SELECT e.old AS was, l.* FROM listing_events e JOIN listings l ON l.id=e.listing_id WHERE e.id>? AND e.id<=? "
            "AND e.kind='price' AND e.old>0 AND l.ended_at IS NULL AND l.price_sgd>0 ORDER BY e.id", (int(row[0]), top)):
        latest.setdefault(r["id"], dict(r))
    floor = 1 - x.s.run.get("drop_alert_pct", 3) / 100
    fell = sorted((l for l in latest.values() if l["price_sgd"] <= l["was"] * floor),
                  key=lambda l: l["price_sgd"] / l["was"])
    if not fell:
        return [], top
    mv = market.values(x.s, x.db, x.lim.today())
    items = []
    for l in fell:
        ref = refsmod.get(x.db, l["ref"])
        items.append((l, ref, market.value_for(mv.get(l["ref"]), l), l["was"]))
        vault.log_event("🟢", "price drop", f"{l['ref']} {cards.money(l['was'])} to {cards.money(l['price_sgd'])} "
                        f"{l.get('url') or ''}", vault.watch_note(ref))
    cap = x.s.run.get("listings_per_alert", 10)
    return cards.drops(items[:cap], more=len(items) - cap), top


def alert_new(x, run_id: str) -> None:
    """Post new deals, then price drops, then new listings, when a job finds them. Silent when nothing is new."""
    drops, seen = drop_cards(x)
    texts = deal_cards(x, only_new=True, run_id=run_id) + drops + new_finds(x)
    if texts:
        x.post(texts)
        vault.log_event("📨", "new finds sent", f"{len(texts)} message(s)")
    x.db.execute("INSERT OR REPLACE INTO kv(key, value) VALUES('drop_event_id', ?)", (str(seen),))


OPEN_LISTINGS = "SELECT * FROM listings WHERE ended_at IS NULL AND price_sgd>0 ORDER BY last_seen DESC, id DESC"


def listing_cards(x, n: int) -> tuple[list[str], list[dict]]:
    """Up to n stored Singapore listings, the newest per reference first. No Claude call."""
    rows = [dict(r) for r in x.db.execute(OPEN_LISTINGS)]
    picked = list({r["ref"]: r for r in reversed(rows)}.values())[:n]
    picked += [r for r in rows if r not in picked][: n - len(picked)]
    if not picked:
        return [], []
    mv = market.values(x.s, x.db, x.lim.today())
    items = [(l, refsmod.get(x.db, l["ref"]), market.value_for(mv.get(l["ref"]), l)) for l in picked]
    return cards.listings(items), picked


def market_cards(x) -> list[str]:
    mv = market.values(x.s, x.db, x.lim.today())
    return cards.market(refsmod.watched(x.db), mv, x.lim.today())


def focus_cards(x) -> list[str]:
    """One message per focus model, so each has its own box."""
    mv = market.values(x.s, x.db, x.lim.today())
    return [cards.focus_card(f) for f in market.focus(x.s, x.db, mv, x.lim.today())]


def price_watch(x) -> None:
    """The owner's shopping list (config price_watch): a card when a dealer price or stock status changed."""
    from . import pricewatch
    out = pricewatch.check(x.s, x.db, x.fetcher, x.lim.today())
    if out["changes"]:
        x.post(cards.price_watch(out), buttons=None)
        pricewatch.save(x.db, out["changes"])
        vault.log_event("🔔", "price watch", "; ".join(
            " ".join(filter(None, [c["name"], c["price"] and cards.money(c["price"]), cards.stock_word(c["stock"])]))
            for c in out["changes"]))


def tidy(x) -> None:
    """Close discovery rows that are not one watch's page, or that no search has shown again for a while."""
    from . import ai
    n = ai.prune(x.s, x.db, x.lim.today())
    if any(n.values()):
        vault.log_event("🧹", "discovery rows closed", ", ".join(f"{v} {k}" for k, v in n.items() if v))


@job("collect")
def collect_job(x) -> None:
    from .collect import run
    tidy(x)
    out = run(x.s, x.db, x.lim, fetcher=x.fetcher)
    c = out["per_ref"].values()
    by = {}
    for ref in c:
        for src, n in ref["by_source"].items():
            by[src] = by.get(src, 0) + n
    vault.log_event("🔎", "collect", f"{sum(r['new'] for r in c)} new listings, {sum(r['price'] for r in c)} price "
                    f"changes, {sum(r['ended'] for r in c)} ended; seen " + (", ".join(f"{k} {v}" for k, v in by.items())
                                                                           or "no source") + "; "
                    + ("; ".join(out["notes"]) or "no notes"))
    alert_new(x, out["run_id"])
    price_watch(x)


@job("discover")
def discover_job(x) -> None:
    from . import ai
    out = ai.discover(x.s, x.db, x.lim, x.lim.today())
    tidy(x)
    vault.log_event("🌐", "discovery", f"{out['listings']} Singapore listings kept, {out['dropped']} dropped, "
                    f"{out['skipped']} skipped (not one watch's page, or a shop read from its own feed), "
                    f"{len(out['news'])} new news; {out['note']}"[:400])
    if out["news"]:
        x.post(cards.news(out["news"]), buttons=None)
    alert_new(x, f"discover-{x.lim.today()}")


@job("lesson")
def lesson_job(x) -> None:
    from . import ai
    l = ai.lesson(x.s, x.db, x.lim, x.lim.today())
    x.post([cards.lesson(l["title"], l["body"], l["action"], l["topic"])], buttons=None)
    vault.log_event("🎓", "lesson posted", f"{l['topic']}, cycle {l['cycle']}: {l['title']}")


@job("market")
def market_job(x) -> None:
    x.post(market_cards(x) + focus_cards(x))
    vault.log_event("📈", "market card posted")
    vault.write_home()


def _typing_loop(x, chat, thread, stop, every: float = 4.0) -> None:
    """Show 'typing...' until `stop` is set. Sent straight to the Bot API (not through the message budget): one light call
    every few seconds, best effort."""
    payload = {"chat_id": chat, "action": "typing"}
    if thread:
        payload["message_thread_id"] = thread
    while not stop.is_set():
        try:
            x.tg.http.post("sendChatAction", json=payload, timeout=5)
        except Exception:   # noqa: BLE001
            pass
        stop.wait(every)


class Bot:
    """Owner only, in the private chat or inside the bot's own forum topic. Unique /watch* names (shared group)."""

    def __init__(self, x):
        self.x, self.s = x, x.s

    def allowed(self, m: dict) -> bool:
        if m.get("from", {}).get("id") != self.s.telegram.owner_user_id:
            return False
        chat = m.get("chat", {})
        if chat.get("type") == "private":
            return True
        thread = self.s.telegram.get("thread_id")
        return str(chat.get("id")) == str(self.s.telegram.chat_id) and (not thread or m.get("message_thread_id") == thread)

    def handle(self, u: dict) -> None:
        if cq := u.get("callback_query"):
            msg = cq.get("message") or {}
            ok = cq.get("data") in CALLBACKS and self.allowed({**msg, "from": cq.get("from", {})})
            self.x.tg.call("answerCallbackQuery", callback_query_id=cq["id"])   # always stop the spinner
            if ok:
                self.run(cq["data"], "", msg)
            return
        m = u.get("message") or {}
        text = (m.get("text") or "").strip()
        if not text.startswith("/") or not self.allowed(m):
            return
        cmd, _, arg = text.partition(" ")
        self.run(cmd[1:].split("@")[0].lower(), arg.strip(), m)

    def run(self, cmd: str, arg: str, m: dict) -> None:
        fn = getattr(self, "cmd_" + cmd, None)
        if not fn:
            return   # other bots' commands in a shared group: stay silent
        vault.log_event("💬", "command", f"/{cmd} {arg}".strip())
        self._m = m   # the listener handles one update at a time; commands that answer later need the chat
        texts = fn(arg)
        chat, thread = m["chat"]["id"], m.get("message_thread_id")
        for i, t in enumerate(texts):
            self.x.tg.send(chat, t, thread_id=thread, buttons=BUTTONS if i == len(texts) - 1 else None)

    def cmd_watchhelp(self, arg):
        return [HELP]

    cmd_start = cmd_watchhelp

    def cmd_watchlistings(self, arg):
        texts, _ = listing_cards(self.x, int(arg) if arg.isdigit() else 10)
        return texts or [cards.header("listings", cards.today()) + "\n\n⚪ <i>No Singapore listings stored yet.</i>"]

    def cmd_watchmarket(self, arg):
        return market_cards(self.x)

    def cmd_watchfocus(self, arg):
        return focus_cards(self.x)

    def cmd_watchnews(self, arg):
        rows = [dict(r) for r in self.x.db.execute(
            "SELECT * FROM news WHERE found_at >= date(?, '-14 day') ORDER BY COALESCE(date, found_at) DESC, id DESC LIMIT 10",
            (self.x.lim.today(),))]
        return cards.news(rows, new=False) or [cards.header("news", "last 14 days") + "\n\n⚪ <i>No news stored yet. "
                                               "Discovery looks once a day.</i>"]

    def cmd_watchbuy(self, arg):
        return [cards.buy_guide()] + focus_cards(self.x)

    def cmd_watchdeals(self, arg):
        return deal_cards(self.x, only_new=False) or [cards.header("deals", cards.today()) + "\n\n⚪ <i>No open "
                                                      "Singapore listing clears your margin and profit floors.</i>"]

    def cmd_watchstatus(self, arg):
        from .status import report
        return [cards.status(report(self.s, self.x.db, self.x.lim))]

    def cmd_watchlist(self, arg):
        rows = [r for r in refsmod.watched(self.x.db) if r.get("retail_sgd")]   # no price, nothing to show
        blocks = [cards.card(n, cards.plain_name(r), r.get("retail_url"),
                             ["🏷 " + cards.dot(cards.retail(r), r.get("retail_date")), cards.retail_why(r)], desc=r["ref"])
                  for n, r in enumerate(rows, start=1)]
        return cards.split(cards.header("watchlist", f"{len(rows)} references"), blocks)

    def cmd_watchadd(self, arg):
        parts = arg.split(maxsplit=2)
        if not parts:
            return ["Use /watchadd <code>REF Brand Model</code>, for example /watchadd <code>126500LN Rolex Daytona</code>"]
        refsmod.add(self.x.db, parts[0], *(parts[1:] + ["", ""])[:2])
        vault.log_event("➕", "watching", parts[0])
        return [f"🆕 Watching <code>{cards.esc(parts[0])}</code>. It joins the next daily collect and discovery."]

    def cmd_watchdel(self, arg):
        if not arg:
            return ["Use /watchdel <code>REF</code>"]
        ok = refsmod.remove(self.x.db, arg.split()[0])
        vault.log_event("❌", "stopped watching", arg.split()[0])
        return [f"❌ Stopped watching <code>{cards.esc(arg.split()[0])}</code>." if ok else "Not on the watchlist."]

    def _context(self) -> str:
        """The data the answer may use: the same cards /watchlistings, /watchmarket, /watchdeals and /watchfocus show, as plain text."""
        import html
        import re
        x = self.x
        with x.lim.lock:
            texts, _ = listing_cards(x, 15)
            blocks = [("LATEST SINGAPORE LISTINGS", texts), ("MARKET VALUE PER REFERENCE", market_cards(x)),
                      ("OPEN DEALS", deal_cards(x, only_new=False)), ("FOCUS WATCHES", focus_cards(x))]
        raw = "\n\n".join(f"{title}\n" + "\n".join(t or []) for title, t in blocks)
        return re.sub(r"\n{3,}", "\n\n", html.unescape(re.sub(r"<[^>]+>", "", raw)))

    def cmd_watchask(self, arg):
        if not arg:
            return ["Use /watchask <code>your question</code>, for example /watchask which Submariner listing is cheapest?"]
        m = self._m
        threading.Thread(target=self._answer, args=(arg, m["chat"]["id"], m.get("message_thread_id")),
                         name="watch-ask", daemon=True).start()
        return [cards.header("ask", "thinking…")]

    def _answer(self, question: str, chat, thread) -> None:
        """Runs off the listener thread: a Claude call can take a minute and must not block the other commands."""
        from . import ai, claude
        stop = threading.Event()
        threading.Thread(target=_typing_loop, args=(self.x, chat, thread, stop), name="watch-typing", daemon=True).start()
        try:
            answer = ai.ask(self.s, self.x.db, self.x.lim, question, self._context())
            text = cards.header("ask", question[:50]) + "\n\n" + cards.esc(answer)
            vault.log_event("🤔", "/watchask answered", question[:120])
        except claude.ClaudeFailure as ex:
            text = ("⏳ Today's question budget is used up. It resets at midnight Singapore time." if ex.kind == "budget"
                    else "⚠️ I cannot answer right now: " + cards.esc(str(ex.kind)) + ". Try again in a few minutes.")
        except ValueError:
            text = "⚠️ I could not answer that safely from the data I hold. Try a narrower question."
        except Exception:   # noqa: BLE001
            log.exception("/watchask failed")
            text = "⚠️ Something went wrong answering that. It is in the log."
        finally:
            stop.set()
        self.x.tg.send(chat, text, thread_id=thread, buttons=BUTTONS)


def heartbeat(s) -> None:
    (s.data_dir / "heartbeat").write_text(str(time.time()))


def main(s) -> None:
    tz = s.schedule.timezone
    sch = BackgroundScheduler(timezone=tz, job_defaults={"max_instances": 1, "coalesce": True, "misfire_grace_time": 900})
    for name, fn in (("collect", collect_job), ("discover", discover_job), ("lesson", lesson_job), ("market", market_job)):
        sch.add_job(fn, CronTrigger.from_crontab(s.schedule[f"{name}_cron"], timezone=tz), args=[s], id=name)
    sch.add_job(heartbeat, "interval", minutes=1, args=[s], id="heartbeat")
    sch.start()
    heartbeat(s)
    vault.log_event("🚀", "watchbot started", f"jobs: {', '.join(j.id for j in sch.get_jobs())}")
    vault.write_home()
    x = Ctx(s)
    if not x.tg:
        log.warning("no TELEGRAM_BOT_TOKEN: jobs log their cards, the listener is off")
        threading.Event().wait()
    x.tg.poll(x.db, Bot(x).handle)

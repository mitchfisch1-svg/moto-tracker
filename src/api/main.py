"""Moto Tracker REST API (read-only).

Serves the data your pipelines collect as JSON over HTTPS — this is what a web or
iPhone app would call. Interactive docs are auto-generated at /docs.

Run locally (from the project root, venv active):
    uvicorn src.api.main:app --reload
then open http://127.0.0.1:8000/docs
"""

import datetime
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from psycopg.rows import dict_row
from psycopg.types.json import Json
from psycopg_pool import ConnectionPool

from ..makes import bike_in_cell
from .. import series_tables
from ..names import fold, titlecase_name
from ..config import get_database_url
from ..notify import notify_work
from .. import heartbeat, mockrace

log = logging.getLogger("moto.api")

# A small connection pool so requests reuse connections instead of reconnecting.
#
# min_size is deliberately 0 and max_idle short: Neon's compute only scales to
# zero once NOTHING has held a connection for its idle timeout, so a pool that
# keeps one connection parked forever bills compute 24/7 and drains the monthly
# CU-hour allowance — at which point Neon suspends the project and every
# endpoint here answers `503 database unavailable`. An idle API must leave the
# database completely alone. See docs/db-budget.md.
_pool: ConnectionPool | None = None
_POOL_MAX_IDLE_S = 60


# --- race-window gate --------------------------------------------------------
# Both background loops below poll Postgres forever. Off race day that polling
# is what pins the compute on, so they consult this gate first and stay off the
# database entirely when there is nothing to push about.
#
# The gate itself is cached, because a bare "is anything live?" query is not
# free either: each one wakes a sleeping compute for a whole idle window. When
# the next race is days out we re-check in hours, not seconds.
_WINDOW_PRE_S = 6 * 3600     # window opens 6h before the gate drops
_WINDOW_POST_S = 9 * 3600    # ... and closes 9h after (matches /live/warm)
_window_lock = threading.Lock()
_window_cache: tuple[float, bool] = (0.0, False)   # (recheck_at, open?)


# How long before the gate drops a round's PROGRAM actually starts. Pro
# Motocross moved WMX to a two-day format in 2026 — Moto 1 on Friday, Moto 2
# on Saturday with everyone else — so a Saturday-only window had the app
# showing a countdown while a moto was on track (Unadilla, 2026-08-14).
# Supercross and the SMX playoffs still run in a single day.
_PROGRAM_LEAD_H = {"MX": 30}
_DEFAULT_PROGRAM_LEAD_H = 4
_MAX_PROGRAM_LEAD_H = max([_DEFAULT_PROGRAM_LEAD_H, *_PROGRAM_LEAD_H.values()])

_SMX_ID_RE = re.compile(r"[?&]id=(\d+)")


def _event_smx_id(source_url):
    m = _SMX_ID_RE.search(source_url or "")
    return m.group(1) if m else None


def _sessions_smx_id(payload):
    """Which event the results site is currently showing, by its smx id."""
    for e in (payload or {}).get("entry_lists") or []:
        if e.get("event_id"):
            return str(e["event_id"])
    for url in ((payload or {}).get("track_map") or {}).values():
        m = re.search(r"/event_files/\d+/(\d+)/", url or "")
        if m:
            return m.group(1)
    return None


def _finished_smx_ids() -> set:
    """Results-site ids for the rounds we've already ingested and closed out."""
    try:
        rows = query(
            "SELECT source_url FROM events "
            "WHERE status = 'final' AND source_url IS NOT NULL"
        )
    except Exception:
        # Without this list we can't tell a stale program from a live one, so
        # the caller's "don't claim live" default is the safe answer.
        return set()
    return {i for i in (_event_smx_id(r["source_url"]) for r in rows) if i}


def _site_shows_this_round(ours, theirs, finished_ids) -> bool:
    """Is the program the results site is serving actually THIS round's?

    `ours` is the round's own results id, which the site frequently doesn't
    publish until race morning; `theirs` is the id it is serving right now.
    """
    if not theirs:
        return False
    if ours:
        return ours == theirs
    # We don't know this round's id yet, so we can't match on it. The results
    # homepage keeps serving the PREVIOUS round until the next one goes on
    # track — four days after Unadilla it was still listing all 25 of its
    # sessions — so an id we have already ingested and closed is evidence of a
    # stale page, not of this round starting.
    return theirs not in finished_ids


def _program_under_way(ev) -> bool:
    """True once this round is genuinely on track.

    Inside the normal window (gate drop minus a few hours) we trust the
    schedule. Earlier than that — the extra day the two-day format opens up —
    we only believe it if the results site is listing THIS round's sessions,
    which is the one signal that reflects what's actually happening.
    """
    start = ev.get("start_time_utc")
    lead_h = _PROGRAM_LEAD_H.get(ev.get("series"), _DEFAULT_PROGRAM_LEAD_H)
    if lead_h == _DEFAULT_PROGRAM_LEAD_H or start is None:
        return True
    now = datetime.datetime.now(datetime.timezone.utc)
    if now >= start - datetime.timedelta(hours=_DEFAULT_PROGRAM_LEAD_H):
        return True          # normal window — schedule is enough
    try:
        payload = live_sessions()
    except Exception:
        return False         # can't confirm; don't claim live
    if not (payload or {}).get("sessions"):
        return False
    ours = _event_smx_id(ev.get("source_url"))
    theirs = _sessions_smx_id(payload)
    return _site_shows_this_round(ours, theirs, _finished_smx_ids())


def _race_window_open() -> bool:
    """True while an event is inside its live window.

    One cached query serves both loops. The cache TTL scales with how far away
    the next event is: seconds-to-minutes near a gate drop, hours when the
    paddock is empty, so a quiet week costs a handful of queries rather than
    thousands.
    """
    global _window_cache
    with _window_lock:
        recheck_at, is_open = _window_cache
        now = time.time()
        if now < recheck_at:
            return is_open

        try:
            rows = query(
                """
                SELECT EXTRACT(EPOCH FROM (e.start_time_utc - now())) AS delta,
                       s.abbrev AS series, e.start_time_utc, e.source_url
                FROM events e
                JOIN seasons se ON se.id = e.season_id
                JOIN series  s  ON s.id  = se.series_id
                WHERE e.start_time_utc IS NOT NULL
                  AND e.start_time_utc > now() - make_interval(secs => %s)
                ORDER BY e.start_time_utc
                LIMIT 1
                """,
                (_WINDOW_POST_S,),
            )
        except Exception:
            # Don't let a database blip latch the gate open (which would put the
            # loops back to hammering it). Assume quiet and retry shortly.
            _window_cache = (now + 300, False)
            return False

        if not rows:
            # No upcoming event at all — off-season. Check back in six hours.
            _window_cache = (now + 6 * 3600, False)
            return False

        ev = rows[0]
        delta = float(ev["delta"])               # seconds until the gate drops
        is_open = -_WINDOW_POST_S <= delta <= _WINDOW_PRE_S

        # A two-day round is already racing the day before its gate drop, and
        # these loops are what make gate alerts and the lock screen prompt — on
        # the hourly fallback a Friday alert can land 50 minutes late.
        #
        # Deliberately NOT just a wider pre-window: that would hold the loops at
        # race cadence through a quiet Friday morning, and pinning the compute
        # for a day it isn't needed is exactly what blew the database quota in
        # July. So open early ONLY once the results site shows this round's
        # sessions — the same check /live uses.
        # Only series that actually run a second day get considered early —
        # _program_under_way answers True for single-day series by design, so
        # without this guard the loops would wake 30h before every supercross.
        lead_s = _PROGRAM_LEAD_H.get(ev["series"], _DEFAULT_PROGRAM_LEAD_H) * 3600
        two_day = lead_s > _DEFAULT_PROGRAM_LEAD_H * 3600
        if (not is_open and two_day and 0 < delta <= lead_s
                and _program_under_way(ev)):
            is_open = True

        if is_open:
            ttl = 300                            # live: recheck every 5 min
        elif two_day and delta <= lead_s:
            # Quiet for now, but this round can start racing before the normal
            # window opens, so keep looking every 10 min rather than sleeping
            # through to the gate drop.
            ttl = 600
        else:
            ttl = max(300, min(delta - _WINDOW_PRE_S, 6 * 3600))
        _window_cache = (now + ttl, is_open)
        return is_open


# Push-notification checks run here, in the always-warm API process, every 60s
# on race day — far faster than the 5-min (often delayed) CI cron, which stays
# as a backup. An advisory lock inside notify_work() makes overlapping runners
# harmless. Off race day this backs right off: the only thing waiting is a news
# alert, which is not worth holding the database open around the clock for.
_NOTIFY_INTERVAL_S = 60
# The idle cadence has to be read against the 5-minute scale-to-zero timeout,
# not against "how stale may a news push be": notify_work() touches Postgres on
# every tick, so each tick also buys a full idle window behind it. At 15 min
# that is four wakes an hour — the compute is up ~37% of the time and the month
# lands near 67 CU-hours, most of the allowance, for an empty paddock. Hourly
# matches pulse.yml's own pass (offset from it, so between the two a news alert
# still moves inside ~30 min) and drops that to roughly 16.
_NOTIFY_IDLE_INTERVAL_S = 3600


# Which sessions are worth a "they're on the gate" push. Motos and mains are
# the ones people stop what they're doing for; qualifying, combined qualifying,
# heats, LCQs and the Overall standings run all morning (or after the fact) and
# would turn the alert into noise nobody trusts.
_GATE_ALERT_RE = re.compile(r"\b(moto|main)\b", re.I)
# WMX runs its two motos across the two days — Moto 1 on Friday, Moto 2 on
# Saturday. Only the closer earns an interruption; Friday's opener does not.
_WMX_RE = re.compile(r"\bwmx\b", re.I)
_WMX_FINAL_MOTO_RE = re.compile(r"\bwmx\b.*?\bmoto\b\D*?2\b", re.I)


def _gate_alert_worthy(race) -> bool:
    """Does this session earn a push as its grid stages?

    Points races only: both 250/450 motos (each scores) and the mains, plus the
    FINAL WMX moto. Everything else in a race day — practice, qualifying,
    combined qualifying, heats, LCQs, the Overall — is either not a race or not
    one anybody rearranges their afternoon for.

    ⚠️ A single-moto WMX showcase (the SMX Final runs one) won't match, because
    "final" here means Moto 2. Revisit if that round should alert.
    """
    name = (race or "").strip()
    if not _GATE_ALERT_RE.search(name):
        return False
    if _WMX_RE.search(name):
        return bool(_WMX_FINAL_MOTO_RE.search(name))
    return True


def _gate_alert_key(eid, race, day):
    """Ledger key for one moto's gate alert.

    Scoped to the calendar day as well as the event, because a two-day round is
    ONE event id covering both days: without the day, anything that fires on
    Friday sits in the same namespace as Saturday's program and silently
    suppresses the real alert for a race of the same name. The race name comes
    from the timing feed while the id comes from the schedule, so the two can
    disagree — the day bounds how long any such disagreement can do damage.

    The day is Eastern, not UTC: a supercross night race runs past 00:00 UTC and
    would otherwise change key mid-programme, re-alerting on a red-flag restage.
    """
    return f"gatemoto:{eid}:{day}:{(race or '').strip().lower()}"


def _moto_gate_alerts():
    """Alert on EVERY moto's gate, not just the first of the day.

    The scheduled gate-drop alert fires once per event off the calendar, so a
    four-moto afternoon got a single heads-up before the first one and nothing
    before the 450s that people actually wait around for. The timing feed
    already tells us when a grid is staged — that's the gate, and it's the only
    signal that survives a rain delay or a red flag reshuffling the program.
    """
    try:
        payload = live()
    except Exception:
        return
    if not payload.get("live"):
        return
    timing = payload.get("timing") or {}
    if timing.get("race_state") != "staged":
        return                      # only the moment on the gate
    race = (timing.get("race_name") or "").strip()
    if not _gate_alert_worthy(race):
        return
    ev = payload.get("event") or {}
    eid = ev.get("event_id")
    # Keyed by session, so each moto alerts once — and a red flag that re-stages
    # the same race doesn't fire a second time.
    key = _gate_alert_key(eid, race,
                          datetime.datetime.now(_EASTERN).date().isoformat())
    try:
        from ..notify import _all_tokens, _mark, _seen, send_push
        with _pool.connection() as conn:
            with conn.cursor() as cur:
                if _seen(cur, key):
                    return
                tokens = _all_tokens(cur, 'gate')
                _mark(cur, key)
        if tokens:
            venue = ev.get("venue") or ""
            send_push(tokens, "🟢 On the gate",
                      f"{race} is lining up at {venue}." if venue
                      else f"{race} is lining up.",
                      {"type": "gate"})
    except Exception:
        pass   # never let an alert failure disturb the loop


_notify_tick = {}      # when _notify_loop last went round, for /health


def _notify_loop():
    """Every notification the app sends comes from this one thread.

    So each step is isolated: an exception that escapes here kills the thread
    outright, and nothing restarts it short of a redeploy — no gate alerts, no
    news, silently, for the life of the process. A whole race weekend can go by
    before anyone notices, which is why the failures are logged rather than
    swallowed, and why the window check is inside the guard too.
    """
    while True:
        _notify_tick["at"] = time.time()
        live_now = False
        due_in = None
        try:
            live_now = _race_window_open()
        except Exception:
            log.exception("notify: race-window check failed")
        try:
            due_in = notify_work()
        except Exception:
            log.exception("notify: trigger pass failed")
        if live_now:
            # Per-moto gate alerts read the live feed, so they only make sense
            # (and only cost anything) while a race window is open.
            try:
                _moto_gate_alerts()
            except Exception:
                log.exception("notify: gate alerts failed")
        # News alerts still go out when the paddock is quiet, just on the slow
        # cadence — the longer sleep is what lets the compute idle out between
        # checks instead of being poked every minute all week.
        time.sleep(_notify_wait(live_now, due_in))


def _notify_wait(live_now, due_in):
    """Seconds until the next pass: the usual cadence, or sooner when a one-off
    announcement falls due first (the hourly idle pass would send it up to an
    hour late). Two seconds past the time, so the pass finds it due."""
    wait = _NOTIFY_INTERVAL_S if live_now else _NOTIFY_IDLE_INTERVAL_S
    if due_in is not None:
        wait = min(wait, max(5, due_in + 2))
    return wait


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pool
    _pool = ConnectionPool(
        get_database_url(),
        min_size=0,             # park nothing: an idle API must let Neon sleep
        max_size=5,
        max_idle=_POOL_MAX_IDLE_S,
        kwargs={"row_factory": dict_row},
        open=False,
    )
    _pool.open()
    threading.Thread(target=_notify_loop, daemon=True, name="notify-loop").start()
    if heartbeat.should_run():
        threading.Thread(target=heartbeat.loop, args=(_race_window_open, warm_sessions),
                         daemon=True, name="heartbeat").start()
    try:
        yield
    finally:
        _pool.close()


app = FastAPI(
    title="Moto Tracker API",
    version="0.1.0",
    description="Read-only API for AMA SX/MX/SMX schedule, standings, results, news.",
    lifespan=lifespan,
)

# Allow any origin — this is a public, read-only API (fine for web/Expo clients).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)


# --- response cache -------------------------------------------------------------
# Neon's free plan allows 100 compute-hours a month and keeps the database
# awake for 5 minutes after every query; it ran out on 07-31 and the whole app
# went dark (docs/db-budget.md). Between race weekends nothing a reader sees
# changes faster than the hourly pipeline, so read endpoints answer from memory,
# and every cached answer expires together ten minutes past the hour: an hour
# of readers wakes the database about once, not once per screen per person.
# From 36 h before a start to 12 h after, answers live a minute. Live timing,
# health and everything that is not a plain read are never cached.
_CACHEABLE = re.compile(
    r"^/(series|schedule(/next)?|standings(/years|/manufacturers)?"
    r"|news(/top|/article/\d+)?|riders(/\d+)?|season-preview|season-lineup"
    r"|rundown|recap|events/\d+|videos|podcasts|compare|widget/(next|standings))$")
_RESP_CACHE: dict = {}          # key -> (expires_at, body bytes, headers)
_RESP_CACHE_MAX = 3000
_RACE_WEEKEND_TTL = 60
_RACE_PRE_S, _RACE_POST_S = 36 * 3600, 12 * 3600
_busy = [0.0, True]             # [recheck_at, race weekend near?]


def _race_weekend_near(now=None) -> bool:
    """Is a start within 36 h ahead or 12 h behind? One query, then trusted
    until it could change: up to six hours when the paddock is empty."""
    now = now or time.time()
    if now < _busy[0]:
        return _busy[1]
    try:
        rows = query(
            "SELECT extract(epoch FROM min(start_time_utc)) AS s FROM events "
            "WHERE start_time_utc > now() - make_interval(hours => 12)")
        start = rows[0]["s"] if rows else None
    except Exception:
        _busy[:] = [now + 60, True]     # cannot tell: keep answers short-lived
        return True
    if start is None:
        _busy[:] = [now + 6 * 3600, False]
    else:
        start = float(start)
        near = now >= start - _RACE_PRE_S
        _busy[:] = [now + 300 if near else min(start - _RACE_PRE_S, now + 6 * 3600), near]
    return _busy[1]


def _cache_expiry(now) -> float:
    if _race_weekend_near(now):
        return now + _RACE_WEEKEND_TTL
    return (now // 3600 + 1) * 3600 + 600     # 10 past the next hour, for everyone


def _cache_key(request) -> str:
    q = "&".join(f"{k}={v}" for k, v in sorted(request.query_params.multi_items()))
    return f"{request.url.path}?{q}"


@app.middleware("http")
async def _response_cache(request, call_next):
    if request.method != "GET" or not _CACHEABLE.match(request.url.path):
        return await call_next(request)
    key, now = _cache_key(request), time.time()
    hit = _RESP_CACHE.get(key)
    if hit and hit[0] > now:
        return Response(content=hit[1], status_code=200,
                        headers={**hit[2], "x-cache": "hit"})
    response = await call_next(request)
    if response.status_code != 200:
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
    expires = await run_in_threadpool(_cache_expiry, now)
    if len(_RESP_CACHE) >= _RESP_CACHE_MAX:
        for k in [k for k, v in _RESP_CACHE.items() if v[0] <= now] or list(_RESP_CACHE)[:500]:
            _RESP_CACHE.pop(k, None)
    _RESP_CACHE[key] = (expires, body, headers)
    return Response(content=body, status_code=200, headers={**headers, "x-cache": "miss"})


def query(sql: str, params=()):
    with _pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def _current_year() -> int:
    return datetime.date.today().year


_EASTERN = ZoneInfo("America/New_York")


_BC_TIME_RE = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\s*$", re.I)


def _stamp_broadcast(blocks, event_date):
    """Give each broadcast window a real instant, not just "1 pm".

    The blocks ARE the day's shape to a fan — qualifying from 10, racing from
    1, the second motos on network at 3:30 — but "1 pm" is a string, and a
    phone cannot count down to a string or know it has passed. Resolve it
    against the event's own date in Eastern, where the series publishes it.

    Only forwards. Round 1 of the SMX playoffs carries a "Sunday Encore 4 pm"
    that belongs to the NEXT day; a block that would land before the one before
    it is a block whose date we do not actually know, so it keeps its text and
    gets no timestamp rather than a confidently wrong one.
    """
    if not blocks or not event_date:
        return blocks
    last = None
    for b in blocks:
        m = _BC_TIME_RE.match(b.get("time_et") or "")
        if not m:
            continue
        hour = int(m.group(1)) % 12
        if m.group(3).lower() == "p":
            hour += 12
        et = datetime.datetime.combine(
            event_date, datetime.time(hour, int(m.group(2) or 0)), _EASTERN)
        if last is not None and et <= last:
            continue          # out of order: a different day, and we can't say which
        last = et
        b["start_utc"] = et.astimezone(datetime.timezone.utc).isoformat()
        b["time_label"] = (f"{et.hour % 12 or 12}:{et.minute:02d} "
                           f"{'AM' if et.hour < 12 else 'PM'}")
    return blocks


def _gate_drop_utc(blocks):
    """When the racing actually starts, from the broadcast schedule.

    The stored `start_time_utc` is when COVERAGE begins — for Sep 12 that is the
    2:30 PM pre-race show, while the gate drops at 3:00. A countdown is asking
    one question, "how long until the race", and half an hour of pre-race show
    is not the race. Returns None when no block names the gate, and the caller
    keeps the stored time.
    """
    for b in blocks or []:
        if "gate" in (b.get("label") or "").lower() and b.get("start_utc"):
            try:
                return datetime.datetime.fromisoformat(b["start_utc"])
            except (TypeError, ValueError):
                return None
    return None


def _decorate_event(row: dict) -> dict:
    """Add start_time_et (display string) and parse the broadcast JSON.

    Order matters: the broadcast blocks are stamped FIRST, because the gate
    drop inside them is what the displayed time and the countdown should point
    at. Only the payload changes — every window and race-day query reads the
    `start_time_utc` COLUMN straight from SQL, so none of that shifts.
    """
    if "broadcast" in row:
        try:
            row["broadcast"] = json.loads(row["broadcast"]) if row["broadcast"] else None
        except (TypeError, ValueError):
            row["broadcast"] = None
        row["broadcast"] = _stamp_broadcast(row["broadcast"], row.get("event_date"))

    # Count down to the gate, not to the pre-race show. The blocks still carry
    # every coverage time, so the Race Day tab can show both — the distinction
    # is kept where there is room to explain it, and dropped where there is
    # only one number.
    gate = _gate_drop_utc(row.get("broadcast"))
    if gate:
        row["start_time_utc"] = gate

    utc = row.get("start_time_utc")
    if utc:
        et = utc.astimezone(_EASTERN)
        hour = et.hour % 12 or 12
        ampm = "AM" if et.hour < 12 else "PM"
        row["start_time_et"] = (
            f"{et.strftime('%a, %b')} {et.day} · {hour}:{et.minute:02d} {ampm} ET"
        )
    else:
        row["start_time_et"] = None
    return row


# --- meta ------------------------------------------------------------------
@app.get("/")
def root():
    return {
        "name": "Moto Tracker API",
        "docs": "/docs",
        "endpoints": [
            "/series", "/schedule", "/schedule/next", "/standings", "/live",
            "/live/sessions", "/live/sessions/{race_id}", "/recap", "/rundown",
            "/news", "/riders", "/riders/{id}", "/events/{id}", "/health",
        ],
    }


_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} — MXT</title>
<style>body{{background:#0f1115;color:#f2f4f8;font-family:-apple-system,Segoe UI,
Roboto,sans-serif;max-width:640px;margin:0 auto;padding:32px 20px;line-height:1.6}}
h1{{font-style:italic}}h1 span{{color:#ff5a1f}}a{{color:#ff5a1f}}
p,li{{color:#c7cdd6}}</style></head>
<body><h1>M<span>X</span>T <small style="font-size:.45em;color:#9aa4b2">
MOTO X TRACKER</small></h1>{body}</body></html>"""


@app.get("/privacy", response_class=HTMLResponse)
def privacy():
    return _PAGE.format(title="Privacy Policy", body="""
<h2>Privacy Policy</h2>
<p><em>Effective July 7, 2026</em></p>
<p>MXT (Moto X Tracker) does not collect, store, or share any personal
information.</p>
<ul>
<li><b>No accounts.</b> The app has no sign-up or login.</li>
<li><b>No tracking.</b> The app contains no analytics, advertising, or
third-party tracking SDKs.</li>
<li><b>On-device preferences.</b> Your favorite riders are stored only on your
device and never leave it.</li>
<li><b>Server logs.</b> When the app fetches schedules, results, and news from
our server, standard technical logs (such as IP address) may be processed
transiently to operate the service; they are not used to identify you.</li>
<li><b>External links.</b> Ticket, news, and video links open third-party
websites governed by their own privacy policies.</li>
</ul>
<p>Questions? Contact <a href="mailto:mitchfisch1@gmail.com">mitchfisch1@gmail.com</a>.</p>""")


@app.get("/support", response_class=HTMLResponse)
def support():
    return _PAGE.format(title="Support", body="""
<h2>Support</h2>
<p>MXT (Moto X Tracker) is an unofficial fan app showing AMA Supercross,
Pro Motocross, and SuperMotocross schedules, live timing, results, standings,
and news. It is not affiliated with or endorsed by AMA, Feld Motor Sports, or
MX Sports.</p>
<p>For help, feedback, or feature requests, email
<a href="mailto:mitchfisch1@gmail.com">mitchfisch1@gmail.com</a>.</p>
<p><a href="/privacy">Privacy policy</a></p>""")


@app.get("/health")
def health():
    try:
        query("SELECT 1")
    except Exception:
        raise HTTPException(status_code=503, detail="database unavailable")
    # `configured` reports whether MXT_MOCK_KEY is SET — never its value. A
    # wrong key and an unset one both 404 from the endpoint, which is
    # indistinguishable from outside and cost half an hour of guessing on
    # 08-31. One boolean answers "is the feature even switched on".
    mock = dict(mockrace.status())
    mock["configured"] = bool(os.environ.get("MXT_MOCK_KEY"))
    return {"status": "ok", "db": True,
            # WHICH BUILD IS ANSWERING. Render sets RENDER_GIT_COMMIT on every
            # deploy. Without this there is no way to tell from outside whether
            # a push has actually landed — a deploy whose changes are not
            # externally visible is indistinguishable from one that never
            # happened, which cost real confusion on 09-01.
            "commit": (os.environ.get("RENDER_GIT_COMMIT") or "")[:7] or None,
            "mock_race": mock,
            # The server's own job runner: its memory as the skip check sees
            # it, and the last job that did not run cleanly. A skipped or killed
            # job records nothing in /health/jobs, so this is the only place a
            # stall shows from outside.
            "jobs_runner": {"memory": heartbeat.memory(),
                            "last_problem": dict(heartbeat.last_problem) or None,
                            # Seconds since each loop last went round: the job
                            # runner every 30 s, the alerts loop every 60 s on
                            # race day and hourly otherwise. Far past that =
                            # stuck. None = not running here.
                            "runner_tick_s": _ago(heartbeat.last_tick.get("at")),
                            "alerts_tick_s": _ago(_notify_tick.get("at"))}}


def _ago(t):
    return int(time.time() - t) if t else None


@app.get("/health/jobs")
def health_jobs():
    """When each pipeline last worked, and where it ran. Never the error text."""
    return query("SELECT job, last_ok, last_by, started_at IS NOT NULL AS running, "
                 "last_error IS NOT NULL AS failing FROM job_runs ORDER BY job")


# --- race-day weather (open-meteo, free, no key) -----------------------------
_WEATHER_CACHE: dict = {}   # cache key -> (expires_at, payload)
_WEATHER_TTL = 1800         # refresh at most every 30 min

_STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska",
    "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}

_WMO_CODES = [
    ({0}, "Clear", "☀️"), ({1, 2}, "Partly cloudy", "⛅"), ({3}, "Cloudy", "☁️"),
    ({45, 48}, "Fog", "🌫️"), ({51, 53, 55, 56, 57}, "Drizzle", "🌦️"),
    ({61, 63, 65, 66, 67}, "Rain", "🌧️"),
    ({71, 73, 75, 77, 85, 86}, "Snow", "❄️"),
    ({80, 81, 82}, "Showers", "🌦️"), ({95, 96, 99}, "Thunderstorms", "⛈️"),
]


def _wmo_label(code):
    for codes, label, icon in _WMO_CODES:
        if code in codes:
            return label, icon
    return "Mixed", "🌤️"


def _event_weather(city, state, event_date):
    """Race-day forecast at the venue's city, or None (fails soft, cached)."""
    if not city or not event_date:
        return None
    key = f"{city}|{state}|{event_date}"
    hit = _WEATHER_CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1]

    out = None
    try:
        geo = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 10, "country_code": "US"},
            timeout=8,
        ).json().get("results") or []
        want = _STATE_NAMES.get((state or "").upper())
        spot = next((g for g in geo if not want or g.get("admin1") == want),
                    geo[0] if geo else None)
        if spot:
            fc = requests.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": spot["latitude"], "longitude": spot["longitude"],
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                             "precipitation_probability_max",
                    "temperature_unit": "fahrenheit", "timezone": "auto",
                    "start_date": str(event_date), "end_date": str(event_date),
                },
                timeout=8,
            ).json().get("daily") or {}
            if fc.get("time"):
                label, icon = _wmo_label((fc["weather_code"] or [None])[0])
                out = {
                    "summary": label,
                    "icon": icon,
                    "high_f": round(fc["temperature_2m_max"][0]),
                    "low_f": round(fc["temperature_2m_min"][0]),
                    "rain_chance": (fc.get("precipitation_probability_max")
                                    or [None])[0],
                }
    except Exception:
        out = None  # forecast horizon exceeded, network hiccup, etc.

    _WEATHER_CACHE[key] = (time.time() + _WEATHER_TTL, out)
    return out


# --- series + schedule -----------------------------------------------------
@app.get("/series")
def list_series():
    return query(
        """
        SELECT s.abbrev, s.name, s.governing_body, se.year
        FROM series s JOIN seasons se ON se.series_id = s.id
        ORDER BY s.id
        """
    )


@app.get("/schedule")
def schedule(
    series: str | None = None,
    year: int | None = None,
    status: str | None = None,
    limit: int = Query(100, le=500),
):
    year = year or _current_year()
    sql = """
        SELECT e.id AS event_id, s.abbrev AS series, e.round_number,
               e.round_label, e.region_250, e.venue, e.city, e.state,
               e.event_date, e.start_time_utc, e.status, e.broadcast,
               e.tickets_url
        FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE se.year = %s
    """
    params = [year]
    if series:
        sql += " AND s.abbrev = %s"
        params.append(series.upper())
    if status:
        sql += " AND e.status = %s"
        params.append(status)
    sql += " ORDER BY s.id, e.round_number LIMIT %s"
    params.append(limit)
    return [_decorate_event(r) for r in query(sql, params)]


@app.get("/schedule/next")
def next_events(series: str | None = None, limit: int = Query(3, le=20)):
    sql = """
        SELECT e.id AS event_id, s.abbrev AS series, e.round_number,
               e.round_label, e.venue, e.city, e.state, e.event_date,
               e.start_time_utc, e.status, e.broadcast, e.tickets_url,
               e.source_url
        FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE e.event_date >= CURRENT_DATE
          -- Racing's finished, so stop calling it the next race. Without this
          -- the Next Race widget sat on "Unadilla - RACE DAY" all evening,
          -- because the round is still "today" for hours after the checkered.
          AND e.status <> 'final'
          -- And belt-and-braces on the same lie: a gate that dropped hours ago
          -- is not upcoming whatever the status column says. Ironman was still
          -- 'live' at 6:07pm and came back as the NEXT race, with a countdown
          -- clamped to "Gate drop any moment" five hours after the gate.
          AND (e.start_time_utc IS NULL
               OR e.start_time_utc > now() - interval '6 hours')
    """
    params = []
    if series:
        sql += " AND s.abbrev = %s"
        params.append(series.upper())
    sql += " ORDER BY e.event_date LIMIT %s"
    params.append(limit)
    rows = [_decorate_event(r) for r in query(sql, params)]
    for r in rows:
        # Null until the round is on track — the results site only publishes a
        # layout on race weekend. The app says so rather than hiding the entry.
        r["track_map"] = _event_track_map(r.pop("source_url", None))
    if rows:  # race-day forecast for the very next event only
        rows[0]["weather"] = _event_weather(
            rows[0].get("city"), rows[0].get("state"), rows[0].get("event_date"))
    return rows


# --- standings -------------------------------------------------------------
@app.get("/standings")
def standings(
    series: str,
    klass: str | None = Query(None, alias="class"),
    year: int | None = None,
):
    year = year or _current_year()
    # WMX is read off its official table for any season that has one (see
    # src/series_tables.py); otherwise from the standings table.
    if (klass or "").upper() == "WMX" and _table_id(year, "MX WMX"):
        return _wmx_standings(year)
    # SMX is the playoff championship, read off the official table: the
    # `standings` table holds the seeding. See _smx_playoff_ids.
    if series.upper() == "SMX" and _smx_playoff_ids(year):
        try:
            return _smx_standings(klass, year)
        except Exception:
            raise HTTPException(status_code=502,
                                detail="results site unavailable")
    sql = """
        SELECT st.class, st.position, r.id AS rider_id, r.full_name,
               -- What the rider raced under THAT season (rider_seasons), not
               -- their latest team: riders move over the winter.
               COALESCE(rs.number, r.number) AS number,
               COALESCE(rs.team, r.team) AS team,
               -- The bike the official table lists them on wins over both.
               COALESCE(st.bike, rs.manufacturer, r.manufacturer) AS manufacturer,
               COALESCE(r.headshot_override, r.headshot_racerx, r.headshot_url) AS headshot_url,
               st.points, st.wins,
               st.podiums
        FROM standings st
        JOIN seasons se ON se.id = st.season_id
        JOIN series  s  ON s.id  = se.series_id
        JOIN riders  r  ON r.id  = st.rider_id
        LEFT JOIN rider_seasons rs ON rs.rider_id = r.id AND rs.year = se.year
        WHERE s.abbrev = %s AND se.year = %s
    """
    params = [series.upper(), year]
    if klass:
        sql += " AND st.class = %s"
        params.append(klass)
    sql += " ORDER BY st.class, st.position"
    rows = query(sql, params)
    # Points behind the class leader (0 for the leader).
    leader: dict[str, int] = {}
    for row in rows:
        leader.setdefault(row["class"], row["points"])
        row["gap"] = leader[row["class"]] - row["points"]
    return rows


@app.get("/standings/years")
def standings_years(series: str):
    """The seasons the app can show standings for, newest first. Only seasons
    with standings: an empty year in the picker would only ever say "nothing
    here". 2027 appears when its first round is scored."""
    ser = series.upper()
    rows = query(
        """
        SELECT DISTINCT se.year FROM standings st
        JOIN seasons se ON se.id = st.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE s.abbrev = %s
        """,
        [ser],
    )
    years = {r["year"] for r in rows}
    if ser == "SMX":
        years |= {y for y in series_tables.years(_found_tables())
                  if _smx_playoff_ids(y)}
    return sorted(years, reverse=True)


# --- manufacturers' championships: the series' own tables ---------------------
# The app used to COMPUTE these, per class, from our results: a make scoring its
# best finisher's points in each race. The series publishes the real thing, one
# table per championship, and the computed version was a different competition
# for SMX (it counted only the playoffs). Read the published table, as WMX and
# the SMX playoffs are read, and never recompute it. Ids are per season and
# found by their headings (src/series_tables.py); a season whose table has not
# appeared yet falls back to the computed tables below.
_MFR_TTL = 600
_TABLES_TTL = 600


_TABLES_LAST: dict = {}


def _found_tables():
    """The series-table map the pipeline discovered (series_tables.CACHE_KEY),
    held ten minutes. {} when it has never run: SEED still answers 2026.

    A failed read is NOT "no tables": cached as that, it served the SMX
    seeding as the championship for ten minutes. Answer with the last map
    read and ask the database again next time.
    """
    hit = _sessions_cache_get("series_tables")
    if hit is not None:
        return hit
    try:
        rows = query("SELECT payload FROM scraped_session_cache WHERE cache_key = %s",
                     (series_tables.CACHE_KEY,))
    except Exception as e:
        log.warning("series tables unreadable, using the last map: %s", e)
        return _TABLES_LAST.get("map") or {}
    data = (rows[0]["payload"] if rows else None) or {}
    _TABLES_LAST["map"] = data
    _SESSIONS_CACHE["series_tables"] = (time.time() + _TABLES_TTL, data)
    return data


def _table_id(year, key):
    """The provider's table id for (season, key), e.g. (2027, "SX MFR")."""
    return series_tables.table_id(year, key, _found_tables()) if year else None


def _smx_playoff_ids(year):
    """{'450': id, '250': id} for a season's SMX playoff tables, or {}."""
    return series_tables.smx_playoff_ids(year, _found_tables()) if year else {}


def _parse_mfr_points(html: str):
    """(title, rows) off a provider manufacturers page; rows None if no table.

    No wins: the ordinal in each round cell ("Roczen 6th (22 pts)") is the
    make's rank in that round, not a race result, so the table does not say
    how many races a make won, and we do not guess.
    """
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.find(["h1", "h2", "h3"])
    title = heading.get_text(" ", strip=True) if heading else ""
    for tb in soup.find_all("table"):
        trs = tb.find_all("tr")
        if not trs:
            continue
        hdr = [c.get_text(" ", strip=True).upper()
               for c in trs[0].find_all(["th", "td"])]
        if "MANUFACTURER" not in hdr or "POINTS" not in hdr:
            continue
        mi, pi = hdr.index("MANUFACTURER"), hdr.index("POINTS")
        rows = []
        for tr in trs:
            cells = [c.get_text(" ", strip=True)
                     for c in tr.find_all(["th", "td"], recursive=False)]
            # Round cells nest their own small tables; only a row that starts
            # with a position is a manufacturer.
            if len(cells) <= pi or not (cells[0] or "").isdigit():
                continue
            name = (cells[mi] or "").strip()
            rows.append({
                "position": int(cells[0]),
                "manufacturer": _make_from_team(name) or name,
                "points": int(cells[pi]) if cells[pi].isdigit() else 0,
                "wins": None,
            })
        return title, rows
    return title, None


def _official_mfr_standings(series: str, year: int, sid: int):
    key = f"mfr:{year}:{series}"
    hit = _sessions_cache_get(key)
    if hit is not None:
        return hit
    try:
        resp = requests.get(f"{_RESULTS_HOME}?p=view_series_points&id={sid}",
                            headers=_LRM_HEADERS, timeout=20)
        resp.raise_for_status()
        title, rows = _parse_mfr_points(resp.text)
    except requests.RequestException:
        title, rows = "", None
    if (not rows and str(year) in title and "MANUFACTURER" in title.upper()
            and _db_cache_get(key) is None):
        return None    # this season's table, posted before its first points
    # Refuse a page that is not this season's manufacturers table, rather than
    # serve the wrong table under the right heading.
    if not rows or str(year) not in title or "MANUFACTURER" not in title.upper():
        stored = _db_cache_get(key)
        if stored is not None:
            return stored
        raise HTTPException(status_code=502, detail="results site unavailable")
    payload = [{"class": "all", "label": "Manufacturers' championship",
                "rows": rows}]
    _SESSIONS_CACHE[key] = (time.time() + _MFR_TTL, payload)
    _db_cache_put(key, payload)
    return payload


# The classes each series' Standings tab shows (App.js CLASSES).
_TAB_CLASSES = {"SX": ("450", "250 East", "250 West"), "MX": ("450", "250", "WMX"),
                "SMX": ("450", "250")}


@app.get("/standings/manufacturers")
def manufacturer_standings(series: str, year: int | None = None):
    """The manufacturers' championship, each make with its riders: everyone on
    that season's class tables, under the bike the table lists him on, by class
    and position. Mitch, 11-30: "see each rider grouped by manufacturer"."""
    year = year or _current_year()
    tables = _mfr_tables(series, year)
    by_make = {}
    for cls in _TAB_CLASSES.get(series.upper(), ()):
        try:
            rows = standings(series, cls, year)
        except HTTPException:     # SMX's table is read off the results site
            continue
        for r in rows:
            if r.get("manufacturer"):
                by_make.setdefault(r["manufacturer"].lower(), []).append({
                    "rider_id": r["rider_id"], "full_name": r["full_name"],
                    "number": r.get("number"), "class": cls,
                    "position": r["position"], "points": r["points"]})
    for sec in tables:
        for m in sec["rows"]:
            # A per-class table (older seasons) lists that class's riders only.
            m["riders"] = [r for r in by_make.get((m["manufacturer"] or "").lower(), [])
                           if sec["class"] == "all" or r["class"].split()[0] == sec["class"]]
    return tables


def _mfr_tables(series, year):
    """The manufacturers' championship: the series' published table where we
    know it (see _table_id), else computed the old way — in each scoring
    session a make scores its best finisher's points — per class."""
    sid = _table_id(year, f"{series.upper()} MFR")
    if sid:
        official = _official_mfr_standings(series.upper(), year, sid)
        if official is not None:
            return official
        # Found, but no points on it yet: the computed tables below say the
        # same "nothing yet" without calling it an outage.
    labels = {"450": "450 — Men", "250": "250 — Men", "WMX": "WMX — Women"}
    out = []
    for cls in ("450", "250", "WMX"):
        # A makes championship is only honest if most of the field's bikes are
        # known. WMX bikes aren't in any results data — they backfill from the
        # live feed during WMX rounds — so the section appears once coverage
        # is real instead of showing standings built from 6 known bikes.
        if cls == "WMX":
            n = query(
                """
                SELECT COUNT(DISTINCT ri.id) AS c
                FROM riders ri
                JOIN results r ON r.rider_id = ri.id
                JOIN sessions s ON s.id = r.session_id
                WHERE s.class = 'WMX' AND ri.manufacturer IS NOT NULL
                """
            )[0]["c"]
            if n < 12:
                continue
        rows = query(
            """
            SELECT make AS manufacturer,
                   SUM(best_pts)::int AS points,
                   COUNT(*) FILTER (WHERE best_pos = 1) AS wins
            FROM (
                SELECT r.session_id, ri.manufacturer AS make,
                       MAX(r.points) AS best_pts, MIN(r.position) AS best_pos
                FROM results r
                JOIN riders   ri ON ri.id = r.rider_id
                JOIN sessions s  ON s.id  = r.session_id
                JOIN events   e  ON e.id  = s.event_id
                JOIN seasons  se ON se.id = e.season_id
                JOIN series   sr ON sr.id = se.series_id
                WHERE sr.abbrev = %s AND se.year = %s AND s.class = %s
                  AND s.type IN ('main', 'moto')
                  AND ri.manufacturer IS NOT NULL
                GROUP BY r.session_id, ri.manufacturer
            ) t
            GROUP BY make
            ORDER BY points DESC
            """,
            [series.upper(), year, cls],
        )
        for i, r in enumerate(rows, start=1):
            r["position"] = i
        out.append({"class": cls, "label": labels.get(cls, cls), "rows": rows})
    return out


# --- news ------------------------------------------------------------------
# Some feeds don't write a summary at all — they emit WordPress's syndication
# footer, "The post <headline> appeared first on <site>." (sometimes behind a
# sponsor tag). That's a third of everything we ingest, and shown as an article
# preview it reads like the app is broken, so strip it and let the caller treat
# the article as preview-less rather than print filler.
_FEED_BOILERPLATE_RE = re.compile(
    r"\s*The post\b.*?\bappeared first on\b.*?(?:\.|$)", re.I | re.S)
_MIN_SUMMARY_CHARS = 40


def _clean_summary(text):
    """A publisher's own blurb, or None when all they sent was boilerplate."""
    if not text:
        return None
    out = _FEED_BOILERPLATE_RE.sub(" ", text)
    out = re.sub(r"\s+", " ", out).strip(" -–—|·")
    return out if len(out) >= _MIN_SUMMARY_CHARS else None


def _news_rows(sql, params):
    rows = query(sql, params)
    for r in rows:
        r["summary"] = _clean_summary(r.get("summary"))
    return rows


@app.get("/news")
def news(limit: int = Query(20, le=100), source: str | None = None):
    sql = """
        SELECT a.id, a.title, a.url, a.summary, a.author, a.published_at,
               src.name AS source
        FROM news_articles a
        LEFT JOIN sources src ON src.id = a.source_id
        WHERE TRUE
    """
    params = []
    if source:
        sql += " AND src.name ILIKE %s"
        params.append(f"%{source}%")
    sql += " ORDER BY a.published_at DESC NULLS LAST LIMIT %s"
    params.append(limit)
    return _news_rows(sql, params)


@app.get("/news/article/{article_id}")
def news_article(article_id: int):
    """One story, so a notification tap can open it in-app without the app
    having to find it in a list it may not have loaded."""
    rows = _news_rows(
        """
        SELECT a.id, a.title, a.url, a.summary, a.author, a.published_at,
               src.name AS source
        FROM news_articles a
        LEFT JOIN sources src ON src.id = a.source_id
        WHERE a.id = %s
        """,
        [article_id],
    )
    if not rows:
        raise HTTPException(status_code=404, detail="article not found")
    return rows[0]


# Words that mark a headline as a big deal (wins, injuries, silly season…).
_BIG_NEWS_RE = re.compile(
    r"\b(wins?|victory|sweeps?|champion(ship)?|clinch\w*|injur\w*|surgery|"
    r"out for|sidelined|signs?|signing|re-signs?|breaking|retire\w*|"
    r"red plate|first career|penal\w*|suspend\w*|fined?)\b", re.I)


@app.get("/news/top")
def news_top(limit: int = Query(3, le=6)):
    """The big stories of the moment, for the app's Top Stories digest.

    Deterministic scoring over the last 48h: keyword hits in the headline,
    the same rider surname appearing across multiple outlets (everyone
    covers real news), and recency. Falls back to the newest items when
    nothing scores highly.
    """
    arts = query(
        """
        SELECT a.id, a.title, a.url, a.summary, a.published_at, src.name AS source
        FROM news_articles a
        LEFT JOIN sources src ON src.id = a.source_id
        WHERE COALESCE(a.published_at, a.fetched_at) >= now() - interval '48 hours'
        ORDER BY a.published_at DESC NULLS LAST
        LIMIT 60
        """
    )
    surnames = [r["s"] for r in query(
        """
        SELECT DISTINCT lower(split_part(full_name, ' ',
               array_length(string_to_array(full_name, ' '), 1))) AS s
        FROM riders WHERE length(full_name) > 0
        """
    ) if len(r["s"]) > 3]

    # How often each rider surname appears across DISTINCT outlets right now.
    mentions: dict[str, set] = {}
    for a in arts:
        hay = (a["title"] or "").lower()
        for sn in surnames:
            if sn in hay:
                mentions.setdefault(sn, set()).add(a["source"])

    now = datetime.datetime.now(datetime.timezone.utc)
    scored = []
    for a in arts:
        title = a["title"] or ""
        hay = title.lower()
        score = 3.0 * len(_BIG_NEWS_RE.findall(title))
        for sn, outlets in mentions.items():
            if sn in hay and len(outlets) > 1:
                score += 2.0 * len(outlets)   # cross-outlet story
        if a["published_at"]:
            hours = max(0.0, (now - a["published_at"]).total_seconds() / 3600)
            score += max(0.0, 2.0 - hours / 12)   # freshness nudge
        scored.append((score, a))

    scored.sort(key=lambda x: -x[0])
    out, seen_titles = [], set()
    for score, a in scored:
        key = (a["title"] or "").lower()[:60]
        if key in seen_titles:
            continue
        seen_titles.add(key)
        # Same cleaner as /news, so a story reads identically here and on its
        # own screen. The old check here only caught boilerplate at the very
        # start, so Swapmoto's "Presented by <sponsor> The post…" slipped past.
        summary = _clean_summary(re.sub(r"<[^>]+>", "", a["summary"] or "")) or ""
        out.append({
            "id": a["id"],
            "title": a["title"],
            "summary": summary[:280] + ("…" if len(summary) > 280 else ""),
            "source": a["source"],
            "url": a["url"],
            "published_at": a["published_at"],
            "big": score >= 3.0,
        })
        if len(out) >= limit:
            break
    return out


# --- riders ----------------------------------------------------------------
def _current_team(row):
    """A rider who has left his team and signed nowhere new has no current
    team: Sexton left Kawasaki on 10-23 and his page kept saying Monster Energy
    Kawasaki. True only while `team` is still the team he left, so a new
    signing ends it with nothing to clear. Older app builds just show no team."""
    if row.get("left_team") and _team_key(row["left_team"]) == _team_key(row.get("team")):
        row.update(team=None, manufacturer=None)
    else:
        row.update(left_team=None, left_on=None)
    return row


@app.get("/riders")
def riders(search: str | None = None, limit: int = Query(25, le=100)):
    sql = ("SELECT id, full_name, number, team, manufacturer, country, left_team, left_on "
           "FROM riders WHERE TRUE")
    params = []
    if search:
        sql += " AND full_name ILIKE %s"
        params.append(f"%{search}%")
    sql += " ORDER BY full_name LIMIT %s"
    params.append(limit)
    return [_current_team(r) for r in query(sql, params)]


@app.get("/riders/{rider_id}")
def rider(rider_id: int, year: int | None = None):
    info = query(
        "SELECT id, full_name, number, team, manufacturer, hometown, "
        "COALESCE(headshot_override, headshot_racerx, headshot_url) AS headshot_url, country, "
        "retired_after, left_team, left_on, "
        # The season the team above is from: over the winter it is next
        # season's announced team, and the app says so.
        "(SELECT max(year) FROM rider_seasons WHERE rider_id = riders.id) AS team_season "
        "FROM riders WHERE id = %s",
        [rider_id],
    )
    if not info:
        raise HTTPException(status_code=404, detail="rider not found")
    _current_team(info[0])
    standings_rows = query(
        """
        SELECT s.abbrev AS series, st.class, st.position, st.points,
               st.wins, st.podiums, lead.max_points - st.points AS gap,
               se.year, st.round_finishes
        FROM standings st
        JOIN seasons se ON se.id = st.season_id
        JOIN series  s  ON s.id  = se.series_id
        JOIN (
            SELECT season_id, class, MAX(points) AS max_points
            FROM standings GROUP BY season_id, class
        ) lead ON lead.season_id = st.season_id AND lead.class = st.class
        WHERE st.rider_id = %s
        ORDER BY s.id, st.class
        """,
        [rider_id],
    )
    # SMX rows in `standings` are the playoff SEEDING, not the championship.
    # Per SEASON, not by today's date: keyed on the current year, every rider
    # page showed the seeding (Hunter Lawrence "P1 820") from January 1 until
    # the next playoffs. A season with playoff tables shows the rider's line
    # from them, or none; one without (January to September) keeps the
    # seeding, which is the SMX points race until the playoffs start.
    for y in sorted({r["year"] for r in standings_rows if r.get("year")}):
        if _smx_playoff_ids(y):
            standings_rows = ([r for r in standings_rows
                               if not (r["series"] == "SMX" and r["year"] == y)]
                              + _smx_standing_lines(rider_id, y))
    for r in standings_rows:
        if r["series"] == "SMX" and not _smx_playoff_ids(r.get("year")):
            r["seeding"] = True
    # WMX points live on the series-points page, not in our standings table, so
    # a WMX rider would otherwise show no championship at all — and the app
    # gates its "Compare head-to-head" button on having one.
    wmx = _wmx_standing_lines(rider_id)
    if wmx:   # the overlay also files WMX in `standings`: one line, not two
        standings_rows = [r for r in standings_rows
                          if not (r["class"] == "WMX" and r.get("year") == wmx[0]["year"])]
    standings_rows = standings_rows + wmx
    # One season on the page: the one asked for, else the rider's latest.
    # Without this, January would list 2026's championships beside 2027's
    # with nothing telling them apart. The others are a chip away (`seasons`).
    seasons = sorted({r["year"] for r in standings_rows if r.get("year")},
                     reverse=True)
    preview = _rider_preview(rider_id, info[0], standings_rows, seasons)
    year = year if year in seasons else (seasons[0] if seasons else None)
    standings_rows = [r for r in standings_rows if r.get("year") == year]
    # The season on the page, not whatever he raced last: in 2027 a 2026
    # page listed 2027's races under 2026's championships.
    recent = query(
        """
        SELECT s.abbrev AS series, e.round_number, e.venue, sess.class,
               sess.label, res.position, res.points
        FROM results res
        JOIN sessions sess ON sess.id = res.session_id
        JOIN events   e    ON e.id    = sess.event_id
        JOIN seasons  se   ON se.id   = e.season_id
        JOIN series   s    ON s.id    = se.series_id
        WHERE res.rider_id = %s AND (%s::int IS NULL OR se.year = %s::int)
        ORDER BY e.event_date DESC NULLS LAST, sess.id
        LIMIT 20
        """,
        [rider_id, year, year],
    )
    races = query(
        """
        SELECT count(DISTINCT sess.event_id) AS rounds,
               count(*) FILTER (WHERE r.status IN ('dnf','dns','dsq')) AS dnfs
        FROM results r
        JOIN sessions sess ON sess.id = r.session_id
        JOIN events   e    ON e.id    = sess.event_id
        JOIN seasons  se   ON se.id   = e.season_id
        WHERE r.rider_id = %s AND se.year = %s
        """,
        [rider_id, year],
    ) if year else []
    return {
        "rider": info[0],
        "season": year,
        "seasons": seasons,
        "preview": preview,
        "season_stats": _season_line(standings_rows, races[0] if races else None,
                                     year),
        "standings": [{k: v for k, v in r.items()
                       if k not in ("round_finishes", "seeding")}
                      for r in standings_rows],
        "recent_results": recent,
    }


def _upcoming_season(after_year):
    """The season after `after_year`, if its calendar is in: the one a
    preview can be shown for. None until a round of it is scheduled."""
    if after_year is None:
        return None
    rows = query(
        """
        SELECT 1 FROM events e JOIN seasons se ON se.id = e.season_id
        WHERE se.year = %s LIMIT 1
        """, [after_year + 1])
    return after_year + 1 if rows else None


def _season_start(series, year):
    """The first round of one series in `year` while it is still ahead; None
    once it has run (a "starts Jan 9" card read in February is wrong) or if
    none is scheduled."""
    rows = query(
        """
        SELECT e.id AS event_id, e.round_number, e.venue, e.city, e.state,
               e.event_date, e.start_time_utc
        FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE s.abbrev = %s AND se.year = %s
        ORDER BY e.event_date, e.round_number LIMIT 1
        """, [series, year])
    if not rows or str(rows[0]["event_date"]) < datetime.date.today().isoformat():
        return None
    return dict(rows[0], series=series)


def _rider_preview(rider_id, info, standings_rows, seasons):
    """What is known of a rider's NEXT season before it has a result: the
    team and bike announced for it (or that none has been), whether he has
    retired, and when his season starts. Nothing guessed: the number is the
    AMA's (src/pipeline/national_numbers.py), and there is no class or region
    until an announcement or an entry list says so. None once the season has
    standings — from then it is an ordinary season on the page."""
    last = seasons[0] if seasons else None
    nxt = _upcoming_season(last)
    if nxt is None:
        return None
    rs = query(
        """
        SELECT team, manufacturer, number, class, source, series, kind
        FROM rider_seasons WHERE rider_id = %s AND year = %s
        """, [rider_id, nxt])
    rs = rs[0] if rs else {}
    retired = info.get("retired_after") is not None and info["retired_after"] < nxt
    # Where his season starts is NOT inferred from what he raced last year:
    # that put Jett Lawrence and the Coenens on a May start. Each series'
    # opener is a fact; which ones he races is only known from his deal
    # (`series`, curated) or, later, the entry lists.
    scope = [rs["series"]] if rs.get("series") else ["SX", "MX"]
    starts = [] if retired else [x for x in (_season_start(s, nxt) for s in scope) if x]
    return {
        "year": nxt,
        "retired": retired,
        "retired_after": info.get("retired_after") if retired else None,
        "team": rs.get("team"),
        "manufacturer": rs.get("manufacturer"),
        "number": rs.get("number"),
        # 'news' = announced (two outlets agreed); 'entry_list' = the series'
        # own entry list for a round of that season.
        "source": rs.get("source"),
        "series_only": rs.get("series"),
        "kind": rs.get("kind"),
        "class": rs.get("class"),
        "starts": starts,
    }


@app.get("/season-preview")
def season_preview(series: str):
    """The coming season, before it has a result: its calendar for this
    series, the confirmed rider moves and the retirements. Only what is
    known — no table of zeros, no guessed classes. `null` when there is no
    coming season (its calendar is not in) or this series has already begun
    it (its standings exist; then it is an ordinary season). Always `null` for
    SMX: its field is whoever qualifies on points, so nobody can be confirmed
    in advance, and its `standings` rows are the seeding (a 2027 chip appeared
    when the 2027 dates arrived, listing Hunter Lawrence as "2026: P1"; he
    finished third)."""
    ser = series.upper()
    if ser == "SMX":
        return None
    have = query(
        """
        SELECT max(se.year) AS y FROM standings st
        JOIN seasons se ON se.id = st.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE s.abbrev = %s
        """, [ser])
    last = (have[0]["y"] if have else None) or (_current_year() - 1)
    nxt = _upcoming_season(last)
    if nxt is None:
        return None
    cal = query(
        """
        SELECT count(*) AS rounds, min(e.event_date) AS first_date,
               max(e.event_date) AS last_date
        FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE s.abbrev = %s AND se.year = %s
        """, [ser, nxt])[0]
    # A move is a bike or a team that differs from what the rider raced last
    # season (or a rider with no last season at all). Last season's bike is
    # the one the official tables list him on (standings.bike), not our
    # rider_seasons row: those were written from the riders table, which by
    # then could already hold the NEW team (McElrath's 2026 row says Beta;
    # he raced a Honda). Last season's team is shown only where its bike
    # does not contradict the official one. Ordered by how high he finished last
    # season, so the names people know come first.
    moves = query(
        """
        WITH last_bike AS (
            -- Last season's bike in THIS series where he raced it, else his
            -- first other one: McElrath was a Honda in Supercross and a Beta
            -- by the playoffs.
            SELECT DISTINCT ON (st.rider_id) st.rider_id, st.bike,
                   min(st.position) OVER (PARTITION BY st.rider_id) AS best_last,
                   -- last season's class IN THIS SERIES ("250 West" -> 250)
                   (SELECT split_part(st2.class, ' ', 1) FROM standings st2
                      JOIN seasons se2 ON se2.id = st2.season_id
                      JOIN series  s2  ON s2.id  = se2.series_id
                     WHERE st2.rider_id = st.rider_id AND se2.year = se.year
                       AND s2.abbrev = %s AND st2.class <> 'WMX'
                     LIMIT 1) AS from_class
            FROM standings st
            JOIN seasons se ON se.id = st.season_id
            JOIN series  s  ON s.id  = se.series_id
            WHERE se.year = %s
            ORDER BY st.rider_id, (st.bike IS NULL), (s.abbrev = %s) DESC, s.id
        )
        SELECT * FROM (
            SELECT ri.id AS rider_id, ri.full_name,
                   COALESCE(ri.headshot_override, ri.headshot_racerx, ri.headshot_url) AS headshot_url,
                   CASE WHEN lb.bike IS NULL OR prev.manufacturer IS NULL
                          OR lower(prev.manufacturer) = lower(lb.bike)
                        THEN prev.team END AS from_team,
                   COALESCE(lb.bike, prev.manufacturer) AS from_make,
                   cur.team AS to_team, cur.manufacturer AS to_make, cur.source,
                   cur.kind, cur.series AS series_only,
                   lb.from_class, cur.class AS to_class,
                   lb.best_last,
                   (prev.rider_id IS NULL AND lb.rider_id IS NULL) AS new_rider
            FROM rider_seasons cur
            JOIN riders ri ON ri.id = cur.rider_id
            LEFT JOIN rider_seasons prev
                   ON prev.rider_id = cur.rider_id AND prev.year = %s
            LEFT JOIN last_bike lb ON lb.rider_id = cur.rider_id
            WHERE cur.year = %s
              -- A Supercross-only deal is not a Pro Motocross move.
              AND (cur.series IS NULL OR cur.series = %s)
        ) m
        WHERE new_rider
           -- Coming in full-time from abroad: the Coenens' MXGP and US teams
           -- share a name, so no team or bike comparison would find them.
           OR kind = 'arrival'
           -- Stepping up a class with the same team is still a move.
           OR (from_class IS NOT NULL AND to_class IS NOT NULL
               AND from_class <> to_class)
           OR lower(coalesce(from_make, '')) <> lower(coalesce(to_make, ''))
           -- Spelling is not a move: "Redbull KTM" and "Red Bull KTM" are one
           -- team (Beaumer re-signed; he did not change teams).
           OR (from_team IS NOT NULL
               AND regexp_replace(lower(from_team), '[^a-z0-9]', '', 'g')
                   <> regexp_replace(lower(coalesce(to_team, '')), '[^a-z0-9]', '', 'g'))
        ORDER BY best_last NULLS LAST, full_name
        """, [ser, nxt - 1, ser, nxt - 1, nxt, ser])
    retired = query(
        """
        SELECT id AS rider_id, full_name, retired_after,
               COALESCE(headshot_override, headshot_racerx, headshot_url) AS headshot_url
        FROM riders WHERE retired_after = %s ORDER BY full_name
        """, [nxt - 1])
    return {
        "year": nxt,
        "series": ser,
        "rounds": cal["rounds"],
        "first_date": cal["first_date"],
        "last_date": cal["last_date"],
        "starts": _season_start(ser, nxt),
        "moves": moves,
        "retired": retired,
    }


def _team_key(team):
    """A team name with case, spaces and punctuation gone: "Redbull KTM" and
    "Red Bull KTM" are one team."""
    return "".join(ch for ch in (team or "").lower() if ch.isalnum())


_OTHER_SERIES_TOP = 20     # a rider from the other series' top 20 is someone people look for


def build_lineup(ser, cls, std, cur, prev, bikes, retired_ids, other=None,
                 entered=None, left=None):
    """One class's coming-season lineup, from what is known. Pure, so it can
    be tested without a database.

      std     last season's standings rows in THIS series: rider_id, class,
              position, bike, full_name, headshot_url
      cur     the coming season's rider_seasons rows: rider_id, team,
              manufacturer, class, series, kind, source, full_name,
              headshot_url, best_last
      prev    {rider_id: last season's rider_seasons row}
      bikes   {rider_id: last season's official bike in any series}
      retired_ids  riders who retired after last season
      other   last season's standings rows in the OTHER series (same shape
              plus `series`): its top riders of this class are candidates too.
              Jett Lawrence raced no 2026 Supercross, and a 2027 Supercross 450
              list without him read as "not racing".
      entered {rider_id: {series: class}} — the coming season's entry lists
              and results, per series ("250 West" when the region is known).

    A class counts as confirmed in THIS series only from an announcement
    (`announced_class`, both series unless the deal is scoped) or from this
    series' own entries. `class` alone is not enough: an A1 entry list writes
    it for every Supercross rider and says nothing about Pro Motocross.

    `confirmed` — riders whose coming-season class in this series is known
    (announced, or from an entry list), with what changed. `not_confirmed`
    — last season's riders of this class with nothing known yet (or a new
    deal that names no class), dimmed in the app; never a guess at where
    they will be. `retired` — last season's riders of this class who
    retired. A 250 rider's region is shown only when it was announced:
    otherwise he is on both SX 250 lists, marked so.
    """
    base = (cls or "").split(" ")[0].upper()
    region = cls.split(" ", 1)[1] if ser == "SX" and " " in (cls or "") else None
    mine = {r["rider_id"]: r for r in std if r["class"] == cls}
    last_cls = {}
    for r in std:
        last_cls.setdefault(r["rider_id"], r["class"].split(" ")[0])
    last_bike = {r["rider_id"]: r["bike"] for r in std if r.get("bike")}

    entered = entered or {}
    confirmed, placed, elsewhere = [], set(), set()
    for c in cur:
        rid = c["rider_id"]
        if rid in retired_ids:
            continue
        if c.get("series") and c["series"] != ser:
            elsewhere.add(rid)          # a Supercross-only deal: not in Pro Motocross
            continue
        here = entered.get(rid, {}).get(ser) or c.get("announced_class")
        if not here:
            continue                    # nothing confirms a class in THIS series
        placed.add(rid)
        c = dict(c, **{"class": here})
        c_base, _, c_region = c["class"].partition(" ")
        if c_base.upper() != base:
            continue
        if region and c_region and c_region.lower() != region.lower():
            continue
        p = prev.get(rid) or {}
        from_make = last_bike.get(rid) or bikes.get(rid) or p.get("manufacturer")
        # Last season's team only where its bike doesn't contradict the
        # official one (McElrath's 2026 row had his 2027 Beta team in it).
        from_team = p.get("team") if (not p.get("manufacturer") or not from_make
                                      or p["manufacturer"].lower() == from_make.lower()) else None
        confirmed.append({
            "rider_id": rid, "full_name": c["full_name"],
            "headshot_url": c.get("headshot_url"),
            "team": c.get("team"), "manufacturer": c.get("manufacturer"),
            "source": c.get("source"), "kind": c.get("kind"),
            "series_only": c.get("series"),
            "region_known": bool(c_region) if ser == "SX" and base == "250" else None,
            "from_team": from_team, "from_make": from_make,
            "from_class": last_cls.get(rid),
            "to_class": c_base,
            "moved": bool(
                c.get("kind") == "arrival"
                or (last_cls.get(rid) and last_cls[rid] != c_base)
                or (from_make and c.get("manufacturer")
                    and from_make.lower() != c["manufacturer"].lower())
                or (from_team and _team_key(from_team) != _team_key(c.get("team")))),
            "best_last": c.get("best_last"),
        })
    confirmed.sort(key=lambda r: (r["best_last"] is None, r["best_last"] or 0, r["full_name"]))

    new_deal = {c["rider_id"]: c for c in cur
                if c["rider_id"] not in placed
                and (not c.get("series") or c["series"] == ser)}
    # Last season's riders of this class: this series first, then the other
    # series' top riders of the same class who didn't race this one. A
    # Supercross 250 region for an outdoors-only rider is unknown, so he is
    # on both 250 lists, like a confirmed rider with no announced region.
    cands = [dict(r, series=ser) for r in sorted(
        mine.values(), key=lambda r: r["position"] or 999)]
    # Anyone who raced THIS series last season belongs to the class he raced
    # in it: Deegan (SX 250 West, MX 450) is not an SX 450 candidate, nor is
    # Davies (SX 250 East) a 250 West one.
    seen = {r["rider_id"] for r in std}
    for r in sorted(other or [], key=lambda r: r["position"] or 999):
        rid = r["rider_id"]
        if (rid in seen or (r["position"] or 999) > _OTHER_SERIES_TOP
                or r["class"].split(" ")[0].upper() != base):
            continue
        seen.add(rid)
        cands.append(r)
    not_confirmed, retired = [], []
    for r in cands:
        rid = r["rider_id"]
        if rid in retired_ids:
            if r["series"] == ser:
                retired.append({"rider_id": rid, "full_name": r["full_name"],
                                "headshot_url": r.get("headshot_url"),
                                "position": r["position"]})
            continue
        if rid in placed or rid in elsewhere:
            continue
        d = new_deal.get(rid)
        last_team = (prev.get(rid) or {}).get("team")
        # Entered the OTHER series this season (an A1 entry list): said as
        # such, not as a class confirmed here.
        other_series = sorted(s for s in entered.get(rid, {}) if s != ser)
        not_confirmed.append({
            "rider_id": rid, "full_name": r["full_name"],
            "headshot_url": r.get("headshot_url"),
            "last_series": r["series"],
            "last_position": r["position"], "last_make": r.get("bike"),
            "last_team": last_team,
            # A deal that named no class: re-signed only if it is the same team.
            "new_team": d.get("team") if d else None,
            "new_make": d.get("manufacturer") if d else None,
            "re_signed": bool(d and _team_key(d.get("team")) == _team_key(last_team)),
            "entered_other": other_series,
            "left_team": (left or {}).get(rid),
        })
    return {"confirmed": confirmed, "not_confirmed": not_confirmed, "retired": retired}


def _preview_year(ser):
    """The coming season for one series, while it has no standings yet."""
    have = query(
        """
        SELECT max(se.year) AS y FROM standings st
        JOIN seasons se ON se.id = st.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE s.abbrev = %s
        """, [ser])
    last = (have[0]["y"] if have else None) or (_current_year() - 1)
    return _upcoming_season(last)


@app.get("/season-lineup")
def season_lineup(series: str, klass: str = Query(..., alias="class")):
    """One class's lineup for the coming season, before it has a result:
    confirmed riders (with what changed), last season's riders not confirmed
    yet, and retirements. `null` once the season has standings — then the
    real table is the answer. Always `null` for SMX (see season_preview)."""
    ser = series.upper()
    nxt = None if ser == "SMX" else _preview_year(ser)
    if nxt is None:
        return None
    std = query(
        """
        SELECT st.rider_id, st.class, st.position, st.bike, r.full_name,
               COALESCE(r.headshot_override, r.headshot_racerx, r.headshot_url) AS headshot_url
        FROM standings st
        JOIN seasons se ON se.id = st.season_id
        JOIN series  s  ON s.id  = se.series_id
        JOIN riders  r  ON r.id  = st.rider_id
        WHERE s.abbrev = %s AND se.year = %s
        """, [ser, nxt - 1])
    cur = query(
        """
        SELECT rs.rider_id, rs.team, rs.manufacturer, rs.class, rs.series, rs.kind,
               rs.source, rs.announced_class, r.full_name,
               COALESCE(r.headshot_override, r.headshot_racerx, r.headshot_url) AS headshot_url,
               (SELECT min(st.position) FROM standings st
                  JOIN seasons se ON se.id = st.season_id
                 WHERE st.rider_id = rs.rider_id AND se.year = %s) AS best_last
        FROM rider_seasons rs JOIN riders r ON r.id = rs.rider_id
        WHERE rs.year = %s
        """, [nxt - 1, nxt])
    prev = {r["rider_id"]: r for r in query(
        "SELECT rider_id, team, manufacturer FROM rider_seasons WHERE year = %s", [nxt - 1])}
    bikes = {}
    for r in query(
            """
            SELECT st.rider_id, st.bike FROM standings st
            JOIN seasons se ON se.id = st.season_id
            JOIN series  s  ON s.id  = se.series_id
            WHERE se.year = %s AND st.bike IS NOT NULL ORDER BY s.id
            """, [nxt - 1]):
        bikes.setdefault(r["rider_id"], r["bike"])
    retired_ids = {r["id"] for r in query(
        "SELECT id FROM riders WHERE retired_after IS NOT NULL AND retired_after < %s", [nxt])}
    other = query(
        """
        SELECT st.rider_id, st.class, st.position, st.bike, r.full_name, s.abbrev AS series,
               COALESCE(r.headshot_override, r.headshot_racerx, r.headshot_url) AS headshot_url
        FROM standings st
        JOIN seasons se ON se.id = st.season_id
        JOIN series  s  ON s.id  = se.series_id
        JOIN riders  r  ON r.id  = st.rider_id
        WHERE s.abbrev IN ('SX', 'MX') AND s.abbrev <> %s AND se.year = %s
        """, [ser, nxt - 1])
    entered = {}
    for r in query(
            """
            SELECT rider_id, series,
                   class || CASE WHEN region IS NOT NULL THEN ' ' || region ELSE '' END AS cls
            FROM rider_entries WHERE year = %s
            UNION
            SELECT res.rider_id, s.abbrev,
                   sess.class || CASE WHEN s.abbrev = 'SX' AND sess.class = '250'
                                        AND e.region_250 IN ('E', 'W')
                                      THEN CASE e.region_250 WHEN 'E' THEN ' East' ELSE ' West' END
                                      ELSE '' END
            FROM results res
            JOIN sessions sess ON sess.id = res.session_id
            JOIN events   e    ON e.id    = sess.event_id
            JOIN seasons  se   ON se.id   = e.season_id
            JOIN series   s    ON s.id    = se.series_id
            WHERE se.year = %s AND res.rider_id IS NOT NULL
              AND sess.class IN ('450', '250', 'WMX')
            """, [nxt, nxt]):
        entered.setdefault(r["rider_id"], {}).setdefault(r["series"], r["cls"])
    left = {r["id"]: r["left_team"] for r in query(
        "SELECT id, team, left_team FROM riders WHERE left_team IS NOT NULL")
        if _team_key(r["left_team"]) == _team_key(r["team"])}
    out = build_lineup(ser, klass, std, cur, prev, bikes, retired_ids, other, entered, left)
    return dict(out, year=nxt, series=ser, **{"class": klass})


def _season_line(rows, races, year):
    """A rider's season in ROUNDS, built from the championship rows shown under
    it so the two can never disagree. It used to count every main and moto:
    Hunter Lawrence's 2026 read 18 wins over championships saying 5 + 6 + 0.

    Best/avg are round finishes off the official tables (None until the
    overlay has stored them); DNFs stay per race — a DNF is a race event.
    """
    if not rows or year is None:
        return None
    # Seeding rows carry no rounds of their own (their points are the SX and
    # MX rounds already counted); they must not blank best/average.
    raced = [r for r in rows if not r.get("seeding")]
    fins = [f for r in raced for f in (r.get("round_finishes") or [])]
    known = bool(raced) and all(r.get("round_finishes") is not None for r in raced)
    # Championship rounds, like the wins beside them (Lachlan Turner's WMX
    # race at the SMX final is a round she rode, not one the title counted).
    rounds = len(fins) if known else ((races or {}).get("rounds") or 0)
    return {
        "year": year,
        "rounds": rounds,
        "races": rounds,                    # what app builds < 1.7.0 read
        "wins": sum(r.get("wins") or 0 for r in rows),
        "podiums": sum(r.get("podiums") or 0 for r in rows),
        "best_finish": min(fins) if fins and known else None,
        "avg_finish": round(sum(fins) / len(fins), 1) if fins and known else None,
        "dnfs": (races or {}).get("dnfs") or 0,
    }


# --- live timing -------------------------------------------------------------
# See docs/live-timing-api.md: live.supermotocross.com reads public JSON from
# Live Race Media's S3 bucket, keyed by an event id we derive from the event's
# results page and cache in events.lrm_id.
_LRM_S3 = "https://s3.amazonaws.com/assets.liveracemedia.com/event_files"
_LRM_HEADERS = {"User-Agent": "MotoTracker/0.1 (personal project)"}
_SMX_ID_RE = re.compile(r"view_event&(?:amp;)?id=(\d+)")
_LRM_ID_RE = re.compile(r"event_files/(\d+)/")


def _derive_lrm_id(event_id: int, source_url: str | None) -> str | None:
    """Scrape the event's results page for its Live Race Media id and cache it."""
    m = _SMX_ID_RE.search(source_url or "")
    if not m:
        return None
    try:
        resp = requests.get(
            f"https://results.supermotocross.com/results/?p=view_event&id={m.group(1)}",
            headers=_LRM_HEADERS, timeout=15,
        )
        found = _LRM_ID_RE.search(resp.text)
    except requests.RequestException:
        return None
    if not found:
        return None
    lrm_id = found.group(1)
    with _pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE events SET lrm_id = %s WHERE id = %s",
                        (lrm_id, event_id))
    return lrm_id


def _lrm_json(lrm_id: str, name: str):
    try:
        resp = requests.get(f"{_LRM_S3}/{lrm_id}/{name}.json",
                            headers=_LRM_HEADERS, timeout=10)
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError):
        return None


# The live feed is the ONLY source that knows every rider's bike (the results
# site's BIKE/BRAND columns are empty everywhere) — so while a race runs,
# permanently capture manufacturers for riders our team-name parsing missed.
# Per-process seen-set keeps this to one DB write per rider per deploy.
_MAKE_BACKFILL_SEEN: set = set()


def _backfill_manufacturers(riders):
    pairs = []
    for r in riders:
        name, make_raw = r.get("name"), r.get("manufacturer")
        if not name or not make_raw or name.lower() in _MAKE_BACKFILL_SEEN:
            continue
        make = _make_from_team(make_raw)   # normalizes GASGAS/GAS GAS etc.
        if make:
            pairs.append((name, make))
    if not pairs:
        return
    try:
        with _pool.connection() as conn:
            with conn.cursor() as cur:
                for name, make in pairs:
                    cur.execute(
                        "UPDATE riders SET manufacturer = %s "
                        "WHERE lower(full_name) = lower(%s) "
                        "  AND manufacturer IS NULL",
                        (make, name),
                    )
                    _MAKE_BACKFILL_SEEN.add(name.lower())
    except Exception:
        pass   # enrichment only — never disturb the live payload


def _rider_status(r: dict) -> str:
    if r.get("IsDisqualified"):
        return "dsq"
    if r.get("IsDidNotStart"):
        return "dns"
    if r.get("IsDidNotFinish") or r.get("IsBroken"):
        return "dnf"
    return "running"


# --- "is the day actually over?" -------------------------------------------
# The race window alone is a bad liveness signal: it runs hours past the last
# checkered flag, which left Race Day stuck on red LIVE and Live Activities
# parked on lock screens showing "Waiting for the gate…". So we also look at
# the feed itself and retire the day once the program's FINAL race is done.
#
# Matching the final race per series matters — a moto finishing mid-program
# must NOT end the day (there's another one coming), only the last one does.
_FINAL_RACE_RE = {
    "MX":  re.compile(r"450.*moto\D*2\b", re.I),          # 450 Moto #2 closes MX
    "SX":  re.compile(r"450.*(?:main|race\D*3\b)", re.I),  # 450 Main (or Race #3, Triple Crown)
    # SMX playoffs: we have never ingested one, and the series-points page
    # names rounds rather than sessions, so whether a round closes on a Main or
    # a second Moto is genuinely unknown. Match EITHER. This is a detector, not
    # a claim — being permissive only means the day retires promptly under
    # whichever format turns up, and getting it wrong the other way leaves the
    # lock screen and the Next Race widget sitting on a finished round.
    "SMX": re.compile(r"450.*(?:main|moto\D*2\b)", re.I),
}
# Keep the final running order up briefly after the checkered so the finish is
# visible, then hand over to the official results.
_DAY_DONE_GRACE_S = 600
_DAY_DONE_AT: dict = {}   # event_id -> monotonic stamp of first "final race done"


def _race_finished(timing) -> bool:
    """True when the on-track race has taken the checkered / gone official."""
    clock = timing.get("clock") or {}
    flag = str(clock.get("flag") or "").lower()
    status = str(timing.get("race_status") or "").lower()
    remaining = clock.get("remaining")
    if "checker" in flag or "finish" in flag:
        return True
    if any(k in status for k in ("complete", "official", "finish")):
        return True
    msgs = " ".join(str(a.get("m") or "") for a in (timing.get("announcements") or []))
    if "checkered" in msgs.lower():
        # Belt-and-braces: the clock also has to have run out, so a checkered
        # from the PREVIOUS race can't retire the day while the next one runs.
        return not remaining or float(remaining) <= 0
    return False


# How long a session can sit completely motionless before we stop believing it.
# Two different lies were being told at Budds Creek and both look like this:
#   - WMX Moto 1 ran out and the feed simply sat there. No checkered we could
#     see, so `racing` never cleared and the app said LIVE for three hours after
#     the riders had left the track.
#   - The provider publishes a grid — everyone on zero laps, full clock — as
#     much as a DAY early. Saturday's 8 AM qualifying was on the lock screen at
#     11:51 PM Friday, and Saturday's WMX Moto 2 was "on the gate" all Friday
#     afternoon.
# A finished session and a long-published grid are the same shape: a clock that
# isn't counting and an order that has stopped moving. Time is the only thing
# that separates either from a real race.
_STALL_RACING_S = 240      # 4 min frozen after the clock dies = it's over
_STALL_STAGED_S = 1800     # 30 min of an unchanged grid = not a real gate

# ...unless the racing itself is paused, which looks EXACTLY the same: dead
# clock, frozen order, nobody on track. A red flag or a weather hold routinely
# runs 30-90 minutes, and treating that as a phantom grid retires the round and
# puts final results on the lock screen while the mains are still to come.
#
# What separates the two is WHEN. The bug this stall rule was written for was a
# grid sitting at 11:51 PM for an 8 AM session — a day out of place. A pause
# happens during the racing hours. So inside them, a stalled grid means waiting;
# outside them it means the grid is not real.
# Widened 09-12 from one hour to eight. Columbus was rained out all morning and
# the board read "250 Unseeded Qualifying 1 · on the gate" at 09:44 — five hours
# before the gate, so outside the old window, so a stalled grid could only be
# called a phantom (go dark) and never a delay (say so). Eight hours back covers
# a race day from first practice while staying nowhere near the grid a provider
# publishes the night before: Friday 23:00 is sixteen hours out and still reads
# as a phantom, which is the Unadilla protection this rule exists for.
_DELAY_WINDOW_PRE_S = 8 * 3600    # from eight hours before the stored start...
_DELAY_WINDOW_POST_S = 9 * 3600   # ...to nine hours after it


def _racing_is_merely_paused(ev, now=None) -> bool:
    """Is this dead grid a delay rather than a grid published early?

    Deliberately a clock question, not a weather one. We cannot know WHY the
    track is quiet — rain, a red flag, a medical hold, track repair — and
    claiming a reason we do not have is the failure this app keeps repeating.
    All we can honestly say is that racing was due and nothing is moving.
    """
    start = ev.get("start_time_utc")
    if start is None:
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=datetime.timezone.utc)
    delta = (now - start).total_seconds()
    return -_DELAY_WINDOW_PRE_S <= delta <= _DELAY_WINDOW_POST_S


def _order_signature(timing) -> str:
    """The running order as one comparable string.

    Position, number and lap count for the front of the field — enough that any
    real racing changes it, and nothing else does. Deliberately not the gaps:
    those jitter by thousandths even when the field is parked, which would make
    a dead feed look alive forever.
    """
    return "|".join(
        f"{r.get('position')}:{r.get('number')}:{r.get('laps')}"
        for r in (timing.get("riders") or [])[:12])


def _clock_is_ticking(timing) -> bool:
    clock = timing.get("clock") or {}
    try:
        return float(clock.get("remaining") or 0) > 0
    except (TypeError, ValueError):
        return False


def _retire_round(event_id) -> None:
    """Mark a round finished, durably.

    day_complete lives in a per-process dict, so a restart forgets it — and
    everything downstream (the Next Race widget, /schedule/next) keys off
    status, not that flag. Writing it the moment the racing is demonstrably
    over retires the round then, rather than hours later when the clock window
    happens to close.
    """
    try:
        with _pool.connection() as conn:
            conn.execute("UPDATE events SET status = 'final' "
                         "WHERE id = %s AND status <> 'final'", (event_id,))
    except Exception:
        pass   # cosmetic; the timed window still retires it later


def _feed_is_stalled(timing, unchanged_for_s: float, state: str) -> bool:
    """Has this session stopped being real?

    `unchanged_for_s` is how long the running order has looked exactly like it
    does now. A racing session that has run out of clock and stopped moving is
    finished. A staged grid nobody has touched in half an hour was published
    early and is not on the gate.
    """
    if _clock_is_ticking(timing):
        return False
    limit = _STALL_STAGED_S if state == "staged" else _STALL_RACING_S
    return unchanged_for_s >= limit


# Per-race memory of when the order last actually changed. Keyed by race name so
# the next session starts its own clock rather than inheriting the last one's.
_ORDER_WATCH: dict = {}
_ORDER_WATCH_LOCK = threading.Lock()


def _unchanged_for(race_name: str, signature: str, now: float) -> float:
    """Seconds this race's order has looked exactly like this."""
    key = str(race_name or "")
    with _ORDER_WATCH_LOCK:
        prev = _ORDER_WATCH.get(key)
        if prev is None or prev[0] != signature:
            _ORDER_WATCH[key] = (signature, now)
            if len(_ORDER_WATCH) > 40:        # a race weekend is ~25 sessions
                for k in list(_ORDER_WATCH)[:10]:
                    _ORDER_WATCH.pop(k, None)
            return 0.0
        return now - prev[1]


def _is_final_race_of_day(race_name, series) -> bool:
    pat = _FINAL_RACE_RE.get(str(series or "").upper())
    return bool(pat and race_name and pat.search(str(race_name)))


def _race_started(timing) -> bool:
    """Has the session actually gone green? The feed publishes the grid (with a
    full clock and everyone on 0 laps) once a session is staged, well before the
    gate drops — so 'a session exists' must not be read as 'racing'. It's live
    once the clock has ticked, someone has completed a lap, or race control has
    flagged green."""
    riders = timing.get("riders") or []
    max_laps = max((r.get("laps") or 0) for r in riders) if riders else 0
    if max_laps > 0:
        return True
    clock = timing.get("clock") or {}
    try:
        if float(clock.get("elapsed") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    msgs = " ".join(str(a.get("m") or "") for a in
                    (timing.get("announcements") or [])).lower()
    return "green" in msgs or "gate drop" in msgs or "holeshot" in msgs


# --- live combined qualifying -------------------------------------------------
# Qualifying is only about fastest lap, and the TV shows ONE overall board across
# both groups — not each group's in-session order. So during qualifying we merge
# every rider's best lap across all their qualifying sessions (the live group
# from the LRM feed + the already-finished groups from cached results) into a
# single class-wide leaderboard sorted by best lap, mirroring the broadcast.
_QUAL_CLASS_RE = re.compile(r"\b(250|450)\b")


def _lap_to_secs(v):
    """Best-lap value -> seconds. Handles '2:16.623 (5)' (the results page tacks
    on the lap number), '2:12.562', and the LRM feed's bare seconds float."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    m = re.match(r"(\d+):(\d+(?:\.\d+)?)", s)          # M:SS.mmm ( lap# )
    if m:
        return int(m.group(1)) * 60 + float(m.group(2))
    m = re.match(r"(\d+(?:\.\d+)?)", s)                # bare seconds
    if m:
        x = float(m.group(1))
        return x if x > 0 else None
    return None


def _secs_to_lap(x):
    if x is None:
        return None
    m = int(x // 60)
    s = x - m * 60
    return f"{m}:{s:06.3f}" if m else f"{s:.3f}"


def _cached_session_results(sid, p):
    """Session results from cache only (never scrapes) — keeps /live fast."""
    hit = _sessions_cache_get((p, sid))
    if hit is not None:
        return hit
    return _db_cache_get(f"{p}:{sid}")


# How much faster than the field's leading group a lap may be before we stop
# believing it, and how big a field we need before judging at all.
_LAP_OUTLIER_MARGIN = 0.07
_LAP_OUTLIER_MIN_FIELD = 6


def _credible_lap_floor(all_secs):
    """The fastest a lap can credibly be, judged against the rest of the field.

    In the closing seconds of 250 qualifying at Budds Creek the feed published
    "#180 Landen Gordon new fastest lap of 1:45.742" — eleven seconds clear of a
    field covered by under two. The official result has him fourth on 1:57.173.
    We took it, made him P1, and posted the session COMPLETE with the wrong
    winner and every gap wrong behind it. One bad number rewrote a session.

    Measured against the MEDIAN of the leading group, deliberately:
      - a median shrugs off the very outlier we are hunting, where a mean would
        be dragged toward it and help it look reasonable;
      - the leading group rather than the whole field, because a combined board
        merges factory riders with privateers several seconds slower, and their
        pace would drop the bar far enough for a bogus lap to clear it.

    Returns None when the field is too small to judge — better to publish an odd
    lap than to start rejecting real ones off two data points.
    """
    clean = sorted(s for s in all_secs
                   if isinstance(s, (int, float)) and s > 0)
    if len(clean) < _LAP_OUTLIER_MIN_FIELD:
        return None
    lead = clean[:10]
    mid = len(lead) // 2
    median = lead[mid] if len(lead) % 2 else (lead[mid - 1] + lead[mid]) / 2
    return median * (1 - _LAP_OUTLIER_MARGIN)


def _combined_qualifying(race_name, live_riders):
    """One class-wide qualifying board (best lap across both groups), or None."""
    if not race_name or "qualif" not in race_name.lower():
        return None
    m = _QUAL_CLASS_RE.search(race_name)
    if not m:
        return None
    cls = m.group(1)

    # Every lap each rider is credited with, kept rather than reduced to a best
    # straight away. A rider's fastest lap can be the bogus one, and throwing
    # the rider away with it would have deleted Landen Gordon from the board he
    # legitimately sat fourth on.
    cand = {}   # number -> {name, manufacturer, team, on_track, laps[]}

    def add(number, name, secs, manu, team, on_track):
        number = (str(number or "")).strip()
        if not number or secs is None:
            return
        rec = cand.setdefault(number, {"number": number, "name": name,
                                       "manufacturer": manu, "team": team,
                                       "on_track": False, "laps": []})
        rec["laps"].append(secs)
        rec["on_track"] = rec["on_track"] or bool(on_track)
        # First non-empty wins: the live feed and the posted results disagree on
        # spelling, and a later blank must not wipe a name we already have.
        for key, val in (("name", name), ("manufacturer", manu), ("team", team)):
            if val and not rec.get(key):
                rec[key] = val

    for r in (live_riders or []):
        add(r.get("number"), r.get("name"), _lap_to_secs(r.get("best_lap")),
            r.get("manufacturer"), r.get("team"), True)

    try:
        sessions = live_sessions().get("sessions", [])
    except Exception:
        sessions = []
    for s in sessions:
        if s.get("kind") != "qualifying" or cls not in (s.get("label") or ""):
            continue
        res = _cached_session_results(s.get("id"), s.get("p") or "view_race_result")
        for row in ((res or {}).get("results") or []):
            add(row.get("number"), row.get("name"), _lap_to_secs(row.get("primary")),
                row.get("manufacturer"), row.get("team"), False)

    # Now that the whole field is in, we can tell a great lap from a fictional
    # one. A rider whose only lap is rejected drops off the board; a rider with
    # a real lap behind the bogus one keeps the real one.
    floor = _credible_lap_floor([s for rec in cand.values() for s in rec["laps"]])
    best = {}
    for number, rec in cand.items():
        laps = [s for s in rec["laps"] if floor is None or s >= floor]
        if not laps:
            continue
        entry = {k: v for k, v in rec.items() if k != "laps"}
        entry["secs"] = min(laps)
        best[number] = entry

    if not best:
        return None
    ranked = sorted(best.values(), key=lambda x: x["secs"])
    leader = ranked[0]["secs"]
    return {
        "klass": cls,
        "group_label": race_name,   # e.g. "250 Group A Qualifying 2" (the subline)
        "riders": [
            {"position": i + 1, "number": x["number"], "name": x["name"],
             "best_lap": _secs_to_lap(x["secs"]),
             "gap": (f"+{x['secs'] - leader:.3f}" if i else "Fastest"),
             "manufacturer": x["manufacturer"], "team": x["team"],
             "on_track": x["on_track"]}
            for i, x in enumerate(ranked)
        ],
    }


@app.post("/debug/cache-clear")
def debug_cache_clear(key: str = ""):
    """Drop every cached answer (after a hand-made data fix). Guarded by
    MXT_MOCK_KEY like the mock: a wrong or unset key is a 404."""
    want = os.environ.get("MXT_MOCK_KEY")
    if not want or key != want:
        raise HTTPException(status_code=404, detail="Not Found")
    n = len(_RESP_CACHE)
    _RESP_CACHE.clear()
    return {"cleared": n}


@app.post("/debug/mock-race")
def mock_race(minutes: int = 12, key: str = "", stop: bool = False,
              sessions: int = 1, hold: int = 0, warmup: int = 0):
    """Drive a synthetic race through the real live path. See src/mockrace.py.

    Guarded by MXT_MOCK_KEY: unset, this 404s and the feature does not exist.
    A run is labelled plainly as a system test — it exercises the machinery
    without telling anyone a race is happening.
    """
    want = os.environ.get("MXT_MOCK_KEY")
    if not want or key != want:
        raise HTTPException(status_code=404, detail="not found")
    if stop:
        return mockrace.stop()
    # sessions>1 runs a PROGRAMME: moto, finish, next moto on the gate. The
    # seam between two sessions is the one thing a single-moto run cannot test,
    # and it is where the card has to pick up a new race name from a standing
    # start. See src/mockrace.py.
    # hold=N holds each session's gate for N seconds as "delayed" before the
    # green flag — the shape of a weather hold. Renders the delayed card and
    # app state on a real phone; see the note on MAX_HOLD_S in mockrace.py for
    # why it tests the drawing and not the detection.
    # warmup=N runs N seconds of QUALIFYING first — live, but not a session
    # that earns a lock screen. That is the sequence that broke Columbus and
    # the one no mock could reproduce: cards cleared during the morning, then
    # the motos, and nothing relaunching.
    return mockrace.start(minutes, sessions=sessions, hold_s=hold,
                          warmup_s=warmup)


@app.get("/live")
def live(demo: bool = False):
    """Live-timing snapshot for the event happening now (if any).

    Returns {live: false, next_event} outside the race window; during an event
    (4 hours before the broadcast start — qualifying runs all morning — to
    ~6 hours after) returns the current on-track running order from Live Race
    Media.

    With demo=true and no live event, replays the most recent completed event's
    timing feed so the live screen can be tested/demoed on any day.
    """
    # A mock run owns the live path entirely while it lasts: the app polls
    # this exactly as it polls a real race, so the screen under test cannot
    # tell it is synthetic. See src/mockrace.py.
    _mock_event = {"event_id": mockrace.event_id(), "series": "SMX",
                   "venue": mockrace.VENUE, "city": "Columbus",
                   "state": "OH", "round_label": "System test",
                   "start_time_utc": mockrace.gate_utc(),
                   "event_date": None, "start_time_et": None,
                   "broadcast": None, "track_map": None}
    mock = mockrace.timing()
    if mock:
        out = {"live": True, "mock": True, "timing": mock,
               "event": _mock_event}
        return out
    # Racing is over but the mock is still running: report the day as complete
    # and carry the per-class results out with it. This is the ONLY way to make
    # the loop build its end-of-day card without waiting for a real race day —
    # and that card, six rows with a class label, had shipped without ever
    # being drawn on a screen.
    mock_day = mockrace.day_complete()
    if mock_day is not None:
        return {"live": False, "mock": True, "day_complete": True,
                "day_results": mock_day, "timing": None,
                "event": _mock_event, "next_event": None}

    rows = query(
        """
        SELECT e.id AS event_id, s.abbrev AS series, e.round_number,
               e.round_label, e.venue, e.city, e.state, e.event_date,
               e.start_time_utc, e.status, e.broadcast, e.source_url, e.lrm_id
        FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE e.start_time_utc IS NOT NULL
          AND now() >= e.start_time_utc - make_interval(hours => %s)
          AND now() <= e.start_time_utc + interval '6 hours'
        ORDER BY e.start_time_utc
        LIMIT 1
        """,
        (_MAX_PROGRAM_LEAD_H,),
    )
    # A round can start the day before its gate drop, so the query above casts
    # a wide net and this narrows it: anything earlier than the scheduled start
    # only counts as live once the results site actually shows the round's
    # sessions. Without that check the app would claim LIVE from Friday
    # breakfast onwards and render the previous round's stale feed.
    if rows and not _program_under_way(rows[0]):
        rows = []
    is_demo = False
    if not rows and demo:
        # Replay the latest completed round (its timing JSON stays up on S3).
        rows = query(
            """
            SELECT e.id AS event_id, s.abbrev AS series, e.round_number,
                   e.round_label, e.venue, e.city, e.state, e.event_date,
                   e.start_time_utc, e.status, e.broadcast, e.source_url, e.lrm_id
            FROM events e
            JOIN seasons se ON se.id = e.season_id
            JOIN series  s  ON s.id  = se.series_id
            WHERE e.status = 'final' AND e.source_url LIKE '%%view_event%%'
            ORDER BY e.start_time_utc DESC
            LIMIT 1
            """
        )
        is_demo = bool(rows)
    if not rows:
        nxt = next_events(limit=1)
        return {"live": False, "event": None,
                "next_event": nxt[0] if nxt else None}

    ev = dict(rows[0])
    lrm_id = ev.pop("lrm_id", None) or _derive_lrm_id(ev["event_id"], ev["source_url"])
    if not lrm_id:
        # The event's own results page may not exist yet (common on race
        # morning). The LRM feed is series-wide — event_files/{id}/ carries
        # whatever race is on track NOW — so fall back to the most recently
        # cached id.
        fb = query(
            "SELECT lrm_id FROM events WHERE lrm_id IS NOT NULL "
            "ORDER BY event_date DESC LIMIT 1"
        )
        lrm_id = fb[0]["lrm_id"] if fb else None
    ev.pop("source_url", None)
    ev = _decorate_event(ev)
    if not lrm_id:
        return {"live": True, "demo": is_demo, "event": ev, "timing": None}

    # Fetch the feed files in parallel — keeps the live view snappy.
    with ThreadPoolExecutor(max_workers=4) as ex:
        f_race = ex.submit(_lrm_json, lrm_id, "race")
        f_riders = ex.submit(_lrm_json, lrm_id, "riders")
        f_clock = ex.submit(_lrm_json, lrm_id, "clock")
        f_ann = ex.submit(_lrm_json, lrm_id, "announcements")
        race = f_race.result()
        riders_raw = f_riders.result() or []
        clock = f_clock.result()
        ann_raw = f_ann.result() or []

    riders = [
        {
            "position": r.get("Position"),
            "name": f"{r.get('FirstName', '')} {r.get('LastName', '')}".strip(),
            "number": r.get("BikeNumber"),
            "laps": r.get("CompletedLaps"),
            "last_lap": r.get("LapTime"),
            "best_lap": r.get("FastestLap"),
            "gap": r.get("DifferenceBehindLeaderDisplay") or "",
            "manufacturer": r.get("Manufacturer"),
            "team": r.get("TeamName"),
            "status": _rider_status(r),
            "position_change": r.get("PositionChangeSinceLastLap"),
            "fastest_overall": bool(r.get("IsFastestLapBestOverall")),
            # Latest-lap sector times: pb = personal best, fast = fastest overall.
            "sectors": [
                {"n": sct.get("SectorNumber"), "t": sct.get("SectorTimeSeconds"),
                 "pb": bool(sct.get("IsFastestSectorNumber")),
                 "fast": bool(sct.get("IsFastestSectorNumberOverall"))}
                for sct in (r.get("LatestSectors") or [])
            ],
        }
        for r in sorted(riders_raw, key=lambda x: x.get("Position") or 999)
    ]

    _backfill_manufacturers(riders)

    # Race control feed, newest first ("Green Flag", "#96 ... holeshot", …).
    announcements = [
        {"t": a.get("DateTimeLocalDisplay"),
         "m": (a.get("Message") or "").split(" at: ")[0]}
        for a in ann_raw[-4:][::-1]
    ]

    timing = {
        "race_name": (race or {}).get("RaceNameOverride")
                     or (race or {}).get("ClassName"),
        "event_name": (race or {}).get("EventName"),
        "race_status": (race or {}).get("RaceStatus"),
        "clock": {
            "elapsed": (clock or {}).get("Elapsed"),
            "remaining": (clock or {}).get("Remaining"),
            "flag": (clock or {}).get("FlagType"),
        },
        "riders": riders,
        "announcements": announcements,
    }

    # Where this session actually is: staged on the gate, running, or finished.
    # Without this the app framed a staged grid (everyone on 0 laps, full clock)
    # as a live race with a "leader", and kept saying LIVE after the checkered.
    if _race_finished(timing):
        timing["race_state"] = "finished"
    elif _race_started(timing):
        timing["race_state"] = "racing"
    else:
        timing["race_state"] = "staged"

    # ...and then check whether that state is still TRUE. The feed states what
    # it last published, not what is happening now, so a session it never closed
    # stays "racing" and a grid it published a day early stays "staged". Both
    # are betrayed by an order that has stopped moving against a dead clock.
    idle = _unchanged_for(timing.get("race_name"), _order_signature(timing),
                          time.time())
    if not is_demo and _feed_is_stalled(timing, idle, timing["race_state"]):
        if timing["race_state"] == "racing":
            timing["race_state"] = "finished"   # ran out and everyone went home
        else:
            timing["stale_grid"] = True         # published early; nothing is on

    # A grid nobody has touched in half an hour was published ahead of time, so
    # there is nothing to be live ABOUT. Saying so here is what takes the card
    # off the lock screen: everything downstream gates on `live`, and without
    # this the flag was computed and then ignored — which is how "250 Group B
    # Qualifying 1 - on the gate" sat there at 11:51 PM for an 8 AM session.
    if timing.get("stale_grid") and _racing_is_merely_paused(ev):
        # Racing was due and the track has gone quiet: a hold, not a phantom.
        # Keep the round live and say so, rather than retiring a day that has
        # not finished. The gap column stays blank exactly as it does on the
        # gate — nobody is putting in a lap either way.
        timing.pop("stale_grid", None)
        timing["race_state"] = "delayed"

    if timing.get("stale_grid"):
        # WHICH side of the racing the dead grid is on decides what it means.
        # Before the gate it was published early and there is nothing on yet.
        # After it, the feed has simply gone back to sitting on a grid once
        # everyone packed up — the racing is OVER, and saying "next race" then
        # put the round that had just finished back on the Race Day tab at
        # 6:07pm, counting down to a gate that dropped five hours earlier.
        started = ev.get("start_time_utc")
        if started and datetime.datetime.now(datetime.timezone.utc) >= started:
            _retire_round(ev["event_id"])
            nxt = next_events(limit=1)
            return {"live": False, "day_complete": True, "event": ev,
                    "timing": timing,
                    "next_event": nxt[0] if nxt else None}
        nxt = next_events(limit=1)
        return {"live": False, "event": None,
                "next_event": nxt[0] if nxt else None}

    # Qualifying: also expose the class-wide combined board (both groups by best
    # lap), which is what the broadcast shows and what fans actually want.
    race_name = timing["race_name"]
    if race_name and "qualif" in race_name.lower():
        combined = _combined_qualifying(race_name, riders)
        if combined:
            timing["combined_qualifying"] = combined

    # Retire the day once the program's FINAL race is done (plus a short grace
    # so the finish stays visible). This is what drops Race Day out of red LIVE
    # instead of it lingering for hours on the time window alone. Demo replays are exempt.
    if not is_demo and _race_finished(timing) and _is_final_race_of_day(
            timing.get("race_name"), ev.get("series")):
        first = _DAY_DONE_AT.setdefault(ev["event_id"], time.monotonic())
        if time.monotonic() - first >= _DAY_DONE_GRACE_S:
            # Make it durable. day_complete lives in a per-process dict, so a
            # restart forgets it — and everything downstream (the Next Race
            # widget, /schedule/next) keys off status, not this in-memory flag.
            # Writing 'final' here retires the round the moment racing ends
            # rather than hours later when the clock window happens to close.
            _retire_round(ev["event_id"])
            nxt = next_events(limit=1)
            # Carry the final race's running order out with the day-complete
            # flag. The lock screen's last frame should be the RESULT, not a
            # blank card or whatever it happened to be showing when we stopped
            # pushing. Consumers gate on `live`, so this can't read as running.
            return {"live": False, "day_complete": True, "event": ev,
                    "timing": timing,
                    "next_event": nxt[0] if nxt else None}
    else:
        _DAY_DONE_AT.pop(ev.get("event_id"), None)

    out = {"live": True, "demo": is_demo, "event": ev, "timing": timing}
    return out


# --- session results (race-day program browser) -------------------------------
# The results site publishes every session's finishing order as it completes;
# its /results/ homepage always shows the current/most recent event.
_RESULTS_HOME = "https://results.supermotocross.com/results/"
_RESULT_HEADER = ["POS", "#", "BIKE", "RIDER"]
_POS_RE = re.compile(r"^(\d+|DNF|DNS|DSQ|DNQ)$", re.I)
_SCORED_RE = re.compile(r"\d")        # a moto cell that holds a real finish
_MOTO_COL_RE = re.compile(r"^MOTO \d+$")
_RACE_LINK_RE = re.compile(r"view_race_result&(?:amp;)?id=(\d+)")
_OVERALL_LINK_RE = re.compile(r"view_multi_main_result&(?:amp;)?id=(\d+)")
_COMBQUAL_LINK_RE = re.compile(
    r"view_combined_round_ranking&(?:amp;)?id=(\d+)&(?:amp;)?rt=(\d+)"
    r"&(?:amp;)?class_id=(\d+)")
_ENTRY_LINK_RE = re.compile(
    r"view_entry_list&(?:amp;)?id=(\d+)&(?:amp;)?class_id=(\d+)")
_TRACK_MAP_RE = re.compile(
    r"https://assets\.liveracemedia\.com/event_files/[^\"']*Map[^\"']*\.(?:jpg|jpeg|png)")
# Results views the session browser may request (guards the upstream URL).
_SESSION_VIEWS = {"view_race_result", "view_multi_main_result",
                  "view_combined_round_ranking"}


# How long a half-finished Overall may be reused. Short: it is the one board
# that changes underneath us, and it changes into the answer people want.
_OVERALL_PROVISIONAL_TTL = 120
# How many rows must show both motos before we treat an Overall as the round's
# settled result. Ten is enough to be sure and small enough to survive the odd
# scratched entry: a rider who sits out a moto cannot finish the round top ten.
_OVERALL_SETTLED_ROWS = 10


def _overall_is_settled(both_motos) -> bool:
    """Is this Overall the round's result, or a snapshot taken between motos?

    The results site publishes the Overall as soon as moto 1 is scored and
    fills the moto-2 column with dashes, so a table pulled at 1pm has the same
    riders, the same shape and the same air of authority as the final one with
    half the race missing. Nothing in the markup says which you are holding —
    only whether the second moto has numbers in it.
    """
    if not both_motos:
        return False        # no scoring rows at all: not a result either
    return all(both_motos[:_OVERALL_SETTLED_ROWS])


_FINISHES_RE = re.compile(r"^\d+(?:-\d+)*$")              # "1-2", "4-2-3", "1"
_OVERALL_TOTAL_RE = re.compile(r"^(-?\d+)(?:\s*(?:pts|total))?$")


def _label_overall_totals(rows) -> str:
    """'points' or 'finishes': what an Overall's TOTAL column is a total OF.

    The column is headed "TOTAL POINTS" everywhere, but only motocross adds up
    championship points (25 + 22 = 47, highest wins). SMX rounds and SX Triple
    Crowns add up FINISHING POSITIONS — Deegan's 1-2 is 3 and the lowest total
    wins — so "3 pts" told readers the round winner scored three points. The
    page says nothing about which it is; the numbers do. If every scored row's
    total is the sum of its finishes, they are finishes.

    Relabels each row's `secondary` to match, in place. Idempotent, so it also
    heals copies stored before it existed.
    """
    checked, sums = 0, True
    for r in rows:
        m = _OVERALL_TOTAL_RE.match((r.get("secondary") or "").strip())
        fin = (r.get("primary") or "").strip()
        if not m or not _FINISHES_RE.match(fin):
            continue
        checked += 1
        if sum(int(x) for x in fin.split("-")) != int(m.group(1)):
            sums = False
            break
    scoring = "finishes" if checked and sums else "points"
    unit = "total" if scoring == "finishes" else "pts"
    for r in rows:
        m = _OVERALL_TOTAL_RE.match((r.get("secondary") or "").strip())
        if m:
            r["secondary"] = f"{m.group(1)} {unit}"
    return scoring


# Bike makes recognized inside team names (kept in sync with results_html.py).
_MAKES = ["KTM", "Honda", "Yamaha", "Kawasaki", "Suzuki", "GasGas", "GASGAS", "GAS GAS",
          "Husqvarna", "Ducati", "Triumph", "Beta", "Stark"]
# The results site misspells some team names — "Rockstar Energy Husqvarana" left
# a factory rider (DiFrancesco) with no bike at all. Match the variants we've
# actually seen. Keep in sync with MANUFACTURER_ALIASES in adapters/results_html.
_MAKE_ALIASES = {
    "HUSQVARANA": "Husqvarna", "HUSQVARNA": "Husqvarna", "HUSKY": "Husqvarna",
    "KAWASKI": "Kawasaki", "YAHAMA": "Yamaha",
}

# Both session endpoints scrape the results site on demand; short TTL caches
# make chip-taps in the app instant and shield the site from per-user polling.
_SESSIONS_CACHE: dict = {}   # key -> (expires_at, payload)
_SESSIONS_LIST_TTL = 30      # the day's session list (new ones post ~each half hour)
_SESSION_RESULT_TTL = 21600  # a FINAL session result: settled, keep it warm
_LIVE_RESULT_TTL = 60        # a result from inside a race weekend: ask again soon

# Results pages are NOT final when they first appear, and for a whole season
# everything here assumed they were: the first copy fetched was kept for good,
# here and on every phone. During a race weekend a session's link is posted
# before its times (the final's 450 Unseeded Qualifying 1 was saved EMPTY and
# stayed empty), and Combined Qualifying is a running total that moves after
# every session: the final's was frozen after Qualifying 1, Prado P1 on
# 1:14.198, while the official board ended Deegan 1:13.296. That is the wrong
# "final qualifying" a team rep saw and reported (09-26).
#
# So inside a race weekend nothing is kept for good: results are re-read after
# _LIVE_RESULT_TTL. Outside one, the first complete copy is final, and every
# payload says which it is (`final`) so the phone can follow the same rule.
_RESULTS_SETTLE_PRE_H = 36   # SMX and MX run Friday programmes
_RESULTS_SETTLE_POST_H = 12  # Overalls and corrections post hours after the gate


def _results_can_still_change() -> bool:
    """Is a race weekend on, or just over, so posted results may still move?"""
    hit = _SESSIONS_CACHE.get("results-unsettled")
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        val = bool(query(
            """
            SELECT 1 FROM events
            WHERE start_time_utc BETWEEN now() - make_interval(hours => %s)
                                     AND now() + make_interval(hours => %s)
            LIMIT 1
            """,
            (_RESULTS_SETTLE_POST_H, _RESULTS_SETTLE_PRE_H)))
    except Exception:
        val = True   # cannot tell: pin nothing rather than pin something wrong
    _SESSIONS_CACHE["results-unsettled"] = (time.time() + 300, val)
    return val


def _sessions_cache_get(key):
    hit = _SESSIONS_CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    return None


def _db_cache_get(key: str):
    """Read a pre-stored session payload from the DB (None if absent/unavailable).

    Completed session results are immutable, so the DB copy is authoritative and
    serving it skips the slow results-site scrape entirely.
    """
    try:
        rows = query(
            "SELECT payload FROM scraped_session_cache WHERE cache_key = %s", (key,)
        )
        return rows[0]["payload"] if rows else None
    except Exception:
        return None   # table not migrated yet / DB hiccup — fall back to scraping


def _db_cache_put(key: str, payload) -> None:
    """Persist a scraped session payload so future reads (even after a restart,
    or from a cold new process) skip the scrape. Best-effort."""
    try:
        with _pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO scraped_session_cache (cache_key, payload, updated_at)
                    VALUES (%s, %s, now())
                    ON CONFLICT (cache_key)
                    DO UPDATE SET payload = EXCLUDED.payload, updated_at = now()
                    """,
                    (key, Json(payload)),
                )
    except Exception:
        pass   # in-memory cache still serves this process


def _session_kind(label: str) -> str:
    """Classify a session by its label so the app can group and explain it."""
    low = (label or "").lower()
    if "overall" in low:
        return "overall"        # motos combined — the result that sets the podium
    if "combined" in low and ("qual" in low or "practice" in low):
        return "combined"       # merged A+B group qualifying times
    if "lcq" in low or "last chance" in low:
        return "lcq"
    if "qual" in low or "practice" in low:
        return "qualifying"
    if "heat" in low:
        return "heat"
    return "race"   # motos, main events, Triple Crown races


def _make_from_team(team):
    if not team:
        return None
    up = team.upper()
    best, best_pos = None, -1
    for make in _MAKES:
        pos = up.rfind(make.upper())
        if pos > best_pos:
            best, best_pos = make, pos
    for typo, real in _MAKE_ALIASES.items():   # tolerate the site's misspellings
        pos = up.rfind(typo)
        if pos > best_pos:
            best, best_pos = real, pos
    return "GasGas" if best in ("GASGAS", "GAS GAS") else best


@app.get("/live/sessions")
def live_sessions():
    """All sessions of the current (or most recent) event, in program order.

    The results site only lists a session once its results are posted, so every
    entry here is a completed session — the app marks these done and infers
    what's still to come from the day's program.
    """
    cached = _sessions_cache_get("list")
    if cached is not None:
        return cached
    try:
        resp = requests.get(_RESULTS_HOME, headers=_LRM_HEADERS, timeout=15)
        resp.raise_for_status()
    except requests.RequestException:
        stored = _db_cache_get("list")   # serve the last-known list if the site is down
        if stored is not None:
            return stored
        raise HTTPException(status_code=502, detail="results site unavailable")
    soup = BeautifulSoup(resp.text, "html.parser")
    title = soup.title.string if soup.title and soup.title.string else ""
    event_name = title.split("::")[-1].strip() if "::" in title else title.strip()

    seen, sessions = set(), []
    for a in soup.find_all("a", href=True):
        href = a.get("href", "")
        if "export=pdf" in href:
            continue
        # Each session links to one of three results views. Overall (motos
        # combined) and Combined Qualifying carry extra params we preserve.
        m = _RACE_LINK_RE.search(href)
        if m:
            sess = {"id": m.group(1), "p": "view_race_result"}
        elif (g := _OVERALL_LINK_RE.search(href)):
            sess = {"id": g.group(1), "p": "view_multi_main_result"}
        elif (g := _COMBQUAL_LINK_RE.search(href)):
            # The URL's id is the event; class_id identifies the class.
            sess = {"id": g.group(3), "p": "view_combined_round_ranking",
                    "event_id": g.group(1), "rt": g.group(2)}
        else:
            continue
        key = (sess["p"], sess["id"])
        if key in seen:
            continue
        seen.add(key)
        label = a.get_text(" ", strip=True)
        sess.update(label=label, kind=_session_kind(label), status="complete")
        sessions.append(sess)

    # Track maps (LRM-hosted per-round images) + per-class entry lists.
    maps = _TRACK_MAP_RE.findall(resp.text)
    track_map = {
        "2d": next((m for m in maps if "2D" in m), None),
        "3d": next((m for m in maps if "3D" in m), None),
    }
    entry_seen, entry_lists = set(), []
    for a in soup.find_all("a", href=_ENTRY_LINK_RE):
        href = a.get("href", "")
        if "export=pdf" in href:
            continue
        g = _ENTRY_LINK_RE.search(href)
        if g.group(2) in entry_seen:
            continue
        entry_seen.add(g.group(2))
        entry_lists.append({"event_id": g.group(1), "class_id": g.group(2),
                            "label": a.get_text(" ", strip=True)})

    # Track maps only exist on this page while the round is on track, so keep a
    # copy against the event. Otherwise the map vanishes the moment the race
    # ends and there's no way to look at the layout afterwards.
    if (track_map.get("2d") or track_map.get("3d")) and entry_lists:
        _db_cache_put(f"trackmap:{entry_lists[0]['event_id']}", track_map)

    payload = {"event_name": event_name, "sessions": sessions,
               "track_map": track_map, "entry_lists": entry_lists}
    _SESSIONS_CACHE["list"] = (time.time() + _SESSIONS_LIST_TTL, payload)
    _db_cache_put("list", payload)
    return payload


def _event_track_map(source_url):
    """The stored track map for an event, keyed by its results-site event id."""
    m = re.search(r"view_event&id=(\d+)", source_url or "")
    if not m:
        return None
    stored = _db_cache_get(f"trackmap:{m.group(1)}")
    if stored and (stored.get("2d") or stored.get("3d")):
        return stored
    return None


@app.get("/live/sessions/{race_id}")
def live_session_results(race_id: int, p: str = "view_race_result",
                         event_id: int | None = None, rt: int | None = None):
    """Finishing order for one session, parsed from its results page.

    ``p`` selects the view: ``view_race_result`` (a single moto/qualifying
    session), ``view_multi_main_result`` (the round Overall — motos combined),
    or ``view_combined_round_ranking`` (Combined Qualifying, which also needs
    ``event_id`` + ``rt``, with ``race_id`` carrying the class_id).
    """
    if p not in _SESSION_VIEWS:
        raise HTTPException(status_code=400, detail="unknown results view")
    # Combined Qualifying is addressed by CLASS id, not by session id — 55908
    # is "the 250 class" and is the same number at every round of the season.
    # Keyed on it alone, July's Southwick board was served as the combined
    # qualifying for every round after it, for two months. The event and its
    # round-type are what make it one session.
    if p == "view_combined_round_ranking":
        cache_key = (p, event_id, rt, race_id)
        db_key = f"{p}:{event_id}:{rt}:{race_id}"
    else:
        cache_key = (p, race_id)
        db_key = f"{p}:{race_id}"
    cached = _sessions_cache_get(cache_key)
    if cached is not None:
        return cached
    # A FINAL copy in the DB is the answer: a ~50ms read instead of a 5-15s
    # scrape, and it survives restarts and the site going down. Any other copy
    # (from inside a race weekend, or saved before `final` existed) is only a
    # fallback for when the site cannot be reached.
    stored = _db_cache_get(db_key)
    if stored is not None and p == "view_multi_main_result":
        stored["scoring"] = _label_overall_totals(stored.get("results") or [])
    if stored is not None and stored.get("final"):
        _SESSIONS_CACHE[cache_key] = (time.time() + _SESSION_RESULT_TTL, stored)
        return stored
    if p == "view_combined_round_ranking":
        if event_id is None or rt is None:
            raise HTTPException(status_code=400,
                                detail="combined ranking needs event_id and rt")
        url = f"{_RESULTS_HOME}?p={p}&id={event_id}&rt={rt}&class_id={race_id}"
    else:
        url = f"{_RESULTS_HOME}?p={p}&id={race_id}"
    try:
        resp = requests.get(url, headers=_LRM_HEADERS, timeout=20)
        resp.raise_for_status()
    except requests.RequestException:
        if stored is not None:
            return stored      # possibly stale beats nothing while the site is down
        raise HTTPException(status_code=502, detail="results site unavailable")
    soup = BeautifulSoup(resp.text, "html.parser")

    table = header = None
    for tb in soup.find_all("table"):
        first = tb.find("tr")
        if not first:
            continue
        cells = [c.get_text(" ", strip=True).upper() for c in first.find_all(["th", "td"])]
        if cells[:4] == _RESULT_HEADER:
            table, header = tb, cells
            break
    if table is None:
        if stored is not None:
            return stored
        raise HTTPException(status_code=404, detail="results not posted yet")

    # Column layout varies by view: after POS/#/BIKE/RIDER come 1-3 stat columns
    # (best lap, gap; or moto1/moto2/total), optionally trailed by HOMETOWN/TEAM.
    up = [h.upper() for h in header]
    team_idx = up.index("TEAM") if "TEAM" in up else None
    home_idx = up.index("HOMETOWN") if "HOMETOWN" in up else None
    stat_end = min(i for i in (team_idx, home_idx, len(header)) if i is not None)
    is_overall = "MOTO 1" in up and "MOTO 2" in up
    # An Overall has one column per race and a total. SX Triple Crown rounds
    # score THREE, so read the columns off the header rather than assuming a
    # moto's worth of them sat at 4, 5 and 6.
    moto_cols = [i for i, h in enumerate(up) if _MOTO_COL_RE.match(h)]
    total_col = next((i for i, h in enumerate(up) if h.startswith("TOTAL")),
                     None)

    rows = []
    both_motos = []   # per row: did BOTH motos actually score? (overall views)
    for tr in table.find_all("tr"):
        cells = [c.get_text(" ", strip=True)
                 for c in tr.find_all(["th", "td"], recursive=False)]
        if len(cells) < 5 or not _POS_RE.match(cells[0] or ""):
            continue
        team = ((cells[team_idx].strip() or None)
                if team_idx is not None and team_idx < len(cells) else None)
        name = re.sub(r"\s+HOLESHOT$", "", cells[3] or "", flags=re.I).strip()
        if is_overall:
            # Show the moto scores (e.g. "1-1") plus the round point total.
            # A moto that has not run yet is a row of dashes, not a blank, so
            # "1" + "---" used to print as "1----". Only call a moto scored if
            # there is a digit in it, and name the motos we actually have.
            scores = [cells[i] if i < len(cells) else "" for i in moto_cols]
            scored = [bool(_SCORED_RE.search(s)) for s in scores]
            both_motos.append(bool(scored) and all(scored))
            got = [s.strip() for s, ok in zip(scores, scored) if ok]
            if not got:
                primary_label, primary = "MOTOS", None
            elif len(got) == len(scores):
                primary_label, primary = "MOTOS", "-".join(got)
            else:
                primary_label = " + ".join(f"MOTO {i + 1}"
                                           for i, ok in enumerate(scored) if ok)
                primary = "-".join(got)
            total = (cells[total_col] if total_col is not None
                     and total_col < len(cells) else "")
            secondary_label, secondary = "", (f"{total} pts" if total else None)
        else:
            # Pass the site's own column labels through with the values.
            primary_label = header[4] if len(header) > 4 else ""
            primary = (cells[4].strip() or None) if len(cells) > 4 else None
            has_sec = 5 < stat_end   # col 5 is a stat, not hometown/team
            secondary_label = header[5] if (has_sec and len(header) > 5) else ""
            secondary = ((cells[5].strip() or None)
                         if has_sec and len(cells) > 5 else None)
        rows.append({
            "position": int(cells[0]) if cells[0].isdigit() else None,
            "status": "finished" if cells[0].isdigit() else cells[0].lower(),
            "number": (cells[1] or "").strip() or None,
            "name": titlecase_name(name),
            "primary_label": primary_label,
            "primary": primary,
            "secondary_label": secondary_label,
            "secondary": secondary,
            "team": team,
            "manufacturer": _make_from_team(team),
        })
    payload = {"race_id": race_id, "p": p, "results": rows}
    if is_overall:
        # The parser is the only place that can tell a finished two-moto round
        # from a Triple Crown with a race still to run — both read "4-2" once
        # the columns are gone. Say so here rather than guessing later.
        payload["settled"] = _overall_is_settled(both_motos)
        payload["scoring"] = _label_overall_totals(rows)
    # Final only with times on the board, outside a race weekend, and, for an
    # Overall, with every race scored: one fetched between the motos is half a
    # result wearing the shape of one ("1---- 25 pts").
    final = bool(rows) and not _results_can_still_change()
    if is_overall and not payload["settled"]:
        final = False
    payload["final"] = final
    if not final:
        # Serve it (what is posted so far is real) but ask again soon. Saved
        # only as a fallback for a site outage, and never if it is empty.
        ttl = _OVERALL_PROVISIONAL_TTL if is_overall else _LIVE_RESULT_TTL
        _SESSIONS_CACHE[cache_key] = (time.time() + ttl, payload)
        if rows and not is_overall:
            _db_cache_put(db_key, payload)
        return payload
    _SESSIONS_CACHE[cache_key] = (time.time() + _SESSION_RESULT_TTL, payload)
    _db_cache_put(db_key, payload)
    return payload


# --- WMX (Women's Motocross) standings ----------------------------------------
# WMX riders never pass through our results pipeline, and the official points
# table includes adjustments (penalties) that recomputing from raw results
# would miss — so WMX standings come straight from the series-points page,
# cached in memory + DB like session results. rider_id is null (no rider pages).
# The table is a new id every season (src/series_tables.py).
_WMX_TTL = 600


def _wmx_year():
    """The newest season, up to this one, with a WMX table: 2026's stays the
    answer through 2027's winter and spring, until 2027's WMX table exists."""
    now = _current_year()
    ys = [y for y in series_tables.years(_found_tables())
          if y <= now and _table_id(y, "MX WMX")]
    return max(ys) if ys else None
_ROUND_COL_RE = re.compile(r"^\d+:")
_FINISH_RE = re.compile(r"^\d+(st|nd|rd|th)$", re.I)


def _parse_series_points(html: str, klass: str):
    """(title, rows) off one of the provider's series-points pages.

    WMX and the SMX playoffs publish the same layout: '# | BIKE | RIDER |
    POINTS', sometimes POINT ADJUSTMENTS, then one cell per round. `rows` is
    None when the page has no points table at all; `title` is the page's own
    heading ("2026 SMX Playoffs 450 Championship"), so a caller can check it
    was handed the table it asked for.
    """
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.find(["h1", "h2", "h3"])
    title = heading.get_text(" ", strip=True) if heading else ""

    table = header = None
    for tb in soup.find_all("table"):
        first = tb.find("tr")
        if not first:
            continue
        cells = [c.get_text(" ", strip=True).upper()
                 for c in first.find_all(["th", "td"])]
        if "RIDER" in cells and "POINTS" in cells:
            table, header = tb, cells
            break
    if table is None:
        return title, None

    pts_i = header.index("POINTS")
    bike_i = header.index("BIKE") if "BIKE" in header else None
    round_idx = [i for i, h in enumerate(header) if _ROUND_COL_RE.match(h)]
    rows = []
    for tr in table.find_all("tr"):
        tds = tr.find_all(["th", "td"], recursive=False)
        cells = [c.get_text(" ", strip=True) for c in tds]
        if len(cells) <= pts_i or not (cells[0] or "").isdigit():
            continue
        # Each round cell reads "<round pts> <overall finish> <moto lines…>";
        # the second token is the round-overall finish ("1st", "2nd", …).
        finishes = []
        for i in round_idx:
            toks = (cells[i] or "").split() if i < len(cells) else []
            if len(toks) >= 2 and _FINISH_RE.match(toks[1]):
                finishes.append(toks[1].lower())
        rows.append({
            "class": klass,
            "position": int(cells[0]),
            "rider_id": None,
            "full_name": (cells[3] or "").strip(),
            "number": (cells[1] or "").strip() or None,
            "team": None,
            # The bike the championship lists them on (see src/makes.py).
            "manufacturer": (bike_in_cell(tds[bike_i])
                             if bike_i is not None and bike_i < len(tds) else None),
            "headshot_url": None,
            "points": int(cells[pts_i]) if cells[pts_i].lstrip("-").isdigit() else 0,
            "wins": sum(1 for f in finishes if f == "1st"),
            "podiums": sum(1 for f in finishes if f in ("1st", "2nd", "3rd")),
            "finishes": [int(f[:-2]) for f in finishes],
        })
    leader = rows[0]["points"] if rows else 0
    for r in rows:
        r["gap"] = leader - r["points"]
    return title, rows


def _wmx_standings(year=None):
    year = year or _wmx_year()
    sid = _table_id(year, "MX WMX")
    if not sid:
        raise HTTPException(status_code=404, detail="WMX standings not posted yet")
    mem_key, db_key = f"wmx:{year}", f"wmx:standings:{year}"
    cached = _sessions_cache_get(mem_key)
    if cached is not None:
        return cached

    def stored():
        # 2026's copy was saved before seasons were in the key.
        return _db_cache_get(db_key) or (_db_cache_get("wmx:standings")
                                         if year == 2026 else None)

    try:
        resp = requests.get(f"{_RESULTS_HOME}?p=view_series_points&id={sid}",
                            headers=_LRM_HEADERS, timeout=20)
        resp.raise_for_status()
    except requests.RequestException:
        old = stored()
        if old is not None:
            return old
        raise HTTPException(status_code=502, detail="results site unavailable")
    title, rows = _parse_series_points(resp.text, "WMX")
    # Refuse a page that is not this season's WMX table, as SMX does.
    if str(year) not in title or "WMX" not in title.upper():
        log.warning("WMX table %s is %r, not %s WMX", sid, title, year)
        rows = None
    elif rows is None:
        return []      # this season's table, posted before its first points
    if rows is None:
        old = stored()
        if old is not None:
            return old
        raise HTTPException(status_code=404, detail="WMX standings not posted yet")

    # Enrich with rider identities from our pipeline (WMX motos are ingested),
    # so matched rows get tap-through rider pages, team/manufacturer, and
    # headshots if Feld ever publishes WMX media. Unmatched rows stay display-only.
    names = [r["full_name"].lower() for r in rows if r["full_name"]]
    if names:
        try:
            matches = query(
                """
                SELECT r.id, r.full_name,
                       COALESCE(rs.team, r.team) AS team,
                       COALESCE(rs.manufacturer, r.manufacturer) AS manufacturer,
                       COALESCE(r.headshot_override, r.headshot_racerx, r.headshot_url) AS headshot_url
                FROM riders r
                LEFT JOIN rider_seasons rs ON rs.rider_id = r.id AND rs.year = %s
                WHERE lower(r.full_name) = ANY(%s)
                """,
                (year, names),
            )
            by_name = {m["full_name"].lower(): m for m in matches}
            for r in rows:
                m = by_name.get((r["full_name"] or "").lower())
                if m:
                    r["rider_id"] = m["id"]
                    r["team"] = m["team"]
                    r["manufacturer"] = r["manufacturer"] or m["manufacturer"]
                    r["headshot_url"] = m["headshot_url"]
        except Exception:
            pass   # enrichment is best-effort; official points still serve

    _SESSIONS_CACHE[mem_key] = (time.time() + _WMX_TTL, rows)
    _db_cache_put(db_key, rows)
    return rows


def _wmx_row_for(rider_id: int, year: int | None = None):
    """This rider's row in the scraped WMX standings, or None.

    Best-effort on purpose: WMX points come off an external page, so a scrape
    failure must degrade to "no WMX championship" rather than break a rider
    page or a head-to-head.
    """
    if not rider_id or (year and not _table_id(year, "MX WMX")):
        return None
    try:
        for row in _wmx_standings(year):
            if row.get("rider_id") == rider_id:
                return row
    except Exception:
        pass
    return None


def _wmx_standing_lines(rider_id: int) -> list[dict]:
    """WMX shaped like a /riders/{id} standings entry (so the app needs no
    special case: class chips, the compare button and the opponent picker all
    read this same shape)."""
    row = _wmx_row_for(rider_id)
    if not row:
        return []
    return [{
        "series": "MX", "class": "WMX", "position": row.get("position"),
        "points": row.get("points"), "wins": row.get("wins"),
        "podiums": row.get("podiums"), "gap": row.get("gap"),
        "year": _wmx_year(), "round_finishes": row.get("finishes"),
    }]


# --- SMX playoff standings ---------------------------------------------------
# The SMX title is decided in the playoff rounds, on the provider's "SMX
# Playoffs 450/250 Championship" tables. Its "SMX Combined Championship" tables
# (ids 19/18) are something else: season-long SX + MX points that only SEED the
# playoffs. apply_official_standings writes those into `standings`, so reading
# SMX from there showed Hunter Lawrence leading on 820 while Jorge Prado led the
# real championship on 92. So SMX, like WMX, is read off the published table
# and never out of `standings` — and never recomputed: the playoff table carries
# each rider's seeding bonus as a POINT ADJUSTMENT and scores its rounds on its
# own scale (Los Angeles paid 50 for a win), none of which our results know.
# Checked rider by rider against supermotocross.com/results/standings/smx/450/
# and /250/ — identical, and scripts/audit.py keeps checking. Racer X is NOT a
# usable cross-check: it disagrees on a handful of riders past 17th.
# The ids are per season, found by their headings (src/series_tables.py). Until
# a season's playoff tables appear, SMX falls back to the `standings` table,
# i.e. the seeding.
_SMX_TTL = 300
_SMX_REFRESHING: set = set()
_SMX_REFRESH_LOCK = threading.Lock()


def _name_key(name) -> str:
    """A name reduced to what two sources agree on: "R.J. Hampshire" and
    "R J Hampshire" both become "rjhampshire", "Tøndel" becomes "tondel".
    The same rule as adapters/official_standings.match_key, which the API may
    not import."""
    return re.sub(r"[^a-z0-9]", "", fold(name or ""))


def _attach_riders(rows, year):
    """Give each official row our rider's id, team, bike and headshot, so it
    taps through to a rider page like any other standings row.

    Names match the way apply_official_standings matches them. A key two
    riders share is settled by race number or left unmatched, and one rider
    never claims two rows: no rider page beats the wrong rider's page.
    Best-effort — the official points serve regardless.
    """
    for r in rows:
        r["hometown"] = None     # /rundown reads it off every leader
    try:
        riders = query(
            """
            SELECT r.id, r.full_name, r.hometown,
                   COALESCE(rs.number, r.number) AS number,
                   COALESCE(rs.team, r.team) AS team,
                   COALESCE(rs.manufacturer, r.manufacturer) AS manufacturer,
                   COALESCE(r.headshot_override, r.headshot_racerx, r.headshot_url) AS headshot_url
            FROM riders r
            LEFT JOIN rider_seasons rs ON rs.rider_id = r.id AND rs.year = %s
            """,
            (year,),
        )
        aliases = query("SELECT rider_id, alias FROM rider_aliases")
    except Exception as e:
        log.warning("SMX standings served without rider links: %s", e)
        return rows
    by_key: dict[str, list] = {}
    for m in riders:
        by_key.setdefault(_name_key(m["full_name"]), []).append(m)
    by_id = {m["id"]: m for m in riders}
    for a in aliases:
        k = _name_key(a["alias"])
        if k and k not in by_key and a["rider_id"] in by_id:
            by_key[k] = [by_id[a["rider_id"]]]
    taken = set()
    for r in rows:
        k = _name_key(r["full_name"])
        cands = (by_key.get(k) or []) if k else []
        if len(cands) > 1:
            cands = [m for m in cands
                     if str(m["number"] or "") == str(r["number"] or "")]
        m = cands[0] if len(cands) == 1 else None
        if m is None or m["id"] in taken:
            continue
        taken.add(m["id"])
        r.update(rider_id=m["id"], team=m["team"],
                 manufacturer=r.get("manufacturer") or m["manufacturer"],
                 headshot_url=m["headshot_url"], hometown=m["hometown"])
    return rows


def _smx_fetch(year: int, cls: str):
    """Scrape one class's playoff table and cache it. Raises on any failure."""
    sid = _smx_playoff_ids(year)[cls]
    resp = requests.get(f"{_RESULTS_HOME}?p=view_series_points&id={sid}",
                        headers=_LRM_HEADERS, timeout=20)
    resp.raise_for_status()
    title, rows = _parse_series_points(resp.text, cls)
    # Refuse anything that does not call itself this season's playoff table
    # for this class. The ids are the provider's to reuse, and the wrong table
    # served under the right heading is exactly the bug this replaced.
    t = title.upper()
    if (not rows or str(year) not in t or "PLAYOFF" not in t
            or re.search(r"\b(COMBINED|SEED|SEEDING)\b", t)
            or not re.search(rf"\b{cls}\b", t)):
        raise ValueError(f"not the {year} SMX {cls} playoff table: {title!r}")
    rows = _attach_riders(rows, year)
    _SESSIONS_CACHE[f"smx:{year}:{cls}"] = (time.time() + _SMX_TTL, rows)
    _db_cache_put(f"smx:standings:{year}:{cls}", rows)
    return rows


def _smx_refresh_behind(year: int, cls: str) -> None:
    """Re-scrape one class on a background thread, one at a time per class."""
    job = (year, cls)
    with _SMX_REFRESH_LOCK:
        if job in _SMX_REFRESHING:
            return
        _SMX_REFRESHING.add(job)

    def run():
        try:
            _smx_fetch(year, cls)
        except Exception as e:
            log.warning("SMX %s standings refresh failed: %s", cls, e)
        finally:
            with _SMX_REFRESH_LOCK:
                _SMX_REFRESHING.discard(job)

    threading.Thread(target=run, name=f"smx-standings-{cls}",
                     daemon=True).start()


def _smx_class_rows(year: int, cls: str):
    hit = _SESSIONS_CACHE.get(f"smx:{year}:{cls}")
    if hit and hit[0] > time.time():
        return hit[1]
    # Past its TTL: serve what we have and refresh behind it. The home-screen
    # widget reads this through /rundown and gets seconds to answer, and the
    # results site is slowest on race night — exactly when these numbers move.
    stale = hit[1] if hit else _db_cache_get(f"smx:standings:{year}:{cls}")
    if stale is not None:
        _smx_refresh_behind(year, cls)
        return stale
    return _smx_fetch(year, cls)   # nothing stored anywhere yet: scrape now


def _smx_standings(klass: str | None = None, year: int | None = None):
    """The SMX championship for one class, or both in the order /standings
    has always returned them. [] for a class the playoffs don't run. Raises
    only when there is nothing to serve at all."""
    year = year or _current_year()
    ids = _smx_playoff_ids(year)
    out = []
    for cls in ([klass] if klass else sorted(ids)):
        if cls in ids:
            out.extend(_smx_class_rows(year, cls))
    return out


def _smx_standing_lines(rider_id: int, year: int | None = None) -> list[dict]:
    """This rider's SMX championship for one season, shaped like a
    /riders/{id} standings entry. A failed scrape means no SMX line — never
    the seeding standing in for one."""
    year = year or _current_year()
    if not rider_id or not _smx_playoff_ids(year):
        return []
    try:
        rows = _smx_standings(None, year)
    except Exception:
        return []
    return [{"series": "SMX", "class": r["class"], "position": r["position"],
             "points": r["points"], "wins": r["wins"],
             "podiums": r["podiums"], "gap": r["gap"],
             "year": year, "round_finishes": r.get("finishes")}
            for r in rows if r.get("rider_id") == rider_id]


@app.get("/live/entries/{event_id}/{class_id}")
def live_entries(event_id: int, class_id: int):
    """Entry list for one class of the current event — who's racing today."""
    db_key = f"entries:{event_id}:{class_id}"
    cached = _sessions_cache_get(db_key)
    if cached is not None:
        return cached
    url = f"{_RESULTS_HOME}?p=view_entry_list&id={event_id}&class_id={class_id}"
    try:
        resp = requests.get(url, headers=_LRM_HEADERS, timeout=20)
        resp.raise_for_status()
    except requests.RequestException:
        stored = _db_cache_get(db_key)
        if stored is not None:
            return stored
        raise HTTPException(status_code=502, detail="results site unavailable")
    soup = BeautifulSoup(resp.text, "html.parser")

    # Layout: a title row, then '# | BRAND | RIDER | HOMETOWN | TEAM' rows.
    rows = []
    for tb in soup.find_all("table"):
        for tr in tb.find_all("tr"):
            cells = [c.get_text(" ", strip=True)
                     for c in tr.find_all(["th", "td"], recursive=False)]
            if len(cells) < 5 or not (cells[0] or "").isdigit():
                continue
            team = (cells[4] or "").strip() or None
            rows.append({
                "number": cells[0],
                "name": titlecase_name(cells[2] or ""),
                "hometown": (cells[3] or "").strip() or None,
                "team": team,
                "manufacturer": _make_from_team(team),
            })
        if rows:
            break
    payload = {"event_id": event_id, "class_id": class_id, "entries": rows}
    # Entry lists firm up through the week — cache for an hour.
    _SESSIONS_CACHE[db_key] = (time.time() + 3600, payload)
    _db_cache_put(db_key, payload)
    return payload


@app.get("/live/warm")
def warm_sessions():
    """Pre-fetch every current-event session into cache so the first user tap on
    race day is instant instead of a cold scrape of the results site.

    Self-gating: outside the race window this does nothing but a quick DB check,
    so a frequent cron ping (see .github/workflows/warm.yml) stays cheap. Inside
    the window it warms the session list plus every session's finishing order in
    parallel; already-cached sessions return immediately, so repeated pings only
    pay for new sessions (or a re-warm after a server restart).
    """
    # Warming is cheap and idempotent, so this uses the widest program lead
    # without the on-track check /live needs — warming a Friday that turns out
    # to be quiet just re-caches the same session list.
    live = query(
        """
        SELECT 1 FROM events
        WHERE start_time_utc IS NOT NULL
          AND now() >= start_time_utc - make_interval(hours => %s)
          AND now() <= start_time_utc + interval '9 hours'
        LIMIT 1
        """,
        (_MAX_PROGRAM_LEAD_H,),
    )
    if not live:
        return {"live": False, "warmed": 0, "total": 0}
    data = live_sessions()
    sess = data.get("sessions", [])

    def _warm(s):
        try:
            kwargs = {"p": s.get("p", "view_race_result")}
            if s.get("event_id"):
                kwargs["event_id"] = int(s["event_id"])
                kwargs["rt"] = int(s["rt"])
            live_session_results(int(s["id"]), **kwargs)
            return True
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=6) as ex:
        warmed = sum(ex.map(_warm, sess))
    return {"live": True, "event_name": data.get("event_name"),
            "warmed": warmed, "total": len(sess)}


# --- push notifications ------------------------------------------------------
# The app registers its device token here (no accounts — the token is the id);
# the actual sending lives in src/notify.py, driven by the pipeline.
_DEFAULT_PREFS = {"results": True, "gate": True, "leader": True, "news": True}


class PushRegister(BaseModel):
    token: str
    rider_ids: list[int] = []
    platform: str | None = None
    prefs: dict[str, bool] | None = None   # results | gate | leader | news
    # Per-rider overrides for rider-scoped alerts, keyed by rider id:
    # {"41": {"results": true, "news": false}}. Missing → global prefs apply.
    rider_prefs: dict[str, dict[str, bool]] | None = None


@app.post("/push/register")
def push_register(body: PushRegister):
    """Store/refresh an Expo push token, the riders this device follows, and
    which notification types it wants.

    The token is the identity — re-registering (e.g. after the user stars a new
    rider or flips a toggle in Settings) just updates the row. Idempotent.
    """
    if not body.token.startswith("ExponentPushToken"):
        raise HTTPException(status_code=400, detail="not an Expo push token")
    prefs = {**_DEFAULT_PREFS, **(body.prefs or {})}
    with _pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO push_tokens
                    (token, rider_ids, platform, prefs, rider_prefs, updated_at)
                VALUES (%s, %s, %s, %s, %s, now())
                ON CONFLICT (token) DO UPDATE
                  SET rider_ids   = EXCLUDED.rider_ids,
                      platform    = EXCLUDED.platform,
                      prefs       = EXCLUDED.prefs,
                      rider_prefs = EXCLUDED.rider_prefs,
                      updated_at  = now()
                """,
                (body.token, Json(body.rider_ids), body.platform, Json(prefs),
                 Json(body.rider_prefs or {})),
            )
    return {"ok": True, "following": len(body.rider_ids), "prefs": prefs}


# The lock-screen Live Activity was removed in October 2026: it could not be
# kept reliably in step with the race, and a confidently wrong card cost more
# trust than no card. App builds before 1.7.0 still POST their tokens here, so
# the route stays and accepts them without storing anything — a 404 or 500
# would only add errors to old installs for no benefit.
@app.post("/live-activity/register")
def live_activity_register():
    return {"ok": True}


# --- rundown (newcomer "catch me up" on the current field) -------------------
_SERIES_LONG = {"SX": "Supercross", "MX": "Pro Motocross", "SMX": "SuperMotocross"}


def _first_name(full):
    return (full or "").split(" ")[0]


def _last_name(full):
    return (full or "").split(" ")[-1]


def _title_fight_line(leader, chaser, gap, rounds_left, champion_of=None):
    """One line on the championship. `champion_of` ("2026 SuperMotocross 450")
    means the series is over: a finished title is a result, not a fight. After
    the final the Rundown still read "Jorge holds a slim 7-point lead over
    Haiden — this one's anyone's", a fortnight after Jorge had won it."""
    if champion_of:
        if not chaser:
            return f"{leader} is the {champion_of} champion."
        return (f"{leader} is the {champion_of} champion, {gap} "
                f"point{'s' if gap != 1 else ''} clear of {chaser}.")
    if not chaser:
        return f"{leader} leads the championship."
    left = (f" with {rounds_left} round{'s' if rounds_left != 1 else ''} left"
            if rounds_left else "")
    if gap <= 8:
        return (f"{_first_name(leader)} holds a slim {gap}-point lead over "
                f"{_first_name(chaser)}{left} — this one's anyone's.")
    if gap <= 25:
        return (f"{_first_name(leader)} leads {_first_name(chaser)} by {gap} "
                f"points{left}, but it's far from over.")
    return (f"{_first_name(leader)} has built a commanding {gap}-point lead over "
            f"{_first_name(chaser)}{left}.")


_WIDGET_TTL = 60
_WIDGET_CACHE: dict = {}   # "all" -> (expires_at, payload)


def _widget_cache(payload):
    _WIDGET_CACHE["all"] = (time.time() + _WIDGET_TTL, payload)
    return payload


# How close the next race has to be before the widgets count down to it.
# Further out than this is the off-season as far as a home screen goes: a
# countdown reading "in 3 months" is noise, and the widget shows the MXT mark.
# Server-side so it can change without an app build.
_WIDGET_COUNTDOWN_DAYS = 30
_WIDGET_NEXT_TTL = 300


@app.get("/widget/next")
def widget_next():
    """What the home-screen widgets draw from 1.7.0 on: the next race and its
    gate time, or `show: "logo"` when there is nothing close enough to count
    down to. The widget ticks the countdown itself, so this is read rarely —
    and nothing here is live timing.
    """
    hit = _WIDGET_CACHE.get("next")
    if hit and hit[0] > time.time():
        return hit[1]
    nxt = next_events(limit=1)
    ev = nxt[0] if nxt else None
    gate = ev.get("start_time_utc") if ev else None
    now = datetime.datetime.now(datetime.timezone.utc)
    if (not ev or not isinstance(gate, datetime.datetime)
            or gate - now > datetime.timedelta(days=_WIDGET_COUNTDOWN_DAYS)):
        payload = {"show": "logo", "next": None}
    else:
        payload = {"show": "countdown", "next": {
            "series": ev.get("series"),
            "series_long": _SERIES_LONG.get(ev.get("series"), ev.get("series")),
            "round_label": ev.get("round_label"),
            "venue": ev.get("venue"),
            "city": ev.get("city"),
            "state": ev.get("state"),
            "gate_utc": gate.replace(microsecond=0).isoformat(),
            # Drawn as given, so a phone in another zone still reads ET.
            "start_time_et": ev.get("start_time_et"),
        }}
    _WIDGET_CACHE["next"] = (time.time() + _WIDGET_NEXT_TTL, payload)
    return payload


@app.get("/widget/standings")
def widget_standings():
    """What the home-screen standings widget should show: the championship and
    the next race. Never the live running order — the widgets stopped showing
    live timing in October 2026, because iOS refreshes a widget when it likes,
    and a running order minutes behind the track is wrong data. `live` stays in
    the payload, always false, because builds before 1.7.0 decode it.
    """
    hit = _WIDGET_CACHE.get("all")
    if hit and hit[0] > time.time():
        return hit[1]
    rd = rundown()
    # When the next gates drop. iOS rations widget refreshes by the day, so the
    # widget spends them near the racing and coasts through a quiet week — but
    # only the server knows when that is.
    nxt = next_events(limit=1)
    gate = (nxt[0].get("start_time_utc") if nxt else None)
    return _widget_cache({
        "live": False, "series_long": rd.get("series_long"),
        "next_gate_utc": gate.isoformat() if gate else None,
        "next_venue": (nxt[0].get("venue") if nxt else None),
        # The display string too: the widget should draw what it is given,
        # not re-derive Eastern time on a device in another zone.
        "next_start_et": (nxt[0].get("start_time_et") if nxt else None),
        "classes": rd.get("classes")})


@app.get("/rundown")
def rundown():
    """A newcomer-friendly 'catch me up' on the currently-active series.

    On race day this returns the CURRENT session's running order instead of the
    season table — the home-screen widget reads this endpoint, and season points
    frozen at last week's total are the wrong thing to show mid-moto. (iOS still
    decides when to refresh a widget, so this lags the app; the lock-screen Live
    Activity remains the real-time surface.)
    """
    year = _current_year()

    # Active series = the next upcoming event's, else the latest completed one's.
    nxt = query(
        """
        SELECT s.abbrev, e.venue, e.event_date
        FROM events e JOIN seasons se ON se.id = e.season_id
        JOIN series s ON s.id = se.series_id
        WHERE e.event_date >= CURRENT_DATE ORDER BY e.event_date LIMIT 1
        """
    )
    active = None
    if nxt:
        active = nxt[0]["abbrev"]
        next_event = {"series": nxt[0]["abbrev"], "venue": nxt[0]["venue"],
                      "date": str(nxt[0]["event_date"])}
    else:
        next_event = None
    if not active:
        recent = query(
            """
            SELECT s.abbrev FROM events e JOIN seasons se ON se.id = e.season_id
            JOIN series s ON s.id = se.series_id
            WHERE e.status = 'final' ORDER BY e.event_date DESC LIMIT 1
            """
        )
        active = recent[0]["abbrev"] if recent else "MX"

    # Season progress for the active series.
    prog = query(
        """
        SELECT count(*) AS total,
               count(*) FILTER (WHERE e.status = 'final') AS done
        FROM events e JOIN seasons se ON se.id = e.season_id
        JOIN series s ON s.id = se.series_id
        WHERE s.abbrev = %s AND se.year = %s
        """,
        [active, year],
    )
    total = prog[0]["total"] if prog else 0
    done = prog[0]["done"] if prog else 0
    rounds_left = max(0, total - done)
    season_over = total > 0 and done >= total

    # Latest completed round of the active series (for "won last round").
    last = query(
        """
        SELECT e.id, e.venue FROM events e JOIN seasons se ON se.id = e.season_id
        JOIN series s ON s.id = se.series_id
        WHERE s.abbrev = %s AND e.status = 'final'
          AND EXISTS (SELECT 1 FROM sessions x JOIN results r ON r.session_id = x.id
                      WHERE x.event_id = e.id)
        ORDER BY e.event_date DESC LIMIT 1
        """,
        [active],
    )
    last_venue = last[0]["venue"] if last else None
    last_winner = {}  # class -> winner name
    if last:
        wr = query(
            """
            SELECT sess.class, ri.full_name, SUM(r.points) AS pts
            FROM results r JOIN sessions sess ON sess.id = r.session_id
            JOIN riders ri ON ri.id = r.rider_id
            WHERE sess.event_id = %s AND sess.type = ANY(%s)
            GROUP BY sess.class, ri.full_name
            ORDER BY sess.class, pts DESC
            """,
            [last[0]["id"], ["main", "moto"]],
        )
        for row in wr:
            last_winner.setdefault(row["class"], row["full_name"])

    # Standings top-5 per class for the active series. SMX's come off the
    # official playoff table — `standings` holds its seeding.
    if active == "SMX" and _smx_playoff_ids(year):
        try:
            rows = [r for r in _smx_standings(None, year) if r["position"] <= 5]
        except Exception:
            rows = []
    else:
        rows = query(
            """
            SELECT st.class, st.position, r.id AS rider_id, r.full_name,
                   COALESCE(rs.number, r.number) AS number,
                   COALESCE(rs.manufacturer, r.manufacturer) AS manufacturer,
                   COALESCE(r.headshot_override, r.headshot_racerx, r.headshot_url) AS headshot_url,
                   r.hometown,
                   st.points, st.wins, st.podiums
            FROM standings st JOIN seasons se ON se.id = st.season_id
            JOIN series s ON s.id = se.series_id JOIN riders r ON r.id = st.rider_id
            LEFT JOIN rider_seasons rs ON rs.rider_id = r.id AND rs.year = se.year
            WHERE s.abbrev = %s AND se.year = %s AND st.position <= 5
            ORDER BY st.class, st.position
            """,
            [active, year],
        )
    by_class = {}
    for r in rows:
        by_class.setdefault(r["class"], []).append(r)

    def class_sort(c):  # 450 first, then 250 variants
        return (0 if c.startswith("450") else 1, c)

    classes = []
    for cls in sorted(by_class, key=class_sort):
        cr = by_class[cls]
        leader, chaser = cr[0], (cr[1] if len(cr) > 1 else None)
        gap = (chaser["points"] and leader["points"] - chaser["points"]) if chaser else 0
        classes.append({
            "class": cls,
            "leader": {k: leader[k] for k in
                       ("rider_id", "full_name", "number", "manufacturer",
                        "headshot_url", "hometown", "points", "wins", "podiums")},
            "chaser": ({"full_name": chaser["full_name"], "gap": gap}
                       if chaser else None),
            "title_fight": _title_fight_line(
                leader["full_name"], chaser["full_name"] if chaser else None,
                gap, rounds_left,
                champion_of=(f"{year} {_SERIES_LONG.get(active, active)} {cls}"
                             if season_over else None)),
            "won_last_round": last_winner.get(cls),
            "top5": [{"rider_id": x["rider_id"], "position": x["position"],
                      "full_name": x["full_name"], "number": x["number"],
                      "manufacturer": x["manufacturer"], "points": x["points"]}
                     for x in cr],
        })

    # Auto-generated storylines.
    storylines = []
    for c in classes:
        names = [x["full_name"] for x in c["top5"][:3]]
        surs = [_last_name(n) for n in names]
        for sur in set(surs):
            if surs.count(sur) >= 2:
                who = [n for n in names if _last_name(n) == sur]
                storylines.append(
                    f"👨‍👦 The {sur} family is running the {c['class']} class — "
                    f"{' and '.join(_first_name(n) for n in who)} sit inside the top 3.")
                break
    for c in classes:
        if c["chaser"] and c["chaser"]["gap"] <= 8:
            if season_over:
                storylines.append(
                    f"🏆 {c['leader']['full_name']} took the {c['class']} title "
                    f"by just {c['chaser']['gap']} points.")
            else:
                storylines.append(
                    f"🔥 The {c['class']} title is on a knife's edge — just "
                    f"{c['chaser']['gap']} points separate the top two.")
    if last_venue and last_winner:
        first_cls = classes[0]["class"] if classes else None
        w = last_winner.get(first_cls)
        if w:
            storylines.append(f"🏁 {_first_name(w)} took the win at {last_venue}.")

    # One-line nod to the series that already wrapped (context for newcomers).
    prev_note = None
    if active == "MX":
        champ = query(
            """
            SELECT r.full_name FROM standings st
            JOIN seasons se ON se.id = st.season_id
            JOIN series s ON s.id = se.series_id JOIN riders r ON r.id = st.rider_id
            WHERE s.abbrev = 'SX' AND st.class = '450' AND st.position = 1
              AND se.year = %s LIMIT 1
            """,
            [year],
        )
        if champ:
            prev_note = (f"Supercross wrapped up earlier this year — "
                         f"{champ[0]['full_name']} took the 450 title. Now the "
                         f"series moves outdoors for Pro Motocross.")

    how_it_works = [
        "The year has three championships: Supercross (winter, in stadiums), "
        "Pro Motocross (summer, outdoors), and the SuperMotocross playoffs (fall).",
        "Two classes race at every round: 450 (the premier class, the stars) and "
        "250 (the up-and-comers).",
        "In Motocross each round is two races (motos) — combine both finishes for "
        "the overall. Most points at season's end wins the title.",
    ]

    return {
        "series": active,
        "series_long": _SERIES_LONG.get(active, active),
        "as_of": f"after {last_venue}" if last_venue else "preseason",
        "rounds_done": done, "rounds_total": total, "rounds_left": rounds_left,
        "season_over": season_over,
        "how_it_works": how_it_works,
        "previous_series_note": prev_note,
        "classes": classes,
        "storylines": storylines,
        "next_event": next_event,
    }


# --- recap -------------------------------------------------------------------
@app.get("/recap")
def recap():
    """Summary of the most recent completed event, for the in-app recap story.

    Event "overall" per class = most points scored across that event's
    sessions (works for SX mains and MX two-moto rounds alike), tie-broken by
    the better finish in the final session.
    """
    ev_rows = query(
        """
        SELECT e.id AS event_id, s.abbrev AS series, e.round_number,
               e.round_label, e.venue, e.city, e.state, e.event_date
        FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE e.status = 'final'
          AND EXISTS (SELECT 1 FROM sessions sess
                      JOIN results r ON r.session_id = sess.id
                      WHERE sess.event_id = e.id)
        ORDER BY e.event_date DESC
        LIMIT 1
        """
    )
    if not ev_rows:
        return {"event": None, "classes": []}
    ev = ev_rows[0]

    rows = query(
        """
        SELECT sess.class, sess.id AS session_id, sess.label,
               r.rider_id, ri.full_name,
               -- What they raced under at THIS round's season.
               COALESCE(rs.number, ri.number) AS number,
               COALESCE(rs.manufacturer, ri.manufacturer) AS manufacturer,
               COALESCE(ri.headshot_override, ri.headshot_racerx, ri.headshot_url) AS headshot_url,
               r.position, r.points
        FROM sessions sess
        JOIN results r ON r.session_id = sess.id
        JOIN riders  ri ON ri.id = r.rider_id
        LEFT JOIN rider_seasons rs ON rs.rider_id = ri.id
                                  AND rs.year = extract(year FROM %s::date)
        WHERE sess.event_id = %s
        """,
        [ev["event_date"], ev["event_id"]],
    )

    classes = []
    by_class: dict[str, list] = {}
    for r in rows:
        by_class.setdefault(r["class"], []).append(r)

    for cls, cls_rows in sorted(by_class.items(),
                                  key=lambda kv: ({'450': 0, '250': 1}.get(kv[0], 2), kv[0])):
        # 450, then 250, then anything else. This was reverse-alphabetical,
        # which only put 450 first while 450 and 250 were the only classes:
        # the final also ran a WMX main, and its recap led with WMX.
        last_session = max(r["session_id"] for r in cls_rows)
        agg: dict[int, dict] = {}
        for r in cls_rows:
            a = agg.setdefault(r["rider_id"], {
                "full_name": r["full_name"], "number": r["number"],
                "manufacturer": r["manufacturer"],
                "headshot_url": r["headshot_url"],
                "event_points": 0, "last_pos": 999, "finishes": [],
            })
            a["event_points"] += r["points"] or 0
            if r["position"]:
                a["finishes"].append(r["position"])
                if r["session_id"] == last_session:
                    a["last_pos"] = r["position"]
        ranked = sorted(
            agg.values(),
            key=lambda a: (-a["event_points"], a["last_pos"]),
        )
        podium = []
        for i, a in enumerate(ranked[:3], start=1):
            podium.append({
                "overall": i,
                "full_name": a["full_name"],
                "number": a["number"],
                "manufacturer": a["manufacturer"],
                "headshot_url": a["headshot_url"],
                "event_points": a["event_points"],
                "finishes": "-".join(str(f) for f in a["finishes"]),
            })
        # Championship top-3 after this round (SX 250 splits into East/West).
        # SMX's is the official playoff table — `standings` holds its seeding.
        smx_year = ev["event_date"].year if ev.get("event_date") else None
        if ev["series"] == "SMX" and _smx_playoff_ids(smx_year):
            try:
                st = [{"class": r["class"], "position": r["position"],
                       "full_name": r["full_name"], "points": r["points"]}
                      for r in _smx_standings(cls, smx_year)
                      if r["position"] <= 3]
            except Exception:
                st = []
        else:
            st = query(
                """
                SELECT st.class, st.position, r.full_name, st.points
                FROM standings st
                JOIN seasons se ON se.id = st.season_id
                JOIN series  s  ON s.id  = se.series_id
                JOIN riders  r  ON r.id  = st.rider_id
                WHERE s.abbrev = %s AND st.class LIKE %s AND st.position <= 3
                ORDER BY st.class, st.position
                """,
                [ev["series"], f"{cls}%"],
            )
        classes.append({"class": cls, "podium": podium, "standings_top3": st})

    return {"event": ev, "classes": classes}


# --- events ----------------------------------------------------------------
_OVERALL_LABEL_RE = re.compile(
    r'href="[^"]*view_multi_main_result&(?:amp;)?id=(\d+)"[^>]*>(.*?)</a>', re.S)
# "2-1", or "4-2-3" for an SX Triple Crown: every race of the round scored.
_MOTO_PAIR_RE = re.compile(r"^\d+(?:-\d+)+$")


def _overall_block_is_settled(block) -> bool:
    """Same question as _overall_is_settled, asked of one class's board.

    A freshly parsed board carries the parser's own verdict, which is the one
    to trust: only the parser saw the columns. Boards read back out of the
    cache predate that, so fall back to the rows — the site scores every
    finisher in every moto, DNFs included, so a top-ten row that is not a run
    of numbers is a race that has not happened yet.
    """
    if "settled" in block:
        return bool(block["settled"])
    return _overall_is_settled(
        [bool(_MOTO_PAIR_RE.match((r.get("primary") or "").strip()))
         for r in block.get("rows") or []])


_COMBQUAL_LABEL_RE = re.compile(
    r'href="[^"]*view_combined_round_ranking&(?:amp;)?id=(\d+)&(?:amp;)?rt=(\d+)'
    r'&(?:amp;)?class_id=(\d+)"[^>]*>(.*?)</a>', re.S)


def _event_qualifying(source_url):
    """The round's COMBINED qualifying — the official gate-pick order.

    Group A and Group B merged into one board by best lap, which is the result
    that actually decides where a rider lines up. The per-group sessions are on
    the Race Day tab while the day is running; what belongs on a finished
    round's page is the answer the day produced.

    NOT immutable while the day runs: it is a running total that moves after
    every qualifying session. Kept for good only once every block is final
    (see _results_can_still_change).
    """
    smx = _event_smx_id(source_url)
    if not smx:
        return []
    key = f"qualifying:{smx}"
    stored = _db_cache_get(key)
    # Only a board built entirely from final copies is kept; anything older
    # (every one saved before `final` existed) is rebuilt from fresh pages.
    if stored and all(b.get("final") for b in stored):
        return stored
    mem_key = ("qualifying", smx)
    live = _sessions_cache_get(mem_key)
    if live is not None:
        return live

    try:
        page = requests.get(f"{_RESULTS_HOME}?p=view_event&id={smx}",
                            headers=_LRM_HEADERS, timeout=20)
        page.raise_for_status()
    except Exception:
        return []

    out, seen = [], set()
    for event_id, rt, class_id, raw_label in _COMBQUAL_LABEL_RE.findall(page.text):
        label = re.sub(r"<[^>]+>", "", raw_label).strip()
        if not label or class_id in seen:
            continue          # each link appears twice: the row and its PDF
        seen.add(class_id)
        try:
            res = live_session_results(int(class_id),
                                       p="view_combined_round_ranking",
                                       event_id=int(event_id), rt=int(rt))
        except Exception:
            continue
        rows = (res or {}).get("results") or []
        if rows:
            out.append({"label": label, "class_id": class_id, "rows": rows,
                        "final": bool((res or {}).get("final"))})
    out.sort(key=lambda b: b["label"])

    if out and all(b["final"] for b in out):
        _db_cache_put(key, out)
    else:
        _SESSIONS_CACHE[mem_key] = (time.time() + _LIVE_RESULT_TTL, out)
    return out


def _event_overall(source_url, event_status=None, expected_classes=0):
    """The round's OVERALL result — both motos combined, as the series scores it.

    Per-moto results answer "who won that moto". They do not answer "who won the
    round", which is the question a championship is actually decided by: a 2-1
    beats a 1-4 and no amount of staring at two separate lists makes that
    obvious. The series publishes the combined table, with each rider's two
    finishes and the points they add up to, so take that rather than adding
    motos up ourselves — the same reasoning that fixed the standings.

    Persisted in the database once the round is over — every class that raced,
    each with both motos. The results site only serves an event while it is
    current, so without keeping this the Overall would vanish the moment the
    next round goes on track, which is exactly when someone wants to look back
    at it. Only the finished board earns that, though: this cache has no
    expiry, so anything stored mid-round is stored for good.
    """
    smx = _event_smx_id(source_url)
    if not smx:
        return []
    key = f"overall:{smx}"
    stored = _db_cache_get(key) or []
    for b in stored:     # boards banked before `scoring` existed say "3 pts"
        b["scoring"] = _label_overall_totals(b.get("rows") or [])
    if stored and len(stored) >= max(expected_classes, 1):
        return stored           # every class that raced is on the board
    # Re-scraping the link page per request would be brutal on race day, when
    # the board is deliberately not being persisted. Hold it in memory instead.
    mem_key = ("overall", smx)
    live = _sessions_cache_get(mem_key)
    if live is not None:
        return live

    try:
        page = requests.get(f"{_RESULTS_HOME}?p=view_event&id={smx}",
                            headers=_LRM_HEADERS, timeout=20)
        page.raise_for_status()
    except Exception:
        return stored     # the site is down; a partial board beats no board

    out = []
    seen = set()
    for race_id, raw_label in _OVERALL_LABEL_RE.findall(page.text):
        label = re.sub(r"<[^>]+>", "", raw_label).strip()
        if not label or race_id in seen:
            continue          # each link appears twice: the row and its PDF
        seen.add(race_id)
        try:
            res = live_session_results(int(race_id), p="view_multi_main_result")
        except Exception:
            continue
        rows = (res or {}).get("results") or []
        if rows:
            out.append({"label": label, "race_id": race_id, "rows": rows,
                        "settled": bool((res or {}).get("settled")),
                        "scoring": _label_overall_totals(rows)})

    # A class is missing from `out` two ways: its second moto has not run, or
    # the site has not posted its Overall link yet — at noon the page may list
    # 250 only, and the 450's link lands minutes after the last moto, which is
    # exactly when everyone is looking. So merge rather than replace: a class
    # already banked stays banked, and a class that arrives later joins it.
    blocks = {b["race_id"]: b for b in stored}   # everything stored is settled
    for b in out:
        if b["race_id"] not in blocks or _overall_block_is_settled(b):
            blocks[b["race_id"]] = b            # never trade down to half a board
    shown = sorted(blocks.values(), key=lambda b: b["label"])

    # Persist only the round's finished answer: every class that raced, each
    # with both motos. This key has no expiry, so what goes in is what the
    # round is remembered as long after the site has stopped serving it.
    if (shown and event_status == "final"
            and len(shown) >= max(expected_classes, 1)
            and all(_overall_block_is_settled(b) for b in shown)):
        _db_cache_put(key, shown)
    else:
        _SESSIONS_CACHE[mem_key] = (time.time() + _OVERALL_PROVISIONAL_TTL,
                                    shown)
    return shown


@app.get("/events/{event_id}")
def event(event_id: int):
    info = query(
        """
        SELECT e.id, s.abbrev AS series, e.round_number, e.round_label,
               e.venue, e.city, e.state, e.event_date, e.start_time_utc,
               e.status, e.source_url
        FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE e.id = %s
        """,
        [event_id],
    )
    if not info:
        raise HTTPException(status_code=404, detail="event not found")
    source_url = info[0].pop("source_url", None)
    info[0]["track_map"] = _event_track_map(source_url)
    sessions = query(
        "SELECT id, class, type, label FROM sessions WHERE event_id = %s ORDER BY id",
        [event_id],
    )
    # Both motos combined — who actually won the round, not just each moto.
    # The classes that raced tell us how many Overalls to expect: MX runs 250
    # and 450, plus WMX on the rounds it supports.
    info[0]["overall"] = _event_overall(
        source_url, info[0].get("status"),
        len({s["class"] for s in sessions if s["class"]}))
    # The gate-pick order the morning produced. Not in `sessions`: the results
    # pipeline ingests races, which is what scores a championship, so a
    # finished round's page had no qualifying on it at all.
    info[0]["qualifying"] = _event_qualifying(source_url)
    results = query(
        """
        SELECT sess.id AS session_id, sess.class, sess.label, res.position,
               -- The number he raced THIS round under, not his latest.
               r.id AS rider_id, r.full_name, COALESCE(rs.number, r.number) AS number,
               res.points, res.status
        FROM sessions sess
        JOIN events  e   ON e.id = sess.event_id
        JOIN seasons se  ON se.id = e.season_id
        JOIN results res ON res.session_id = sess.id
        JOIN riders  r   ON r.id = res.rider_id
        LEFT JOIN rider_seasons rs ON rs.rider_id = r.id AND rs.year = se.year
        WHERE sess.event_id = %s
        ORDER BY sess.id, res.position
        """,
        [event_id],
    )
    return {"event": info[0], "sessions": sessions, "results": results}


# --- video feed ---------------------------------------------------------------
# YouTube publishes a public RSS feed per channel (no API key, no quota) listing
# the latest uploads — enough for a browsable feed. The app plays these through
# YouTube's official IFrame player, which is what their terms require: we never
# touch the underlying streams. That also sidesteps the broadcast-footage
# copyright problem entirely — this is the publishers' own content, in their own
# player, with their ads intact.
#
# Exclusions, every one VERIFIED by resolving the handle and reading the feed.
# Don't "helpfully" re-add them:
#   @vitalmx        -> "Vital MTB". Mountain biking, not moto.
#   @dirtshark      -> Monster Energy's GENERAL channel. Of 15 recent uploads,
#                      most were UFC, NASCAR, skateboarding and BMX; only a few
#                      were moto. It would bury the feed in other sports.
#   @TheDeeganShow  -> Brian Deegan's lifestyle vlog (skiing, fishing, golf,
#                      hospital visits), titled with bare dates, last upload
#                      months old. The moto Deegan channel is @deegan38,
#                      "The Deegans", which IS included below.
#   Resolve fine but serve ZERO entries: Swapmoto Live
#                      (UCvOh-WOBvelVw2akcAdjyMQ), Ken Roczen, Hunter Lawrence,
#                      Filthy Phil. A channel page existing proves nothing —
#                      always check the RSS actually has <entry> blocks.
#   Dormant: Jett Lawrence (last upload 2023), MotocrossActionMag (2013),
#                      @haidendeegan38 (2024 — the family channel is the live one).
#
# `category` rides along to the app so a feed of race reports and a feed of
# rider vlogs can be told apart:
#   "coverage" — the official series feeds and the moto press
#   "riders"   — riders', families' and teams' own channels: vlogs, training,
#                behind the gate. The fun stuff, not the reporting.
_YT_CHANNELS = [
    ("SuperMotocross", "UCcAjWBbd4aO4AhoovRKNbag", "coverage"),  # official SX/SMX
    ("Pro Motocross",  "UCKtQ4DDoVusEa1i_Q8OEyew", "coverage"),  # official MX
    ("Racer X",        "UCzLDrufzDTIQX_F20r0EiMA", "coverage"),
    ("PulpMX",         "UCpMfM2f4b6ehg1H_olAx02Q", "coverage"),
    ("Gypsy Tales",    "UCsBGR5UR7UCyLvNbHSxisFQ", "coverage"),
    ("The Deegans",    "UCYkwcqwLUXZu3aJ7VO5VONg", "riders"),    # @deegan38
    ("Cooper Webb",    "UCUKbW-YuZql6kJJGwILlN8Q", "riders"),    # @CooperWebb2
    ("ClubMX",         "UCxcECIOXyo_0imPDHqvfvmQ", "riders"),    # the training barn
]
_YT_RSS = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
_VIDEOS_TTL = 900            # uploads aren't frequent; 15 min is plenty
_VIDEOS_CACHE: dict = {}     # 'all' -> (expires_at, items)

_YT_ENTRY_RE = re.compile(r"<entry>(.*?)</entry>", re.S)
_YT_VID_RE = re.compile(r"<yt:videoId>(.*?)</yt:videoId>")
_YT_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S)
_YT_PUB_RE = re.compile(r"<published>(.*?)</published>")


def _yt_channel_videos(name: str, channel_id: str, category: str = "coverage"):
    """Latest uploads for one channel. Never raises — one dead channel must not
    empty the whole feed."""
    from html import unescape
    out = []
    try:
        resp = requests.get(_YT_RSS.format(channel_id), timeout=15)
        for block in _YT_ENTRY_RE.findall(resp.text):
            vid = _YT_VID_RE.search(block)
            title = _YT_TITLE_RE.search(block)
            if not vid or not title:
                continue
            pub = _YT_PUB_RE.search(block)
            vid_id = vid.group(1)
            out.append({
                "video_id": vid_id,
                "title": unescape(title.group(1)).strip(),
                "channel": name,
                "category": category,
                "published_at": pub.group(1) if pub else None,
                "thumbnail": f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg",
                "url": f"https://www.youtube.com/watch?v={vid_id}",
            })
    except Exception:
        pass
    return out


@app.get("/videos")
def videos(limit: int = 40):
    """Latest moto videos across the major channels, newest first."""
    hit = _VIDEOS_CACHE.get("all")
    if hit and hit[0] > time.time():
        return hit[1][:limit]

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(_yt_channel_videos, n, c, cat)
                for n, c, cat in _YT_CHANNELS]
        items = [v for f in futs for v in f.result()]

    if items:
        items.sort(key=lambda x: x.get("published_at") or "", reverse=True)
        _VIDEOS_CACHE["all"] = (time.time() + _VIDEOS_TTL, items)
        _db_cache_put("videos:latest", items)
        return items[:limit]

    # Every channel failed (network blip) — serve the last good copy.
    return (_db_cache_get("videos:latest") or [])[:limit]


# --- podcasts -----------------------------------------------------------------
# Standard podcast RSS: each <item> carries an <enclosure> pointing at the audio
# file, which is exactly what a player needs. Feed URLs came from the iTunes
# lookup API (entity=podcast exposes feedUrl), and every one was verified to have
# a 1:1 item->enclosure ratio before being listed here.
_PODCAST_FEEDS = [
    ("The PulpMX Show",  "https://www.pulpmx.com/apptabs/z_pmxs.xml"),
    ("Steve Matthes Show", "https://www.pulpmx.com/apptabs/z_tsms.xml"),
    ("Racer X Podcast",  "https://rss.libsyn.com/shows/117643/destinations/676139.xml"),
    ("Gypsy Tales",      "https://rss.art19.com/gypsy-tales"),
    ("Swapmoto Live",    "https://www.podserve.fm/series/rss/20/swapmoto-live-podcast.rss"),
    ("Whiskey Throttle", "https://anchor.fm/s/dbada008/podcast/rss"),
    # The riders' own shows and the race-weekend analysis, added 2026-08-24.
    ("Title 24",         "https://www.omnycontent.com/d/playlist/"
                         "006cbbeb-1b7a-4729-b380-b3df0127e8db/"
                         "abca8ab4-52fa-42a6-b48b-b3df0134b5e5/"
                         "1b3e1524-6aab-4504-983e-b3df0134b5ec/podcast.rss"),
    ("The AC & JB Show", "https://rss.buzzsprout.com/2446503.rss"),
    ("Fly Racing Moto:60", "https://www.pulpmx.com/apptabs/z_pmxpreshow.xml"),
    ("Industry Seating", "https://www.pulpmx.com/apptabs/industryseating.xml"),
    ("Vital MX",         "https://rss.buzzsprout.com/184926.rss"),
]
# Back catalogues are enormous (Steve Matthes alone has 2,700+ episodes), so we
# only keep the newest few per show and cache hard — new episodes are weekly.
_POD_PER_SHOW = 8
_PODCASTS_TTL = 1800
_PODCASTS_CACHE: dict = {}

_POD_ITEM_RE = re.compile(r"<item[^>]*>(.*?)</item>", re.S)
_POD_TITLE_RE = re.compile(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", re.S)
_POD_ENC_RE = re.compile(r"<enclosure[^>]+url=\"([^\"]+)\"", re.I)
_POD_DATE_RE = re.compile(r"<pubDate>(.*?)</pubDate>", re.S)
_POD_DUR_RE = re.compile(r"<itunes:duration>(.*?)</itunes:duration>", re.I | re.S)
_POD_IMG_RE = re.compile(r"<itunes:image[^>]+href=\"([^\"]+)\"", re.I)


def _https(url):
    """iOS App Transport Security silently refuses plain http:// media, so an
    http artwork URL just renders blank (that's why the Steve Matthes Show had
    no cover art). These hosts all serve the same asset over TLS."""
    if isinstance(url, str) and url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


def _pod_duration(raw):
    """<itunes:duration> is either H:MM:SS or a bare seconds count depending on
    the host (Swapmoto sends "3800", the rest send "1:58:13"). Normalise so the
    app never has to guess."""
    if not raw:
        return None
    raw = raw.strip()
    if ":" in raw:
        return raw
    try:
        secs = int(float(raw))
    except ValueError:
        return raw
    hrs, rem = divmod(secs, 3600)
    mins, sec = divmod(rem, 60)
    return f"{hrs}:{mins:02d}:{sec:02d}" if hrs else f"{mins}:{sec:02d}"


def _podcast_episodes(show: str, feed_url: str):
    """Newest episodes for one show. Never raises."""
    from email.utils import parsedate_to_datetime
    from html import unescape
    out = []
    try:
        # Send a User-Agent. Buzzsprout answers an anonymous request with 403
        # and 4KB of error HTML, which has no <item> in it — so the show came
        # back as "no episodes" rather than as a failure, and simply was not
        # there. A whole podcast can go missing this quietly.
        resp = requests.get(feed_url, headers=_LRM_HEADERS, timeout=25)
        resp.raise_for_status()
        body = resp.text
        art = _POD_IMG_RE.search(body)          # channel art precedes the items
        artwork = art.group(1) if art else None
        for block in _POD_ITEM_RE.findall(body)[:_POD_PER_SHOW]:
            enc = _POD_ENC_RE.search(block)
            title = _POD_TITLE_RE.search(block)
            if not enc or not title:
                continue
            published = None
            d = _POD_DATE_RE.search(block)
            if d:
                try:
                    dt = parsedate_to_datetime(d.group(1).strip())
                    if dt.tzinfo:               # normalise so ISO strings sort
                        dt = dt.astimezone(datetime.timezone.utc)
                    published = dt.isoformat()
                except Exception:
                    published = None
            dur = _POD_DUR_RE.search(block)
            out.append({
                "show": show,
                "title": unescape(title.group(1)).strip(),
                "audio_url": _https(enc.group(1)),
                "published_at": published,
                "duration": _pod_duration(dur.group(1)) if dur else None,
                "artwork": _https(artwork),
            })
    except Exception:
        pass
    return out


@app.get("/podcasts")
def podcasts(limit: int = 40):
    """Newest episodes across the major moto podcasts, newest first."""
    hit = _PODCASTS_CACHE.get("all")
    if hit and hit[0] > time.time():
        return hit[1][:limit]

    # One worker per show: the list is short and every fetch is a
    # different host, so they all wait on the network together.
    with ThreadPoolExecutor(max_workers=len(_PODCAST_FEEDS)) as ex:
        futs = [ex.submit(_podcast_episodes, n, u) for n, u in _PODCAST_FEEDS]
        items = [e for f in futs for e in f.result()]

    if items:
        items.sort(key=lambda x: x.get("published_at") or "", reverse=True)
        _PODCASTS_CACHE["all"] = (time.time() + _PODCASTS_TTL, items)
        _db_cache_put("podcasts:latest", items)
        return items[:limit]

    return (_db_cache_get("podcasts:latest") or [])[:limit]


# --- head-to-head rider comparison --------------------------------------------
# A season's story is usually a rivalry — the Lawrence brothers are 12 points
# apart with rounds to go. Every moto finish is already stored, so this needs no
# new data collection, just the right query.
@app.get("/compare")
def compare(
    a: int,
    b: int,
    series: str = "MX",
    klass: str | None = Query("450", alias="class"),
    year: int | None = None,
):
    """Season-long head-to-head between two riders in one class."""
    year = year or _current_year()
    ids = [a, b]

    riders = {
        r["rider_id"]: dict(r, points=None, position=None, wins=None, podiums=None)
        for r in query(
            """
            SELECT r.id AS rider_id, r.full_name,
                   -- The season being compared, not the riders' latest teams.
                   COALESCE(rs.number, r.number) AS number,
                   COALESCE(rs.team, r.team) AS team,
                   COALESCE(rs.manufacturer, r.manufacturer) AS manufacturer,
                   COALESCE(r.headshot_override, r.headshot_racerx, r.headshot_url) AS headshot_url
            FROM riders r
            LEFT JOIN rider_seasons rs ON rs.rider_id = r.id AND rs.year = %s
            WHERE r.id = ANY(%s)
            """,
            (year, ids),
        )
    }
    if len(riders) < 2:
        raise HTTPException(status_code=404, detail="rider not found")

    for st in query(
        """
        SELECT st.rider_id, st.position, st.points, st.wins, st.podiums
        FROM standings st
        JOIN seasons se ON se.id = st.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE s.abbrev = %s AND se.year = %s AND st.class = %s
          AND st.rider_id = ANY(%s)
        """,
        (series.upper(), year, klass, ids),
    ):
        riders[st["rider_id"]].update(
            position=st["position"], points=st["points"],
            wins=st["wins"], podiums=st["podiums"])

    # WMX isn't in the standings table (scraped series-points page instead), so
    # the moto-by-moto half below already worked while both riders' championship
    # lines came back null. Fill them from the same source /standings uses.
    if (klass or "").upper() == "WMX":
        for rid in ids:
            row = _wmx_row_for(rid, year)
            if row:
                riders[rid].update(
                    position=row.get("position"), points=row.get("points"),
                    wins=row.get("wins"), podiums=row.get("podiums"))

    # SMX: the rows just read are the playoff SEEDING. Overwrite them with the
    # official playoff table — and a rider who isn't in it has no SMX line.
    if series.upper() == "SMX" and _smx_playoff_ids(year):
        try:
            smx = {r["rider_id"]: r for r in _smx_standings(klass, year)
                   if r.get("rider_id")}
        except Exception:
            smx = {}
        for rid in ids:
            row = smx.get(rid) or {}
            riders[rid].update(
                position=row.get("position"), points=row.get("points"),
                wins=row.get("wins"), podiums=row.get("podiums"))

    rows = query(
        """
        SELECT e.round_number, e.venue, e.event_date, ses.id AS session_id,
               ses.label, res.rider_id, res.position, res.points
        FROM results res
        JOIN sessions ses ON ses.id = res.session_id
        JOIN events   e   ON e.id   = ses.event_id
        JOIN seasons  se  ON se.id  = e.season_id
        JOIN series   s   ON s.id   = se.series_id
        WHERE s.abbrev = %s AND se.year = %s AND ses.class = %s
          AND ses.type IN ('main', 'moto') AND res.rider_id = ANY(%s)
        ORDER BY e.round_number, ses.id
        """,
        (series.upper(), year, klass, ids),
    )

    rounds: dict = {}
    for r in rows:
        rnd = rounds.setdefault(r["round_number"], {
            "round": r["round_number"], "venue": r["venue"],
            "date": str(r["event_date"]), "sessions": {},
            "a_points": 0, "b_points": 0,
        })
        sess = rnd["sessions"].setdefault(
            r["session_id"], {"label": r["label"], "a": None, "b": None})
        side = "a" if r["rider_id"] == a else "b"
        sess[side] = r["position"]
        rnd[f"{side}_points"] += r["points"] or 0

    # The headline number: how many motos each rider finished ahead of the
    # other. Only motos where BOTH actually have a result count, so a DNS by
    # one rider isn't scored as a "win" for the other.
    wins_a = wins_b = 0
    out_rounds = []
    for rnd in rounds.values():
        sessions = list(rnd["sessions"].values())
        for sess in sessions:
            if sess["a"] and sess["b"]:
                if sess["a"] < sess["b"]:
                    wins_a += 1
                elif sess["b"] < sess["a"]:
                    wins_b += 1
        rnd["sessions"] = sessions
        rnd["winner"] = ("a" if rnd["a_points"] > rnd["b_points"]
                         else "b" if rnd["b_points"] > rnd["a_points"] else None)
        out_rounds.append(rnd)
    out_rounds.sort(key=lambda x: x["round"], reverse=True)

    return {
        "series": series.upper(), "class": klass, "year": year,
        "a": riders.get(a), "b": riders.get(b),
        "head_to_head": {"a": wins_a, "b": wins_b, "motos": wins_a + wins_b},
        "rounds": out_rounds,
    }

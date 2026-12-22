"""Push-notification triggers.

Runs in the pipeline (``scheduler --job notify``), NOT the API, so it stays free
of any FastAPI import. Each trigger reads current DB state and fires only what
hasn't been sent yet — deduped via the ``push_sent`` ledger — so it's safe to run
every few minutes.

Notifications are "fire once when it happens, to whoever's subscribed right
then." The ledger is marked even when there are zero subscribers, so a user who
installs later never gets a burst of stale alerts for things that already
happened.
"""

import datetime
import json
import logging
from zoneinfo import ZoneInfo

import requests

from .db import get_connection

log = logging.getLogger("moto.notify")

_EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
_SERIES_LONG = {"SX": "Supercross", "MX": "Pro Motocross", "SMX": "SuperMotocross"}


def send_push(tokens, title, body, data=None):
    """Deliver one notification to many Expo tokens (batched ≤100 per request)."""
    tokens = list(dict.fromkeys(t for t in tokens if t))   # de-dupe, drop blanks
    if not tokens:
        return 0
    sent = 0
    for i in range(0, len(tokens), 100):
        batch = tokens[i:i + 100]
        messages = [{"to": t, "title": title, "body": body,
                     "sound": "default", "data": data or {}} for t in batch]
        try:
            resp = requests.post(_EXPO_PUSH_URL, json=messages, timeout=15)
            resp.raise_for_status()
            sent += len(batch)
        except requests.RequestException:
            log.warning("push batch failed", exc_info=True)
    return sent


# --- ledger + targeting helpers ----------------------------------------------
def _seen(cur, key):
    """Return None if the key is unseen, else the stored (value,) row."""
    cur.execute("SELECT value FROM push_sent WHERE key = %s", (key,))
    return cur.fetchone()


def _mark(cur, key, value=None):
    cur.execute(
        """
        INSERT INTO push_sent (key, value, sent_at) VALUES (%s, %s, now())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, sent_at = now()
        """,
        (key, value),
    )


def _tokens_following(cur, rider_ids, pref):
    """Tokens that follow any given rider and want `pref` alerts for them.

    Per-rider overrides (rider_prefs["41"]["news"] = false) win over the
    device's global toggle; a missing override falls back to the global pref,
    and a missing global pref defaults on.
    """
    ids = [int(r) for r in rider_ids]
    if not ids:
        return []
    cur.execute(
        """
        SELECT DISTINCT token FROM push_tokens
        WHERE EXISTS (
            SELECT 1 FROM jsonb_array_elements(rider_ids) e
            WHERE (e #>> '{}')::int = ANY(%s)
              AND COALESCE(
                    (rider_prefs -> (e #>> '{}') ->> %s)::boolean,
                    (prefs ->> %s)::boolean,
                    true)
        )
        """,
        (ids, pref, pref),
    )
    return [r[0] for r in cur.fetchall()]


def _all_tokens(cur, pref):
    """Every token with the `pref` toggle on (for broadcast alerts)."""
    cur.execute(
        "SELECT token FROM push_tokens WHERE COALESCE((prefs ->> %s)::boolean, true)",
        (pref,),
    )
    return [r[0] for r in cur.fetchall()]


def _last_name(full):
    return (full or "").split(" ")[-1]


# --- triggers ----------------------------------------------------------------
# How long after the gate drops a podium is still news. A result that lands
# inside this is the race unfolding; one that lands after it is a repair.
_RESULT_ALERT_WINDOW = datetime.timedelta(hours=18)


def _rider_results(cur):
    """A followed rider wins/podiums a points session (main or moto)."""
    cur.execute(
        """
        SELECT r.session_id, r.rider_id, r.position, ri.full_name,
               sess.label, e.venue, e.start_time_utc
        FROM results r
        JOIN sessions sess ON sess.id = r.session_id
        JOIN events e ON e.id = sess.event_id
        JOIN riders ri ON ri.id = r.rider_id
        WHERE r.position BETWEEN 1 AND 3
          AND sess.type IN ('main', 'moto')
          AND e.event_date >= (now() - interval '2 days')::date
        """
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    for session_id, rider_id, pos, name, label, venue, started in cur.fetchall():
        key = f"result:{session_id}:{rider_id}"
        if _seen(cur, key):
            continue
        # Ironman's results were re-ingested two days late, after a crash in
        # the pipeline was fixed. That wrote NEW session rows, so every dedupe
        # key looked unseen, and phones lit up on Sunday night with "Jorge
        # Prado won 450 Moto 2" — a result everyone had known since Saturday.
        #
        # The window is on the RACE, not on the row: a podium is news while the
        # race is happening and a repair afterwards. Old ones are still marked,
        # so fixing an ingest can never queue up a burst for later either.
        fresh = started is not None and (now - started) <= _RESULT_ALERT_WINDOW
        tokens = _tokens_following(cur, [rider_id], 'results') if fresh else []
        if tokens:
            race = (label or "").replace("#", "").strip()
            verb = "won" if pos == 1 else f"finished P{pos} in"
            send_push(
                tokens,
                "🏁 Winner!" if pos == 1 else "🏁 Podium!",
                f"{name} {verb} {race} at {venue}.",
                {"rider_id": rider_id, "rider_name": name},
            )
        _mark(cur, key)


def _race_listing(blocks):
    """The TV listing for the race itself, not the show around it.

    The schedule called it "Gate Drop" in 2026 and calls it "Race" in 2027.
    Matching only the old name fell through to the first listing, which at the
    Salt Lake City finale is a Peacock-only pre-race show: the reminder would
    have left NBCSN out. The app picks its listing the same way (raceBroadcast).
    """
    blocks = blocks or []
    for b in blocks:
        label = (b.get("label") or "").strip().lower()
        if label == "race" or "gate drop" in label:
            return b
    return blocks[0] if blocks else None


def _gate_drop(cur):
    """~15-minute heads-up before a main race's gate drop (broadcast)."""
    cur.execute(
        """
        SELECT e.id, e.venue, s.abbrev, e.broadcast,
               EXTRACT(EPOCH FROM (e.start_time_utc - now())) / 60 AS mins
        FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series s ON s.id = se.series_id
        WHERE e.start_time_utc IS NOT NULL
          AND e.start_time_utc > now()
          AND e.start_time_utc <= now() + interval '20 minutes'
        """
    )
    for eid, venue, abbrev, broadcast, mins in cur.fetchall():
        key = f"gate:{eid}"
        if _seen(cur, key):
            continue
        providers = ""
        try:
            bc = json.loads(broadcast) if broadcast else None
            gd = _race_listing(bc)
            if gd and gd.get("providers"):
                providers = " · 📺 " + " · ".join(gd["providers"])
        except (TypeError, ValueError):
            pass
        send_push(
            _all_tokens(cur, 'gate'),
            "🟢 Race starting soon",
            f"{_SERIES_LONG.get(abbrev, abbrev)} {venue} — gate drop in "
            f"~{int(mins)} min{providers}",
            # Without a payload the app has nothing to route on and the tap
            # just lands on Standings. 'gate' opens Race Day, which is the
            # whole point of a gate-drop alert.
            {"type": "gate"},
        )
        _mark(cur, key)


def _championship(cur):
    """The points leader in a class changes (broadcast). Seeds silently first."""
    cur.execute(
        """
        SELECT st.season_id, st.class, st.rider_id, ri.full_name, s.abbrev
        FROM standings st
        JOIN seasons se ON se.id = st.season_id
        JOIN series s ON s.id = se.series_id
        JOIN riders ri ON ri.id = st.rider_id
        WHERE st.position = 1
        """
    )
    for season_id, cls, rider_id, name, abbrev in cur.fetchall():
        key = f"leader:{season_id}:{cls}"
        row = _seen(cur, key)
        if row is None:
            _mark(cur, key, str(rider_id))       # first time: seed, don't alert
            continue
        if row[0] == str(rider_id):
            continue                              # same leader, nothing to say
        send_push(
            _all_tokens(cur, 'leader'),
            "👑 New points leader",
            f"{name} now leads the {cls} {_SERIES_LONG.get(abbrev, abbrev)} "
            f"championship.",
            {"rider_id": rider_id, "rider_name": name},
        )
        _mark(cur, key, str(rider_id))


def _rider_news(cur):
    """Breaking news mentioning a rider someone follows (targeted)."""
    cur.execute(
        """
        SELECT DISTINCT (e #>> '{}')::int
        FROM push_tokens, jsonb_array_elements(rider_ids) e
        """
    )
    followed = [r[0] for r in cur.fetchall()]
    if not followed:
        return
    cur.execute("SELECT id, full_name FROM riders WHERE id = ANY(%s)", (followed,))
    names = {rid: full for rid, full in cur.fetchall()}
    cur.execute(
        """
        SELECT id, title, summary, url FROM news_articles
        WHERE COALESCE(published_at, fetched_at) >= now() - interval '24 hours'
        ORDER BY COALESCE(published_at, fetched_at) DESC
        LIMIT 40
        """
    )
    for aid, title, summary, url in cur.fetchall():
        key = f"news:{aid}"
        if _seen(cur, key):
            continue
        hay = f"{title or ''} {summary or ''}".lower()
        matched = [rid for rid, full in names.items()
                   if len(_last_name(full)) > 2 and _last_name(full).lower() in hay]
        if matched:
            tokens = _tokens_following(cur, matched, 'news')
            if tokens:
                # article_id opens the story INSIDE the app (newer builds);
                # url is the fallback for builds that only know how to hand
                # off to the browser. Both are ignored by anything older.
                # Deliberately NO rider_id here: builds already in the wild
                # route on rider_id alone, so adding it would silently start
                # sending live users to a rider page on every news tap.
                send_push(tokens, f"📰 {names[matched[0]]}",
                          title or "New story",
                          {"type": "news", "article_id": aid, "url": url})
        _mark(cur, key)


# --- one-off announcements ---------------------------------------------------
# A message to every phone, once, a set time before a race. The race is found by
# series and date rather than by id, so a rebuilt schedule row still matches,
# and the send time comes from the race's own start, so a moved start moves it.
_ANNOUNCEMENTS = (
    {
        "key": "announce:2027-season",
        "series": "SX",
        "date": datetime.date(2027, 1, 9),          # A1, Angel Stadium
        "lead": datetime.timedelta(hours=24),
        "title": "🏁 The 2027 season starts tomorrow",
        "body": "Supercross Round 1: {venue}, {city}, {when}. "
                "Find out more and follow along in the MXT app.",
    },
)
# A late send is fine for a while, but not so late that "tomorrow" stops being
# true: a server that was down at the time must not send it on race day.
_ANNOUNCE_GRACE = datetime.timedelta(hours=3)
# Expo down at the moment it is due: try again this soon, inside the grace.
_ANNOUNCE_RETRY_S = 60
_EASTERN = ZoneInfo("America/New_York")


def _announcement_race(cur, a):
    """(start_utc, venue, city) of the announcement's race, or None."""
    cur.execute(
        """
        SELECT e.start_time_utc, e.venue, e.city
        FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series s ON s.id = se.series_id
        WHERE s.abbrev = %s AND e.event_date = %s
          AND e.start_time_utc IS NOT NULL
        ORDER BY e.start_time_utc
        LIMIT 1
        """,
        (a["series"], a["date"]),
    )
    return cur.fetchone()


def _announcement_body(a, start, venue, city):
    t = start.astimezone(_EASTERN)
    when = f"{t:%A} {t.hour % 12 or 12}:{t:%M} {t:%p} ET"
    return a["body"].format(venue=venue, city=city, when=when)


def _announcements(now=None):
    """Send any announcement now due. Returns seconds until one next is, or None.

    Its own connection, opened after the triggers have committed, because the
    claim has to be committed BEFORE the send: a crash, a restart or the CI
    backup can then at worst lose the message, never send it twice to every
    phone. (The triggers mark after sending, inside one transaction, so a
    failure later in the pass would roll the mark back and resend.)
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    next_in = None
    with get_connection() as conn:
        with conn.cursor() as cur:
            for a in _ANNOUNCEMENTS:
                if _seen(cur, a["key"]):
                    continue
                race = _announcement_race(cur, a)
                if not race:
                    continue
                start, venue, city = race
                at = start - a["lead"]
                if now < at:
                    wait = (at - now).total_seconds()
                    next_in = wait if next_in is None else min(next_in, wait)
                    continue
                if now >= at + _ANNOUNCE_GRACE:
                    continue                      # too late to be true now
                cur.execute(
                    """
                    INSERT INTO push_sent (key, value, sent_at)
                    VALUES (%s, 'sending', now())
                    ON CONFLICT (key) DO NOTHING
                    RETURNING key
                    """,
                    (a["key"],),
                )
                if cur.fetchone() is None:
                    continue                      # another runner has it
                conn.commit()
                # Under the race start reminders toggle: anyone who turned
                # those off has said they don't want to hear about races.
                tokens = _all_tokens(cur, 'gate')
                sent = send_push(tokens, a["title"],
                                 _announcement_body(a, start, venue, city),
                                 {"type": "gate"})     # opens Race Day
                if tokens and not sent:
                    cur.execute("DELETE FROM push_sent WHERE key = %s", (a["key"],))
                    next_in = _ANNOUNCE_RETRY_S if next_in is None \
                        else min(next_in, _ANNOUNCE_RETRY_S)
                    log.warning("notify: %s did not go out; retrying", a["key"])
                else:
                    _mark(cur, a["key"], f"sent to {sent} of {len(tokens)}")
                    log.info("notify: %s sent to %s phones", a["key"], sent)
                conn.commit()
    return next_in


def notify_work():
    """Run every trigger once. Returns seconds until an announcement is due,
    or None, so the API's loop can wake for it instead of up to an hour late.

    Called every 60s by a background loop in the API (the always-warm Render
    process) and every 5 min by CI as a backup. A session-scoped advisory lock
    keeps overlapping runners from double-sending; it auto-releases when the
    connection closes. The 'heartbeat' ledger row records the last completed
    run so liveness is checkable from the DB.
    """
    log.info("notify: starting")
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(981234567)")
            if not cur.fetchone()[0]:
                log.info("notify: another runner holds the lock; skipping")
                return None
            _gate_drop(cur)
            _rider_results(cur)
            _championship(cur)
            _rider_news(cur)
            _mark(cur, "heartbeat")
    due_in = None
    try:
        due_in = _announcements()
    except Exception:
        log.exception("notify: announcements failed")
    log.info("notify: done")
    return due_in

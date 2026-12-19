"""Scheduler — runs the pipelines automatically.

Jobs:
  - schedule : weekly         (refresh the SX/MX/SMX calendar)
  - news     : every 20 min   (pull the latest headlines)
  - results  : every 3 min    (ingest results — but ONLY while an event is live)

"Live" is derived from each event's start_time_utc and an estimated 6-hour
window, so the results job does nothing the rest of the week.

Run it:
    python -m src.scheduler            # run forever (Ctrl+C to stop)
    python -m src.scheduler --once     # run every job once and exit (for testing)
"""

import argparse
import logging
import os
import subprocess
import sys

import requests

from .adapters.news_rss import NewsRSSAdapter
from .adapters.results_html import ResultsHTMLAdapter
from .adapters.schedule_smx import ScheduleSMXAdapter
from .db import get_connection
from .notify import notify_work
from .pipeline.run_results import resolve_missing_event_ids, select_events
from .pipeline import national_numbers, sync_entry_lists, watch_moves
from . import series_tables
from .standings import apply_official_standings, recompute_standings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("moto.scheduler")

# How long an event is considered "live" after its start time.
EVENT_WINDOW_HOURS = 6
# The calendar (dates, venues, TV times) is re-read when it is this old.
CALENDAR_EVERY_H = 20
# Pro Motocross runs a two-day program in 2026 — WMX Moto 1 on Friday, Moto 2
# on Saturday with the rest of the card — so an MX round is already under way
# the day before its gate drop. Without this the Friday sessions never ingest:
# the event still reads 'scheduled', and only 'live'/'final' events are picked
# up. Keep in step with _PROGRAM_LEAD_H in src/api/main.py.
MX_PROGRAM_LEAD_HOURS = 30


def update_event_statuses(conn) -> int:
    """Set each event's status from its start time. Returns the # now live."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE events e SET
                status = CASE
                    WHEN e.start_time_utc IS NULL THEN e.status
                    WHEN now() < e.start_time_utc - make_interval(hours => (
                        CASE WHEN s.abbrev = 'MX' THEN %s ELSE 0 END))
                        THEN 'scheduled'
                    WHEN now() <= e.start_time_utc + make_interval(hours => %s)
                        THEN 'live'
                    ELSE 'final'
                END,
                updated_at = now()
            FROM seasons se, series s
            WHERE e.season_id = se.id AND se.series_id = s.id
              AND e.start_time_utc IS NOT NULL
              -- A round that has been retired stays retired. /live marks an
              -- event final the moment its last race is done; without this the
              -- next tick would compute 'live' again from the clock window and
              -- put it straight back on the Next Race widget.
              AND e.status <> 'final'
            """,
            (MX_PROGRAM_LEAD_HOURS, EVENT_WINDOW_HOURS),
        )
        cur.execute("SELECT count(*) FROM events WHERE status = 'live'")
        return cur.fetchone()[0]


# --- leases -------------------------------------------------------------------
# The same job can be started by the server (src/heartbeat.py), by GitHub or by
# hand. One row per job says who has it, so two never ingest the same round at
# once, and when it last worked, so the audit can tell when nothing is running.
LEASE_MINUTES = 10


def runner_name():
    return ("server" if os.environ.get("RENDER")
            else "github" if os.environ.get("GITHUB_ACTIONS") else "local")


def _claim(job):
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO job_runs (job) VALUES (%s) ON CONFLICT DO NOTHING", (job,))
        cur.execute(
            """
            UPDATE job_runs SET started_at = now()
            WHERE job = %s AND (started_at IS NULL
                                OR started_at < now() - make_interval(mins => %s))
            RETURNING job
            """, (job, LEASE_MINUTES))
        return cur.fetchone() is not None


def _release(job, error=None):
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE job_runs SET started_at = NULL,
                last_ok    = CASE WHEN %s::text IS NULL THEN now() ELSE last_ok END,
                last_by    = CASE WHEN %s::text IS NULL THEN %s ELSE last_by END,
                last_error = %s
            WHERE job = %s
            """, (error, error, runner_name(), error, job))


def run_job(job, work):
    """Run `work` unless another runner already has this job."""
    if not _claim(job):
        log.info("%s: another runner has it; skipping", job)
        return False
    try:
        work()
    except BaseException as e:
        _release(job, f"{type(e).__name__}: {e}"[:300])
        raise
    _release(job)
    return True


def hours_since_ok(conn, job):
    """Hours since this job last worked, or None if it never has."""
    with conn.cursor() as cur:
        cur.execute("SELECT extract(epoch FROM now() - last_ok) / 3600 FROM job_runs "
                    "WHERE job = %s AND last_ok IS NOT NULL", (job,))
        row = cur.fetchone()
    return float(row[0]) if row else None


def warn(message):
    """A problem a person should see. On GitHub this also marks the run, which
    can be read from outside; a line in the log cannot."""
    log.warning(message)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning::{message}", flush=True)


# --- job work (raises on failure) -------------------------------------------
def schedule_work():
    log.info("schedule: starting")
    count = ScheduleSMXAdapter().run()
    log.info("schedule: done (%s events)", count)


def news_work():
    log.info("news: starting")
    count = NewsRSSAdapter().run()
    log.info("news: done (%s articles)", count)


def _catch_up_missed_rounds(conn):
    """Re-ingest recent rounds that finished but have no results.

    Ingest can fail during a race window for all sorts of reasons (results id
    never published, the site down, a deploy mid-race). Before this, a failure
    there was permanent: results_work only ever looked at LIVE events, so once
    the window closed nobody retried and the round stayed missing until a human
    noticed the standings were wrong. Spring Creek sat broken for two days that
    way, showing the wrong 250 championship leader to live App Store users.

    Cheap when there's nothing to do: one indexed query, and we only reach for
    the network if a round is genuinely missing.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.id FROM events e
            WHERE e.status = 'final'
              AND e.event_date >= current_date - 21
              AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.event_id = e.id)
            """
        )
        missed = {row[0] for row in cur.fetchall()}
        # Rounds with SOME results but not all. /live retires a round the
        # moment its last race ends, before that race's results are posted, so
        # a round ingested between motos was never revisited: Los Angeles sat
        # on Moto 1 alone for five days, and the final went a fortnight without
        # 450 Moto 2, the race that decided the title. Compare what the site
        # lists with what we stored, for anything that finished recently.
        cur.execute(
            """
            SELECT e.id, count(s.id) FILTER (WHERE s.type IN ('main', 'moto'))
            FROM events e LEFT JOIN sessions s ON s.event_id = e.id
            WHERE e.status = 'final' AND e.event_date >= current_date - 3
            GROUP BY e.id
            """
        )
        recent = {eid: n for eid, n in cur.fetchall() if eid not in missed}
    if recent:
        adapter = ResultsHTMLAdapter()
        for ev in select_events(conn, target_status="final"):
            stored = recent.get(ev["event_id"])
            if stored is None:
                continue
            try:
                listed = sum(1 for r in adapter.list_points_races(ev["smx_id"])
                             if r[3] in ("main", "moto"))
            except Exception:
                log.exception("results: could not list races for event %s",
                              ev["event_id"])
                continue
            if listed > stored:
                log.warning("results: event %s has %s of %s points races — "
                            "catching up", ev["event_id"], stored, listed)
                missed.add(ev["event_id"])
    if not missed:
        return

    log.warning("results: %s recent final round(s) are missing results — catching up",
                len(missed))
    # A round with no results id can only be recovered while it's still the
    # current event on the results homepage; one that already has an id can be
    # retried at any time.
    resolve_missing_event_ids(conn)
    events = [e for e in select_events(conn, target_status="final")
              if e["event_id"] in missed]
    if not events:
        log.warning("results: catch-up found no usable results id yet; "
                    "will retry next run")
        return

    adapter = ResultsHTMLAdapter()
    season_ids = set()
    for ev in events:
        try:
            adapter.ingest_event(conn, ev)
            season_ids.add(ev["season_id"])
        except Exception:
            log.exception("results: catch-up failed for event %s", ev["event_id"])
    for sid in season_ids:
        recompute_standings(conn, season_id=sid)
    _overlay_official(conn)
    log.info("results: caught up %s missed round(s)", len(events))


def _overlay_official(conn) -> None:
    """Correct our computed points with the series' published ones.

    Best-effort by design: standings that are a penalty out beat standings that
    failed to load, so a bad response here must never fail the ingest.
    """
    try:
        rep = apply_official_standings(conn)
        if rep.get("missing_ids"):
            log.warning("standings: no official tables found yet for %s "
                        "(src/series_tables.py looks hourly); computed "
                        "standings stand until then", rep["missing_ids"])
        log.info("standings: official overlay anchored on event %s, %s row(s) corrected",
                 rep.get("anchor"), rep.get("applied"))
        for name, detail in (rep.get("championships") or {}).items():
            if detail == "unavailable":
                log.warning("standings: %s unavailable from the provider", name)
            elif detail.get("unmatched"):
                log.info("standings: %s had %s rider(s) we could not match",
                         name, detail["unmatched"])
    except Exception:
        log.exception("standings: official overlay failed; keeping computed figures")


def _discover_tables() -> list:
    """A new season's championship tables, which the provider numbers afresh
    every year (src/series_tables.py). Its own connection: discovery commits,
    and the results connection may be holding a round mid-ingest. Nothing is
    fetched unless a stage that has started is missing a table."""
    try:
        with get_connection() as conn:
            return series_tables.refresh(conn)
    except Exception:
        log.exception("standings: table discovery failed; will retry")
        return []


def results_work():
    found = _discover_tables()
    with get_connection() as conn:
        live = update_event_statuses(conn)
        if not live:
            # No race on right now — but a previous round may have silently
            # failed to ingest, so check before going back to sleep.
            _catch_up_missed_rounds(conn)
            # And read the entry lists for any round in the next ten days: the
            # first official word on who is riding what this season. Nothing
            # to do (one query) when no round is that close.
            try:
                n = sync_entry_lists.sync(conn)
                if n:
                    log.info("entries: %s rider-season row(s) from entry lists", n)
            except Exception:
                log.exception("entries: entry-list sync failed; will retry next run")
            # A championship table found this run: check the standings against
            # it now rather than waiting for the next round.
            if found:
                _overlay_official(conn)
            # And the news: signings two outlets agree on go in; anything less
            # waits for a person. Database only, so cheap every hour.
            try:
                applied, _ = watch_moves.scan(conn)
                if applied:
                    log.info("moves: %s announced move(s) applied", len(applied))
            except Exception:
                conn.rollback()
                log.exception("moves: news scan failed; will retry next run")
            # After the signings, which create season rows with no number.
            try:
                todo, _ = national_numbers.apply(conn)
                if todo:
                    log.info("numbers: %s rider(s) put on the AMA's number", len(todo))
            except Exception:
                conn.rollback()
                log.exception("numbers: could not apply the AMA's list; will retry next run")
            # On its own, so a failed scan cannot hide it, and loud: it never
            # fired once in its first two days and nothing said so.
            try:
                n = watch_moves.alert_stuck(conn)
                if n:
                    log.info("moves: phone told about %s stuck move(s)", n)
            except Exception as e:
                conn.rollback()
                warn(f"moves: could not send the stuck-move alert ({type(e).__name__})")
            # The calendar once a day: TV times post late (no 2027 round had
            # any on 11-30). By time since it last worked, not by the clock:
            # "in the 06:00 hour" hit five days out of thirty.
            hours = hours_since_ok(conn, "schedule")
            if hours is None or hours >= CALENDAR_EVERY_H:
                try:
                    run_job("schedule", schedule_work)
                except Exception:
                    log.exception("schedule: daily refresh failed; will retry next run")
            return
        events = select_events(conn, target_status="live")
        if not events:
            # Race morning: the event is live but its results link wasn't on
            # the schedule page when we last scraped. Refresh and retry once.
            log.info("results: %s live event(s) without a results id — "
                     "refreshing schedule", live)
            ScheduleSMXAdapter().run()
            events = select_events(conn, target_status="live")
        if not events:
            # The schedule page frequently NEVER publishes the results link, so
            # the refresh above is a dead end (that's how RedBud, Denver,
            # Southwick and Spring Creek all silently failed to ingest).
            # Recover the id straight from the results homepage instead.
            if resolve_missing_event_ids(conn):
                events = select_events(conn, target_status="live")
        if not events:
            log.warning("results: still no results id for the live event(s) — "
                        "this round will NOT ingest")
            return
        log.info("results: ingesting %s live event(s)", len(events))
        adapter = ResultsHTMLAdapter()
        season_ids = set()
        for ev in events:
            adapter.ingest_event(conn, ev)
            season_ids.add(ev["season_id"])
        for sid in season_ids:
            recompute_standings(conn, season_id=sid)
        _overlay_official(conn)
        log.info("results: done")


def audit_work():
    """The production checks, from the server, on time. GitHub's own audit job
    runs a few times a day and watches this one from outside."""
    proc = subprocess.run([sys.executable, "scripts/audit.py"], capture_output=True, text=True)
    print(proc.stdout, flush=True)
    failed = [ln for ln in proc.stdout.splitlines() if ln.startswith(("FAIL", "        - "))]
    if proc.returncode == 0:
        return
    message = "\n".join(failed)[:1100] or "The audit itself failed to run."
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    with get_connection() as conn, conn.cursor() as cur:
        # Told once, then every six hours while it stays failed.
        cur.execute("SELECT alerted_at IS NULL OR alerted_at < now() - interval '6 hours' "
                    "OR last_error IS NULL FROM job_runs WHERE job = 'audit'")
        row = cur.fetchone()
        if topic and (row is None or row[0]):
            try:
                requests.post(f"https://ntfy.sh/{topic}", data=message.encode(), timeout=20,
                              headers={"Title": "MXT data check failed", "Priority": "high",
                                       "Tags": "warning"}).raise_for_status()
                cur.execute("UPDATE job_runs SET alerted_at = now() WHERE job = 'audit'")
            except requests.RequestException as e:       # its text holds the topic
                warn(f"audit: could not reach the phone ({type(e).__name__})")
    raise RuntimeError(message.splitlines()[0])


# --- scheduler wrappers (catch + log so one bad run doesn't kill the loop) ---
def job_schedule():
    try:
        schedule_work()
    except Exception:
        log.exception("schedule: failed")


def job_news():
    try:
        news_work()
    except Exception:
        log.exception("news: failed")


def job_results():
    try:
        results_work()
    except Exception:
        log.exception("results: failed")


def job_notify():
    try:
        notify_work()
    except Exception:
        log.exception("notify: failed")


def run_once():
    """Run every job a single time (for testing)."""
    job_schedule()
    job_news()
    job_results()
    job_notify()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--once", action="store_true", help="run each job once and exit"
    )
    ap.add_argument(
        "--job", choices=["schedule", "news", "results", "notify", "audit"],
        help="run a single job once and exit (used by scheduled CI jobs)",
    )
    args = ap.parse_args()

    if args.job:
        # One job and exit: let exceptions propagate so a broken run shows red.
        if args.job == "notify":
            notify_work()          # has its own lock
            return
        run_job(args.job, {"schedule": schedule_work, "news": news_work,
                           "results": results_work, "audit": audit_work}[args.job])
        return

    if args.once:
        run_once()
        return

    # Only for running the whole thing on a laptop: the server does not need it.
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(job_schedule, CronTrigger(day_of_week="mon", hour=6),
                      id="schedule", name="weekly schedule refresh")
    scheduler.add_job(job_news, IntervalTrigger(minutes=20),
                      id="news", name="news every 20 min")
    scheduler.add_job(job_results, IntervalTrigger(minutes=3),
                      id="results", name="results every 3 min (live only)")
    scheduler.add_job(job_notify, IntervalTrigger(minutes=5),
                      id="notify", name="push notifications every 5 min")

    log.info("Scheduler started. Jobs: schedule (weekly), news (20m), "
             "results (3m, live only), notify (5m). Ctrl+C to stop.")
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("Scheduler stopped.")


if __name__ == "__main__":
    main()

"""Assert what must be TRUE of production, not what a function returns.

Every bug that has cost this app a race weekend passed the unit suite. None of
them were logic errors - the logic was fine, and tested. They were data errors:

    Ironman ingested zero results         a crash on a path only new data reaches
    Combined Qualifying showed July       a cache key naming a class, not a session
    A half-scored Overall pinned forever  a cache with no completeness gate
    "Will Canaguier Iii" in five places   a presentation change that never migrated
    SMX standings blank                   an official table fetched and discarded
    SMX showed the seeding (820 vs 92)    the right site, the wrong official table
    "Can't reach MXT" on the home screen  an endpoint too slow for a widget

A pure function cannot see any of that. These checks look at what the app is
actually serving right now, and each is named after the bug that motivated it,
so the suite grows by exactly one check every time something gets past us.

    python scripts/audit.py            # against production
    python scripts/audit.py --db-only  # skip the HTTP checks

Exit code is the number of failing invariants, so cron and CI can gate on it.
"""

import argparse
import datetime
import os
import pathlib
import re
import sys
import time

import psycopg
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from src.names import titlecase_name                    # noqa: E402
from src.config import get_database_url  # noqa: E402
from src.api.main import (                               # noqa: E402
    _name_key, _overall_block_is_settled, _team_key)
from src import series_tables                            # noqa: E402
from src.pipeline import national_numbers                # noqa: E402

API = os.environ.get("MXT_API", "https://moto-tracker-api.onrender.com")
UA = {"User-Agent": "MotoTracker-audit/1.0"}

_checks = []


def check(name, motive):
    """Register one invariant. `motive` is the bug it exists because of."""
    def wrap(fn):
        _checks.append((name, motive, fn))
        return fn
    return wrap


# --- what the database must hold --------------------------------------------
@check("recent final rounds have results", "Ironman ingested zero results")
def _results_exist(cur, _http):
    cur.execute(
        """
        SELECT e.venue, e.event_date,
               (SELECT count(*) FROM results r JOIN sessions s ON s.id = r.session_id
                WHERE s.event_id = e.id) AS n
        FROM events e
        WHERE e.status = 'final'
          AND e.event_date >= (now() - interval '30 days')::date
        ORDER BY e.event_date DESC
        """)
    return [f"{v} ({d}) has no results" for v, d, n in cur.fetchall() if n == 0]


@check("stored rider names match the current rules",
       "Will Canaguier Iii survived in five separate places")
def _rider_names(cur, _http):
    cur.execute("SELECT full_name FROM riders WHERE full_name IS NOT NULL")
    return [f"{n} would render as {titlecase_name(n.upper())}"
            for (n,) in cur.fetchall() if titlecase_name(n.upper()) != n]


@check("cached names match the current rules",
       "the scrape cache kept an old spelling long after the fix shipped")
def _cached_names(cur, _http):
    cur.execute("SELECT cache_key, payload::text FROM scraped_session_cache "
                "WHERE cache_key LIKE 'view_%' OR cache_key LIKE 'entries:%'")
    bad = []
    for key, txt in cur.fetchall():
        for name in sorted(set(re.findall(r'"(?:name|full_name)": "([^"]+)"', txt))):
            if titlecase_name(name.upper()) != name:
                bad.append(f"{key}: {name}")
    return bad


@check("every cached Overall is a finished one",
       "a board scraped between the motos was pinned forever")
def _overalls_settled(cur, _http):
    cur.execute("SELECT cache_key, payload FROM scraped_session_cache "
                "WHERE cache_key LIKE 'overall:%'")
    bad = []
    for key, payload in cur.fetchall():
        for b in payload or []:
            if not _overall_block_is_settled(b):
                bad.append(f"{key}: {b.get('label')} is part-scored")
    return bad


@check("no cache key names a class instead of a session",
       "Combined Qualifying served Southwick's board at every round after it")
def _cache_keys(cur, _http):
    cur.execute(
        "SELECT cache_key FROM scraped_session_cache "
        "WHERE cache_key LIKE 'view_combined_round_ranking:%' "
        "AND cache_key NOT LIKE 'view_combined_round_ranking:%:%:%'")
    return [f"{k} is keyed by class id alone" for (k,) in cur.fetchall()]


@check("no finished round is still offered as the next one",
       "Gate drop any moment, five hours after the gate dropped")
def _next_race_sane(cur, _http):
    cur.execute(
        """
        SELECT venue, start_time_utc FROM events
        WHERE status <> 'final' AND start_time_utc IS NOT NULL
          AND start_time_utc < now() - interval '6 hours'
        """)
    return [f"{v} started {t:%m-%d %H:%M} and is still not final"
            for v, t in cur.fetchall()]


def _found_tables(cur):
    cur.execute("SELECT payload FROM scraped_session_cache WHERE cache_key = %s",
                (series_tables.CACHE_KEY,))
    row = cur.fetchone()
    return (row[0] if row else None) or {}


def _settled_stages(cur, year):
    """The stages of `year` with a round final two days ago — 'SX', 'MX',
    'SMX', and 'WMX' once WMX has raced. The provider may post a season's
    tables on race night and discovery looks hourly; before this, a missing
    table is expected, not a fault."""
    cur.execute(
        """
        SELECT DISTINCT s.abbrev FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE se.year = %s AND e.status = 'final'
          AND e.event_date <= current_date - 2
        """, (year,))
    out = {r[0] for r in cur.fetchall()}
    cur.execute(
        """
        SELECT 1 FROM sessions sess
        JOIN events  e  ON e.id  = sess.event_id
        JOIN seasons se ON se.id = e.season_id
        WHERE se.year = %s AND sess.class = 'WMX' AND e.status = 'final'
          AND e.event_date <= current_date - 2
        LIMIT 1
        """, (year,))
    if cur.fetchone():
        out.add("WMX")
    return out


@check("this season's official tables have been found",
       "2026's table ids, used unchecked in 2027, would have painted last "
       "season's final points onto this season's riders; then every new "
       "season needed its ids typed in by hand")
def _season_ids_known(cur, _http):
    year = datetime.date.today().year
    found = _found_tables(cur)
    started = _settled_stages(cur, year)
    have = series_tables.tables(year, found)
    bad = [f"no {year} {k} table found yet (src/series_tables.py looks hourly; "
           "check the provider's headings)"
           for k in series_tables.needed(started) if k not in have]
    for c in found.get("conflicts") or []:
        bad.append(f"two tables claim {c['year']} {c['key']}: ids {c['ids']}")
    # Where a person checked the ids by hand, discovery must agree with them,
    # or the classifier is filing tables under the wrong championship.
    for y, seeded in series_tables.SEED.items():
        disc = ((found.get("tables") or {}).get(str(y)) or {})
        for k, i in disc.items():
            if k in seeded and int(i) != seeded[k]:
                bad.append(f"discovery filed id {i} as {y} {k}; it is {seeded[k]}")
    return bad


@check("every finished round's date matches the timing site",
       "on 10-05 the weekly schedule run wrote 2027's dates and venues over "
       "every 2026 Supercross and Motocross round")
def _rounds_match_site(cur, http):
    if not http:
        return []
    page = requests.get("https://results.supermotocross.com/events/",
                        headers=UA, timeout=30)
    page.raise_for_status()
    listed = {}   # results-site event id -> date
    for tr in BeautifulSoup(page.text, "html.parser").find_all("tr"):
        a = tr.find("a", href=re.compile(r"view_event"))
        tds = tr.find_all("td")
        m = a and re.search(r"id=(\d+)", a["href"])
        if not m or len(tds) < 2:
            continue
        try:
            listed[m.group(1)] = datetime.datetime.strptime(
                tds[-1].get_text(strip=True), "%b %d, %Y").date()
        except ValueError:
            continue
    cur.execute(
        """
        SELECT venue, event_date, source_url FROM events
        WHERE status = 'final' AND source_url LIKE '%%view_event%%'
        """)
    bad = []
    for venue, when, url in cur.fetchall():
        m = re.search(r"[?&]id=(\d+)", url or "")
        site = listed.get(m.group(1)) if m else None
        if site and site != when:
            bad.append(f"{venue}: we have {when}, the timing site has {site}")
    return bad


@check("every finished round has every points race the site lists",
       "the final went twelve days without 450 Moto 2, the race that decided "
       "the title, and LA five days without either Moto 2")
def _rounds_complete(cur, http):
    if not http:
        return []
    # Counted here rather than through the ingest adapter: that pulls in
    # RapidFuzz, and this job runs on the slim API requirements. Same rule as
    # list_points_races: the scoring classes, mains and motos.
    from src.sessions import classify
    cur.execute(
        """
        SELECT e.id, e.venue, e.source_url,
               count(s.id) FILTER (WHERE s.type IN ('main', 'moto'))
        FROM events e LEFT JOIN sessions s ON s.event_id = e.id
        WHERE e.status = 'final' AND e.event_date >= current_date - 21
          AND e.source_url LIKE '%%view_event%%'
        GROUP BY e.id, e.venue, e.source_url
        """)
    bad = []
    for eid, venue, url, stored in cur.fetchall():
        m = re.search(r"[?&]id=(\d+)", url or "")
        if not m:
            continue
        page = requests.get("https://results.supermotocross.com/results/"
                            f"?p=view_event&id={m.group(1)}", headers=UA,
                            timeout=30)
        page.raise_for_status()
        listed = set()
        for a in BeautifulSoup(page.text, "html.parser").find_all("a", href=True):
            rid = re.search(r"view_race_result&(?:amp;)?id=(\d+)", a["href"])
            if not rid or "export=pdf" in a["href"]:
                continue
            cls, typ = classify(a.get_text(" ", strip=True))
            if cls in ("450", "250", "WMX") and typ in ("main", "moto"):
                listed.add(rid.group(1))
        if len(listed) > stored:
            bad.append(f"{venue} (event {eid}): {stored} of {len(listed)} "
                       "points races stored")
    return bad


@check("a championship the series publishes has rows",
       "the SMX tab read No standings yet while the official table existed")
def _standings_present(cur, _http):
    cur.execute(
        """
        SELECT s.abbrev, se.year, count(st.id)
        FROM series s
        JOIN seasons se ON se.series_id = s.id AND se.year = %s
        LEFT JOIN standings st ON st.season_id = se.id
        GROUP BY 1, 2
        """, (datetime.date.today().year,))
    return [f"{a} {y} has no standings at all"
            for a, y, n in cur.fetchall() if n == 0]


# --- what the API must serve ------------------------------------------------
@check("the widget endpoint answers fast enough for a widget",
       "the home screen read Can't reach MXT after the race")
def _widget_fast(_cur, http):
    if not http:
        return []
    t0 = time.time()
    try:
        r = requests.get(API + "/widget/standings", headers=UA, timeout=30)
    except Exception as e:
        return ["request failed: " + type(e).__name__]
    ms = int((time.time() - t0) * 1000)
    if r.status_code != 200:
        return ["HTTP " + str(r.status_code)]
    # A widget that does not get an answer quickly renders its failure state
    # and sits on it until the next timeline reload, which may be an hour.
    return [f"took {ms} ms"] if ms > 5000 else []


@check("the widget payload has the keys the widget decodes",
       "the client draws what the server sends; a rename is a blank widget")
def _widget_shape(_cur, http):
    if not http:
        return []
    try:
        d = requests.get(API + "/widget/standings", headers=UA, timeout=30).json()
    except Exception as e:
        return ["request failed: " + type(e).__name__]
    missing = [k for k in ("live", "series_long", "classes") if k not in d]
    cls = (d.get("classes") or [{}])[0]
    missing += ["classes[0]." + k for k in ("class", "top5") if k not in cls]
    if not d.get("live"):
        missing += [k for k in ("next_gate_utc", "next_venue", "next_start_et")
                    if k not in d]
    return ["missing " + k for k in missing]


@check("the newest final round serves a full results page",
       "the round that decided the title had an empty page")
def _event_page(cur, http):
    cur.execute("SELECT id, venue FROM events WHERE status = 'final' "
                "ORDER BY event_date DESC LIMIT 1")
    row = cur.fetchone()
    if not row or not http:
        return []
    eid, venue = row
    try:
        d = requests.get(f"{API}/events/{eid}", headers=UA, timeout=90).json()
    except Exception as e:
        return ["request failed: " + type(e).__name__]
    ev = d.get("event") or {}
    want = {"sessions": d.get("sessions"), "results": d.get("results"),
            "Overall": ev.get("overall"), "qualifying": ev.get("qualifying")}
    return [f"{venue}: no {k}" for k, v in want.items() if not v]


@check("SMX standings are the playoff table the series publishes",
       "the SMX tab showed the playoff SEEDING (Lawrence 820) while Prado "
       "led the championship on 92")
def _smx_is_the_playoffs(_cur, http):
    # Checked against supermotocross.com's own page, not the provider table
    # the API reads — two official surfaces agreeing is the point.
    today = datetime.date.today()
    if not series_tables.smx_playoff_ids(today.year, _found_tables(_cur)):
        # Once a playoff round is two days final, no tables means the SMX tab
        # has quietly gone back to serving the seeding. Before that (it was
        # "from September" — a week of alarms before the first playoff
        # round) it is just early. _season_ids_known names what is missing.
        return ([f"no {today.year} SMX playoff tables found (src/series_tables.py)"]
                if "SMX" in _settled_stages(_cur, today.year) else [])
    if not http:
        return []
    bad = []
    for cls in ("450", "250"):
        try:
            page = requests.get(
                f"https://www.supermotocross.com/results/standings/smx/{cls}/",
                headers=UA, timeout=30)
            page.raise_for_status()
            served = requests.get(API + "/standings",
                                  params={"series": "SMX", "class": cls},
                                  headers=UA, timeout=90)
            served.raise_for_status()
        except Exception as e:
            bad.append(f"{cls}: request failed: {type(e).__name__}")
            continue
        site = {}
        for tr in BeautifulSoup(page.text, "html.parser").select(
                "table.smx-results-table tr"):
            pos, name, pts = (tr.select_one(".smx-col-pos"),
                              tr.select_one(".smx-rider-name"),
                              tr.select_one(".smx-col-points"))
            if pos and name and pts:
                site[_name_key(name.get_text())] = (
                    pos.get_text(strip=True), pts.get_text(strip=True),
                    name.get_text(strip=True))
        if not site:
            bad.append(f"{cls}: no table on supermotocross.com")
            continue
        ours = {_name_key(r["full_name"]): (str(r["position"]), str(r["points"]),
                                            r["full_name"])
                for r in served.json()}
        for k in sorted(site.keys() | ours.keys()):
            s, o = site.get(k), ours.get(k)
            if s and o and s[:2] == o[:2]:
                continue
            if not o:
                bad.append(f"{cls} {s[2]}: site P{s[0]} {s[1]} pts, we omit them")
            elif not s:
                bad.append(f"{cls} {o[2]}: we serve P{o[0]} {o[1]} pts, "
                           "the site doesn't list them")
            else:
                bad.append(f"{cls} {s[2]}: site P{s[0]} {s[1]} pts, "
                           f"we serve P{o[0]} {o[1]} pts")
    return bad


@check("SX and MX standings match the official tables: points, wins, podiums, bikes",
       "every MX championship counted MOTO wins (Hunter Lawrence 12 in "
       "an 11-round season, official 6), and 2026 tables showed 2027 bikes")
def _standings_match_official(cur, http):
    from src.adapters.official_standings import fetch_standings, match_key
    year = datetime.date.today().year
    champs = series_tables.championships(year, _found_tables(cur))
    if not http or not champs:
        return []          # missing tables are _season_ids_known's failure
    cur.execute("SELECT e.source_url FROM events e JOIN seasons se "
                "ON se.id = e.season_id WHERE se.year = %s AND e.status = 'final' "
                "AND e.source_url LIKE '%%view_event%%' "
                "ORDER BY e.event_date DESC LIMIT 1", (year,))
    row = cur.fetchone()
    m = row and re.search(r"[?&]id=(\d+)", row[0] or "")
    if not m:
        return []          # nothing raced yet this season
    served = {}
    bad = []
    for abbrev, cls, sid in champs:
        if abbrev == "SMX":
            continue       # the playoffs have their own check above
        if abbrev not in served:
            served[abbrev] = requests.get(
                API + "/standings", params={"series": abbrev, "year": year},
                headers=UA, timeout=90).json()
        ours = {match_key(r["full_name"]): r
                for r in served[abbrev] if r["class"] == cls}
        site = fetch_standings(sid, m.group(1), season=year)
        if not site:
            bad.append(f"{abbrev} {cls}: official table unavailable")
            continue
        for s in site:
            o = ours.get(match_key(s["rider"]))
            want = (s["points"], s["wins"], s["podiums"])
            if o is None:
                if s["wins"] or s["podiums"] or (s["position"] or 99) <= 10:
                    bad.append(f"{abbrev} {cls} {s['rider']}: official "
                               f"{want[0]} pts {want[1]}W {want[2]}P, we omit them")
                continue
            got = (o["points"], o["wins"], o["podiums"])
            if s["wins"] is None:
                want, got = want[:1], got[:1]
            if want != got:
                bad.append(f"{abbrev} {cls} {s['rider']}: official {want}, "
                           f"we serve {got} (pts, W, P)")
            if s.get("bike") and o.get("manufacturer") != s["bike"]:
                bad.append(f"{abbrev} {cls} {s['rider']}: official bike "
                           f"{s['bike']}, we show {o.get('manufacturer')}")
    return bad


@check("a rider who left his team is not served under it",
       "Chase Sexton left Kawasaki on 10-23 and his page still said Monster "
       "Energy Kawasaki ten days later")
def _left_team_not_served(cur, http):
    if not http:
        return []
    cur.execute("SELECT id, full_name, left_team FROM riders WHERE left_team IS NOT NULL")
    bad = []
    for rid, name, left in cur.fetchall():
        # Past the response cache: a page read just before --left is no failure.
        d = requests.get(f"{API}/riders/{rid}", params={"audit": int(time.time())},
                         headers=UA, timeout=60).json()["rider"]
        served = _team_key(d.get("team"))
        # "in": the same team respelled ("... Kawasaki Racing") is still that team.
        if _team_key(left) in served if served else d.get("left_team") != left:
            bad.append(f"{name}: left {left}, served team={d.get('team')!r} "
                       f"left_team={d.get('left_team')!r}")
    return bad


@check("every rider on a class table is under his make on the Makes view",
       "a make spelled two ways ('GASGAS', 'GasGas') or missing from the "
       "series' table would drop its riders from the view without a sound")
def _makes_list_every_rider(_cur, http):
    if not http:
        return []
    classes = {"SX": ("450", "250 East", "250 West"), "MX": ("450", "250", "WMX"),
               "SMX": ("450", "250")}
    bad = []
    for ser, clss in classes.items():
        makes = requests.get(f"{API}/standings/manufacturers", params={"series": ser},
                             headers=UA, timeout=90).json()
        placed = {(r["class"], r["rider_id"]) for sec in makes for m in sec["rows"]
                  for r in m.get("riders") or []}
        for cls in clss:
            rows = requests.get(f"{API}/standings", params={"series": ser, "class": cls},
                                headers=UA, timeout=90)
            if rows.status_code != 200:
                continue          # a table the site can't give us: its own checks say so
            for r in rows.json():
                if r.get("manufacturer") and (cls, r["rider_id"]) not in placed:
                    bad.append(f"{ser} {cls} P{r['position']} {r['full_name']} "
                               f"({r['manufacturer']}) is under no make")
    return bad[:15]


_MAKE_WORDS = re.compile(r"yamaha|honda|ktm|kawasaki|suzuki|husqvarna|gas ?gas|ducati|"
                         r"triumph|beta|racing|factory|team")


@check("next season's riders on one team are on one make",
       "BarX and AEO moved to Husqvarna for 2027, and Lux Turner and Carson "
       "Mumford were still listed on the 2026 bikes after the team news")
def _one_make_per_team(cur, _http):
    # Announced deals only: once riders race, privateer programmes ("The
    # McGinley Clinic Privateer Support Program") rightly carry five makes.
    cur.execute(
        """
        SELECT r.full_name, rs.team, rs.manufacturer FROM rider_seasons rs
        JOIN riders r ON r.id = rs.rider_id
        WHERE rs.year = (SELECT max(year) FROM rider_seasons) AND rs.source = 'news'
          AND rs.team IS NOT NULL AND rs.manufacturer IS NOT NULL
        """)
    teams = {}
    for name, team, make in cur.fetchall():
        key = re.sub(r"[^a-z]", "", _MAKE_WORDS.sub("", team.lower()))
        if key:
            teams.setdefault(key, {}).setdefault(make, []).append(name)
    return ["; ".join(f"{m}: {', '.join(sorted(n))}" for m, n in sorted(makes.items()))
            for makes in teams.values() if len(makes) > 1]


@check("every rider is on the AMA's number for the newest season",
       "the 2027 list came out on 09-29 and 67 riders still showed their 2026 "
       "number on 12-19")
def _national_numbers(cur, _http):
    season, todo, unmatched = national_numbers.check(cur)
    return ([f"{name} should be #{number} for {season}" for _id, name, number, _row in todo]
            + [f"on the list but not one rider here: {u}" for u in unmatched])


@check("the pipelines are running on time",
       "GitHub ran the 'hourly' jobs two to four times a day for a month, and "
       "the daily calendar refresh about once a week, and nothing noticed")
def _jobs_on_time(cur, _http):
    limits = {"news": 3, "results": 3, "schedule": 30}
    cur.execute("SELECT job, extract(epoch FROM now() - last_ok) / 3600 FROM job_runs")
    hours = {j: h for j, h in cur.fetchall()}
    return [f"{j} last worked " + (f"{float(hours[j]):.1f} h ago" if hours.get(j) is not None
                                   else "never") + f" (limit {lim} h)"
            for j, lim in limits.items() if hours.get(j) is None or hours[j] > lim]


@check("a round two days out has its TV times",
       "on 11-30 no 2027 round had any yet, and the calendar refreshed weekly: "
       "times posted after Jan 4 would have reached the app after A1")
def _tv_times(cur, _http):
    cur.execute(
        """
        SELECT venue, event_date FROM events
        WHERE status <> 'final' AND broadcast IS NULL
          AND event_date BETWEEN current_date AND current_date + 2
        """)
    return [f"{v} on {d:%m-%d} has no TV times yet (the calendar refreshes daily at 06 UTC)"
            for v, d in cur.fetchall()]


@check("a season's first round has its entry list two days out",
       "the entry list is the first official word on next season's teams and "
       "classes, and nothing said when the sync found none")
def _first_entry_list(cur, _http):
    cur.execute(
        """
        SELECT s.abbrev, se.year, e.venue, e.event_date FROM events e
        JOIN seasons se ON se.id = e.season_id
        JOIN series  s  ON s.id  = se.series_id
        WHERE e.status <> 'final'
          AND e.event_date BETWEEN current_date AND current_date + 2
          AND NOT EXISTS (SELECT 1 FROM rider_entries re
                          WHERE re.year = se.year AND re.series = s.abbrev)
        """)
    return [f"no {y} {a} entries recorded before {v} on {d:%m-%d} "
            "(src/pipeline/sync_entry_lists.py runs hourly in pulse)"
            for a, y, v, d in cur.fetchall()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-only", action="store_true", help="skip HTTP checks")
    args = ap.parse_args()
    http = not args.db_only

    failures = 0
    with psycopg.connect(get_database_url()) as conn:
        with conn.cursor() as cur:
            for name, motive, fn in _checks:
                try:
                    bad = fn(cur, http)
                except Exception as e:          # a check that breaks is a failure
                    bad = [f"the check itself raised {type(e).__name__}: {e}"]
                if bad:
                    failures += 1
                    print("FAIL  " + name)
                    print("      (exists because: " + motive + ")")
                    for b in bad[:6]:
                        print("        - " + str(b))
                    if len(bad) > 6:
                        print(f"        ... and {len(bad) - 6} more")
                else:
                    print("ok    " + name)
    print(f"\n{len(_checks) - failures}/{len(_checks)} invariants hold.")
    return failures


if __name__ == "__main__":
    sys.exit(main())

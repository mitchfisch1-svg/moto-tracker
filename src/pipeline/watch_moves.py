"""Rider moves, from the news MXT already collects. Run daily.

Between seasons riders sign with new teams, step up classes, part ways and
retire. The official entry lists only arrive a few days before each round, so
until January the first word is an announcement, and the eight outlets in
`sources` carry them within hours (Hampshire to TLD Red Bull Ducati was in
four of them the day it was announced).

Every headline from the last WINDOW_DAYS days is checked for a rider we know:

    rumour    "RUMOUR:", "expected", "linked", a question mark: never applied
    signing   signs / joins / inks / re-signs / extends, AND names a team we
              recognise: applied as source 'news' once two or more outlets
              report it (src/rider_seasons.py: entry lists and results still
              outrank it)
    class     a step up to the 450 class ("moves up to 450SX", "450
              Supercross debut") with no team change to sign for: the class
              is applied once two or more outlets report it. Deegan raced
              250SX in 2026 and 450 outdoors; a headline saying he moves up
              had no signing verb and no new team, so it was never seen.
    pending   everything else that mentions a move (a departure, a team we do
              not recognise, a single outlet): waits for a person
    known     a signing for a rider who already has that season's team (from
              a person, an entry list or results): left alone

Nothing unconfirmed ever reaches the app. Each decision is kept in
rider_move_candidates, so the pending ones can be reviewed:

    python -m src.pipeline.watch_moves            # scan and apply
    python -m src.pipeline.watch_moves --dry-run  # show what it would do
    python -m src.pipeline.watch_moves --pending  # what is waiting for a person
    python -m src.pipeline.watch_moves --reviewed 12 40   # dealt with
    python -m src.pipeline.watch_moves --ignore 63        # not a move
    python -m src.pipeline.watch_moves --left 96 --on 2026-10-23 --source URL
                                                          # left his team, no new one
"""

import argparse
import datetime
import logging
import os
import re
import sys
from collections import defaultdict

import requests

from ..adapters.results_html import manufacturer_from_team
from ..db import get_connection
from ..names import fold
from .. import rider_seasons

log = logging.getLogger("moto.moves")

WINDOW_DAYS = 45
MIN_OUTLETS = 2

_SIGN = re.compile(r"\b(signs?|signed|signing|joins?|joined|joining|inks?|inked|"
                   r"re-?signs?|re-?signed|extends?|extension|returns? to|"
                   r"moves? to|headed to|"
                   # "Jalek Swoll Lands Multi-Year Deal with Phoenix Racing Honda"
                   r"lands? (?:an? )?(?:[\w-]+ ){0,2}(?:deal|contract|ride))\b", re.I)
_LEAVE = re.compile(r"\b(parts? ways|part ways|leav(es|ing)|depart(s|ure|ing)?|"
                    r"retire(s|d|ment)?|retiring|not return(ing)?|free agents?|"
                    r"without a ride)\b", re.I)
# A step up is said with a verb of moving. "450 class win", "450 debut" and
# "races the 450" also describe one-off wildcard rides: Deegan's 450 starts at
# World Supercross in late 2025 came before a 2026 on the 250 in Supercross.
_STEP_UP = re.compile(r"\b(moves? up|moving up|steps? up|stepping up|graduat\w*|"
                      r"(goes|going|heads?|headed|moves?|moving) (to )?(the )?450|"
                      r"full[- ]time 450)", re.I)
_ONE_OFF = re.compile(r"\b(wild ?card|one[- ]off|world supercross|wsx|fill[- ]in|"
                      r"replacement|for the (round|race|weekend))\b", re.I)
_RUMOUR = re.compile(r"\b(rumou?rs?|reportedly|expected|could|might|linked|"
                     r"likely|set to|in talks)\b|\?", re.I)

# Short names the press uses for teams we know by their full name. Only teams
# whose short name is unambiguous; anything else goes to a person.
_TEAM_ALIASES = {
    "star racing yamaha": "Monster Energy Star Racing Yamaha",
    "star yamaha": "Monster Energy Star Racing Yamaha",
    "pro circuit kawasaki": "Monster Energy Pro Circuit Kawasaki",
    "red bull ktm": "Red Bull KTM Factory Racing",
    "troy lee designs red bull ducati": "Troy Lee Designs Red Bull Ducati Factory Racing",
    "tld red bull ducati": "Troy Lee Designs Red Bull Ducati Factory Racing",
    "tld ducati": "Troy Lee Designs Red Bull Ducati Factory Racing",
    "honda hrc": "Honda HRC Progressive",
    "triumph factory racing": "5.11 Triumph Racing Factory Team",
    "triumph racing factory team": "5.11 Triumph Racing Factory Team",
    "team tedder husqvarna": "Team Tedder Husqvarna",
    "quad lock honda": "Quad Lock Honda",
    "quadlock honda": "Quad Lock Honda",
    # 10-27: four outlets carried Colt Nichols's signing and none could apply it,
    # because no rider had raced for this name yet.
    "rokit partzilla prmx": "ROKiT Partzilla PRMX Yamaha",
    "partzilla rokit prmx": "ROKiT Partzilla PRMX Yamaha",
    "troy lee designs/red bull ducati": "Troy Lee Designs Red Bull Ducati Factory Racing",
    "hep suzuki": "Pipes Motorsports Group Suzuki",
    "hep motorsports suzuki": "Pipes Motorsports Group Suzuki",
    "pipes motorsports": "Pipes Motorsports Group Suzuki",
    "pmg suzuki": "AWM Fulfillment PMG Suzuki",
    # 11-12 to 11-30: Swoll's and Temmerman's signings sat unapplied; the press
    # said "Phoenix Honda", and BarX moves to Husqvarna for 2027.
    "phoenix honda": "Phoenix Racing Honda",
    "barx husqvarna": "Toyota Redlands BarX Husqvarna",
    # AEO moved from KTM to Husqvarna for 2027; MX Vice says "AEO Husqvarna".
    "aeo husqvarna": "AEO Powersports Husqvarna Racing",
    "aeo powersports husqvarna": "AEO Powersports Husqvarna Racing",
}

# A pending signing this old, for a rider with no team yet for that season,
# goes to Mitch's phone: nothing said so for Swoll's and Temmerman's.
STUCK_HOURS = 24


def _key(text):
    return re.sub(r"[^a-z0-9]", "", fold(text or ""))


def next_season(today=None):
    """Announcements from September on are about next season."""
    today = today or datetime.date.today()
    return today.year + 1 if today.month >= 9 else today.year


def _teams(cur):
    """{normalised name: canonical} for every team we have seen, plus aliases.
    Generic names ("Yamaha") are useless for recognising a team, so a known
    team must be two words and eight characters at least."""
    cur.execute("SELECT DISTINCT team FROM rider_seasons WHERE team IS NOT NULL "
                "UNION SELECT DISTINCT team FROM riders WHERE team IS NOT NULL")
    out = {}
    for (team,) in cur.fetchall():
        if len(team) >= 8 and len(team.split()) >= 2:
            out[fold(team)] = team
    # The press's short names map to the spelling the series' entry lists use,
    # even where some rider's team was once stored under the short one.
    for alias, canonical in _TEAM_ALIASES.items():
        out[alias] = canonical
    return out


def _team_in(text, teams):
    """The longest known team named in `text`, or None."""
    low = fold(text or "")
    best = None
    for name, canonical in teams.items():
        if name in low and (best is None or len(name) > len(best[0])):
            best = (name, canonical)
    return best[1] if best else None


# A class, or the bike that says it: Sexton's release named only the "all-new
# CRF450R", Temmerman's a "250cc program". Not part of a number ("$2,450").
_CLASS = re.compile(r"(?<![\d,.])(450|250)(?=\b|sx|mx|cc|r\b|f\b)", re.I)


def class_named(title, summary):
    """The class an article says a rider will race, or None. The headline
    decides; a summary only if it names one class and not as a past title:
    "former 250SX East Champion" is what Colt Nichols was, on a YZ450 now."""
    m = _CLASS.search(title or "")
    if m:
        return m.group(1)
    found = set()
    for m in _CLASS.finditer(summary or ""):
        around = (summary[max(0, m.start() - 20):m.start()]
                  + summary[m.end():m.end() + 30]).lower()
        if any(w in around for w in ("champ", "former", "rookie", "title")):
            continue
        found.add(m.group(1))
    return found.pop() if len(found) == 1 else None


def classify(title, summary, teams):
    """(kind, team) for one article about one rider."""
    if _RUMOUR.search(title or ""):
        return "rumour", None
    if _SIGN.search(title or ""):
        # The headline first: a summary also names the team he is LEAVING
        # (Savatgy's Ducati signing was filed under Quad Lock Honda).
        return "signing", _team_in(title, teams) or _team_in(summary, teams)
    if (_STEP_UP.search(title or "") and re.search(r"450", title or "")
            and not _ONE_OFF.search(f"{title} {summary or ''}")):
        return "class", _team_in(title, teams) or _team_in(summary, teams)
    if _LEAVE.search(title or "") or _LEAVE.search(summary or ""):
        return "departure", None
    return None, None


def _without_team(teams, left):
    """Known teams minus the one a rider has left. "Chase Sexton Signs with KTM"
    over a summary naming Kawasaki would file him straight back under it, end
    nothing, and then block the real signing as already known."""
    return {name: canon for name, canon in teams.items() if _key(left) not in _key(canon)}


def scan(conn, today=None, dry_run=False):
    season = next_season(today)
    with conn.cursor() as cur:
        teams = _teams(cur)
        # Riders marked as having left a team and still showing no new one.
        cur.execute("SELECT id, team, left_team FROM riders WHERE left_team IS NOT NULL")
        left = {rid: lt for rid, t, lt in cur.fetchall() if _key(t) == _key(lt)}
        # Riders who raced a championship class this season or last: the
        # people MXT shows. A name we have never seen race is not ours to track.
        cur.execute(
            """
            SELECT DISTINCT r.id, r.full_name, rs.class
            FROM riders r JOIN rider_seasons rs ON rs.rider_id = r.id
            WHERE rs.year >= %s
            """, (season - 1,))
        riders = {}
        for rid, name, cls in cur.fetchall():
            if len(_key(name)) >= 8:      # too short a name matches too much
                riders[rid] = (name, _key(name), cls)
        cur.execute(
            """
            SELECT id, source_id, title, summary, url
            FROM news_articles
            WHERE coalesce(published_at, fetched_at) > now() - make_interval(days => %s)
            """, (WINDOW_DAYS,))
        articles = cur.fetchall()

    found = []   # (article_id, rider_id, kind, team, class, source_id, title, url)
    for aid, source_id, title, summary, url in articles:
        tkey = _key(title)
        low = fold(title or "")
        named = []
        for rid, (name, nkey, cls) in riders.items():
            # The whole name, AND the surname as a word: "Kelley" alone must
            # not make Ben Kelley's off-road deal into Derek Kelley's.
            words = [w for w in name.split() if w.lower().strip(".") not in
                     ("jr", "sr", "ii", "iii", "iv")]
            surname = fold(words[-1]) if words else ""
            if nkey in tkey and re.search(rf"\b{re.escape(surname)}\b", low):
                named.append(rid)
        for rid in named:
            kind, team = classify(title, summary,
                                  _without_team(teams, left[rid]) if rid in left else teams)
            if not kind:
                continue
            # "Prado Joins Red Bull KTM After Chase Sexton Talks End" is about
            # Prado. A free agent is named in other riders' news all winter.
            if rid in left and len(named) > 1:
                team = None
            # The class the ARTICLE names, or none: last season's class
            # copied forward would be a guess.
            found.append((aid, rid, kind, team,
                          "450" if kind == "class" else class_named(title, summary),
                          source_id, title, url))

    # A signing goes in when enough different outlets report the same rider
    # joining the same team.
    outlets = defaultdict(set)
    steps = defaultdict(set)      # rider -> outlets reporting a step up to 450
    # The class any report of the move names, if they agree: Racer X's "Signs
    # New Deal" named none for Sexton, the team's release said CRF450R.
    said = defaultdict(set)
    for aid, rid, kind, team, cls, src, _t, _u in found:
        if kind == "signing" and team:
            outlets[(rid, team)].add(src)
            if cls:
                said[(rid, team)].add(cls)
        if kind == "class":
            steps[rid].add(src)
    applied, decided, classed = [], [], []
    for aid, rid, kind, team, cls, src, title, url in found:
        if kind == "rumour":
            status = "rumour"
        elif kind == "signing" and team and len(outlets[(rid, team)]) >= MIN_OUTLETS:
            status = "applied"
        elif kind == "class" and len(steps[rid]) >= MIN_OUTLETS:
            status = "applied"
        else:
            status = "pending"
        decided.append((aid, rid, season, kind, team, cls, status))
        if kind == "class" and status == "applied":
            if rid not in {c[0] for c in classed}:
                classed.append((rid, title, url))
        elif status == "applied" and (rid, team) not in {(a[0], a[2]) for a in applied}:
            classes = said[(rid, team)]
            applied.append((rid, next(iter(classes)) if len(classes) == 1 else None,
                            team, title, url))

    # Only riders with no team yet for that season. A second move, or one that
    # disagrees with a move already recorded (by hand, from an entry list or
    # from results), is for a person to look at.
    with conn.cursor() as cur:
        cur.execute("SELECT rider_id FROM rider_seasons WHERE year = %s", (season,))
        have = {r[0] for r in cur.fetchall()}
    for i, (aid, rid, s_, kind, team, cls, status) in enumerate(decided):
        # A class step-up may land on a rider who already has a team for the
        # season: it only adds the class (rider_seasons.record keeps entry
        # lists and results above it).
        if status == "applied" and rid in have and kind != "class":
            decided[i] = (aid, rid, s_, kind, team, cls, "known")
    applied = [a for a in applied if a[0] not in have]

    if dry_run:
        for aid, rid, _s, kind, team, cls, status in decided:
            print(f"  {status:8} {kind:9} {riders[rid][0]:<22} {team or '-':<45} {cls}")
        return applied, decided

    with conn.cursor() as cur:
        for row in decided:
            cur.execute(
                """
                INSERT INTO rider_move_candidates
                    (article_id, rider_id, season, kind, team, class, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (article_id, rider_id) DO UPDATE
                    SET kind = EXCLUDED.kind, team = EXCLUDED.team,
                        class = EXCLUDED.class,
                        -- A person's decision stands: the hourly scan used to
                        -- put every reviewed headline back to 'pending'.
                        status = CASE WHEN rider_move_candidates.status
                                          IN ('reviewed', 'ignored')
                                      THEN rider_move_candidates.status
                                      ELSE EXCLUDED.status END
                """, row)
    for rid, cls, team, title, url in applied:
        n = rider_seasons.record(
            conn, season, [(rid, None, team, manufacturer_from_team(team), cls)],
            "news", note=f"auto: {title} ({url})")
        if n:
            log.info("moves: %s -> %s (%s)", riders[rid][0], team, season)
    for rid, title, url in classed:
        n = rider_seasons.record(conn, season, [(rid, None, None, None, "450")],
                                 "news", note=f"auto: {title} ({url})")
        if n:
            log.info("moves: %s steps up to 450 (%s)", riders[rid][0], season)
    conn.commit()
    return applied, decided


def record_left(conn, rider_id, on, source):
    """A person's confirmation that a rider has left his current team. Never
    automatic: "leaving" headlines are too often about a race, or a staff
    member, or a rider in another series.

    Refuses a rider with a team recorded for a later season: his page would say
    he left while his 2027 card and the lineup still put him on it."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT year, team FROM rider_seasons "
            "WHERE rider_id = %s AND year > %s AND team IS NOT NULL",
            (rider_id, on.year))
        later = cur.fetchall()
        if later:
            raise ValueError(f"rider {rider_id} has a later season recorded, fix it first: {later}")
        cur.execute(
            """
            UPDATE riders SET left_team = team, left_on = %s, left_source = %s
            WHERE id = %s AND team IS NOT NULL RETURNING full_name, left_team
            """, (on, source, rider_id))
        row = cur.fetchone()
    conn.commit()
    return row


def stuck(conn):
    """Signings and step-ups still pending a day after first seen, never sent,
    for riders with no team recorded for that season."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.id, r.full_name, a.title
            FROM rider_move_candidates c
            JOIN riders r ON r.id = c.rider_id
            JOIN news_articles a ON a.id = c.article_id
            WHERE c.status = 'pending' AND c.kind IN ('signing', 'class')
              AND c.alerted_at IS NULL
              AND c.seen_at < now() - make_interval(hours => %s)
              AND NOT EXISTS (SELECT 1 FROM rider_seasons rs
                              WHERE rs.rider_id = c.rider_id AND rs.year = c.season
                                AND rs.team IS NOT NULL)
            ORDER BY c.seen_at
            """, (STUCK_HOURS,))
        return cur.fetchall()


def alert_stuck(conn):
    """One phone alert for whatever is stuck, then never again for those
    headlines. Without NTFY_TOPIC nothing is sent or marked, so a runner that
    has it still can; on GitHub that is an error. Returns riders sent."""
    rows = stuck(conn)
    if not rows:
        return 0
    # strip(): a pasted secret with a stray newline broke DATABASE_URL once.
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    if not topic:
        if os.environ.get("GITHUB_ACTIONS"):
            raise RuntimeError("NTFY_TOPIC is not set")
        return 0
    first = {}
    for _id, name, title in rows:
        first.setdefault(name, title)
    body = "\n".join(f"{n}: {t}" for n, t in first.items())[:1100]
    requests.post(f"https://ntfy.sh/{topic}", timeout=20,
                  data=(body + "\n\nAsk Claude to check the pending moves.").encode(),
                  headers={"Title": "MXT: a move needs a look", "Tags": "mag"}
                  ).raise_for_status()
    with conn.cursor() as cur:
        cur.execute("UPDATE rider_move_candidates SET alerted_at = now() WHERE id = ANY(%s)",
                    ([r[0] for r in rows],))
    conn.commit()
    return len(first)


def clear_left(conn, rider_id):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE riders SET left_team = NULL, left_on = NULL, left_source = NULL "
            "WHERE id = %s RETURNING full_name, team", (rider_id,))
        row = cur.fetchone()
    conn.commit()
    return row


def mark(conn, ids, status):
    """A person's decision on candidates: 'reviewed' (true, and dealt with)
    or 'ignored' (not a move). The hourly scan leaves these alone."""
    if status not in ("reviewed", "ignored"):
        raise ValueError(status)
    with conn.cursor() as cur:
        cur.execute("UPDATE rider_move_candidates SET status = %s WHERE id = ANY(%s)",
                    (status, list(ids)))
        n = cur.rowcount
    conn.commit()
    return n


def pending(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.id, r.full_name, c.kind, c.team, a.title, a.url, c.seen_at::date
            FROM rider_move_candidates c
            JOIN riders r ON r.id = c.rider_id
            JOIN news_articles a ON a.id = c.article_id
            WHERE c.status = 'pending'
            ORDER BY c.seen_at DESC
            """)
        return cur.fetchall()


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pending", action="store_true")
    ap.add_argument("--reviewed", type=int, nargs="+", metavar="ID",
                    help="mark candidates dealt with (ids from --pending)")
    ap.add_argument("--ignore", type=int, nargs="+", metavar="ID",
                    help="mark candidates as not a move")
    ap.add_argument("--left", type=int, metavar="RIDER_ID",
                    help="this rider has left his current team (with --on, --source)")
    ap.add_argument("--on", help="date of the departure, YYYY-MM-DD")
    ap.add_argument("--source", help="URL of the announcement")
    ap.add_argument("--clear-left", type=int, metavar="RIDER_ID",
                    help="undo --left: this rider is back to showing his team")
    args = ap.parse_args()
    if args.left and not (args.on and args.source):
        ap.error("--left needs --on and --source")
    with get_connection() as conn:
        if args.left or args.clear_left:
            try:
                row = (clear_left(conn, args.clear_left) if args.clear_left else
                       record_left(conn, args.left, datetime.date.fromisoformat(args.on),
                                   args.source))
            except ValueError as e:
                sys.exit(str(e))
            if not row:
                sys.exit("no such rider, or he has no team to leave")
            print(row)
            return
        if args.reviewed or args.ignore:
            for ids, st in ((args.reviewed, "reviewed"), (args.ignore, "ignored")):
                if ids:
                    print(f"{mark(conn, ids, st)} marked {st}")
            return
        if args.pending:
            for row in pending(conn):
                print("  ", " | ".join(str(x) for x in row))
            return
        applied, decided = scan(conn, dry_run=args.dry_run)
    print(f"moves: {len(decided)} mention(s), {len(applied)} applied")


if __name__ == "__main__":
    main()

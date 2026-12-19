"""Next season's race numbers, from the AMA's own list.

The AMA publishes every pro's number for the coming season around the end of
September. An entry list carries them too, but only for the riders in that
round: a 250 East rider would keep last season's number on his page until
February. The 2027 list came out on 09-29 and 67 riders were still on their
2026 number on 12-19.

So the list is kept in data/national_numbers_<year>.json and applied hourly,
with the news watcher (src/scheduler.py). Hourly, not once, because the numbers
have to survive what else writes to a rider: a signing creates his row for the
season with no number, and re-reading an old round puts his old number back.

It never creates a season row. A row means something is known about a rider's
deal, and the signing watcher and the season preview both read it that way. A
number an entry list or a result gave him for that season wins: a champion
enters with a 1 plate that this list does not carry.

    python -m src.pipeline.national_numbers [--dry-run]
"""

import argparse
import json
import pathlib
import re
import sys

from ..names import fold

DATA = pathlib.Path(__file__).resolve().parents[2] / "data"


def _key(name):
    return re.sub(r"[^a-z0-9]", "", fold(name).lower())


def newest():
    """(season, {number: rider name}) from the latest list we hold."""
    path = max(DATA.glob("national_numbers_*.json"))
    d = json.loads(path.read_text(encoding="utf-8"))
    return d["season"], d["numbers"]


def plan(riders, season, numbers):
    """What has to change: ([(rider_id, name, number, has_season_row)], [names
    that are not exactly one rider]). `riders` rows are (id, full_name, number,
    newest season, that season's source, that season's number)."""
    by_name = {}
    for r in riders:
        by_name.setdefault(_key(r[1]), []).append(r)
    todo, unmatched = [], []
    for number, name in numbers.items():
        hit = by_name.get(_key(name), [])
        if len(hit) != 1:
            unmatched.append(f"{name} ({len(hit)} riders by that name)")
            continue
        rid, full_name, current, latest, source, season_number = hit[0]
        if latest is not None and latest > season:
            continue                        # an old list says nothing about him now
        if season_number and source in ("entry_list", "results"):
            continue                        # what he entered or raced under wins
        if current != number or (source and season_number != number):
            todo.append((rid, full_name, number, source is not None))
    return todo, unmatched


def check(cur):
    """(season, todo, unmatched) for the database as it is now."""
    season, numbers = newest()
    cur.execute(
        """
        SELECT r.id, r.full_name, r.number,
               (SELECT max(year) FROM rider_seasons x WHERE x.rider_id = r.id),
               rs.source, rs.number
        FROM riders r
        LEFT JOIN rider_seasons rs ON rs.rider_id = r.id AND rs.year = %s
        """, (season,))
    return (season, *plan(cur.fetchall(), season, numbers))


def apply(conn, dry_run=False):
    """Returns ([(rider_id, name, number, has_season_row)], [unmatched])."""
    with conn.cursor() as cur:
        season, todo, unmatched = check(cur)
        if not dry_run:
            for rid, _name, number, has_row in todo:
                cur.execute("UPDATE riders SET number = %s WHERE id = %s", (number, rid))
                if has_row:
                    cur.execute("UPDATE rider_seasons SET number = %s, updated_at = now() "
                                "WHERE rider_id = %s AND year = %s", (number, rid, season))
    if not dry_run:
        conn.commit()
    return todo, unmatched


def main():
    from ..db import get_connection
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    with get_connection() as conn:
        todo, unmatched = apply(conn, args.dry_run)
    for _rid, name, number, _row in todo:
        print(f"  #{number:<3} {name}")
    print(f"{'would change' if args.dry_run else 'changed'} {len(todo)} rider(s)")
    if unmatched:
        sys.exit("no single rider for: " + ", ".join(unmatched))


if __name__ == "__main__":
    main()

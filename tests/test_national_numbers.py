"""The AMA's number list, and the season each number belongs to.

The 2027 list was out for eleven weeks while Jorge Prado's page said #26; he
runs #61. These are the ways loading it could go wrong.

    python -m pytest tests/ -q
"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.pipeline.national_numbers import newest, plan  # noqa: E402

LIST = {"5": "Cole Davies", "24": "R.J. Hampshire", "60": "Cornelius Tøndel",
        "61": "Jorge Prado", "94": "Ken Roczen"}


def rider(rid, name, number, latest=2026, source=None, season_number=None):
    return (rid, name, number, latest, source, season_number)


FIELD = [rider(1, "Cole Davies", "37"),
         rider(2, "RJ Hampshire", "24", 2027, "news", "24"),
         rider(3, "Cornelius Tondel", "417"),
         rider(4, "Jorge Prado", "26", 2027, "news"),
         rider(5, "Ken Roczen", "94", 2027, "news", "94")]


def swap(new):
    return [new if r[0] == new[0] else r for r in FIELD]


def test_riders_get_their_new_number_however_the_name_is_spelled():
    todo, unmatched = plan(FIELD, 2027, LIST)
    assert unmatched == []
    assert todo == [(1, "Cole Davies", "5", False),         # no 2027 row: none is made
                    (3, "Cornelius Tondel", "60", False),
                    (4, "Jorge Prado", "61", True)]


def test_a_champions_one_plate_on_an_entry_list_is_left_alone():
    todo, _ = plan(swap(rider(5, "Ken Roczen", "1", 2027, "entry_list", "1")), 2027, LIST)
    assert 5 not in [t[0] for t in todo]


def test_a_signing_that_made_a_row_without_a_number_gets_one():
    todo, _ = plan(swap(rider(1, "Cole Davies", "5", 2027, "news", None)), 2027, LIST)
    assert (1, "Cole Davies", "5", True) in todo


def test_an_old_list_never_touches_a_rider_with_a_newer_season():
    todo, _ = plan(swap(rider(1, "Cole Davies", "7", 2028)), 2027, LIST)
    assert 1 not in [t[0] for t in todo]


def test_a_name_that_is_not_one_rider_is_reported_not_guessed():
    twins = FIELD + [rider(9, "Jorge Prado", "300")]
    todo, unmatched = plan([r for r in twins if r[0] != 5], 2027, LIST)
    assert unmatched == ["Jorge Prado (2 riders by that name)",
                         "Ken Roczen (0 riders by that name)"]
    assert not {4, 9} & {t[0] for t in todo}


def test_the_list_we_hold_is_whole():
    season, numbers = newest()
    assert season >= 2027 and len(numbers) >= 90
    assert len(set(numbers.values())) == len(numbers)       # nobody twice
    assert all(n.isdigit() and 2 <= int(n) <= 99 for n in numbers)


def test_past_results_read_the_number_of_their_own_season():
    """The event page used the rider's latest number, so loading the 2027 list
    would have put Prado on #61 in every 2026 result."""
    src = (ROOT / "src" / "api" / "main.py").read_text(encoding="utf-8")
    body = src[src.index('@app.get("/events/{event_id}")'):src.index("# --- video feed")]
    assert "COALESCE(rs.number, r.number) AS number" in body
    assert "rs.year = se.year" in body

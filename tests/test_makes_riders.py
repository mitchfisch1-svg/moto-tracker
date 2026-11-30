"""Each make on the Makes view carries its riders (Mitch, 11-30: "see each
rider grouped by manufacturer"): everyone on that season's class tables, under
the bike the table lists him on, by class and position.

    python -m pytest tests/ -q
"""

import pathlib
import sys

from fastapi import HTTPException

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.api import main  # noqa: E402

TABLES = {
    ("SX", "450"): [{"rider_id": 1, "full_name": "Cooper Webb", "number": "2", "position": 3,
                     "points": 300, "manufacturer": "Yamaha"},
                    {"rider_id": 2, "full_name": "Chase Sexton", "number": "4", "position": 6,
                     "points": 250, "manufacturer": "Kawasaki"}],
    ("SX", "250 East"): [{"rider_id": 3, "full_name": "Cole Davies", "number": "30", "position": 1,
                          "points": 231, "manufacturer": "YAMAHA"}],
    ("SX", "250 West"): [{"rider_id": 4, "full_name": "No Bike", "number": "99", "position": 9,
                          "points": 20, "manufacturer": None}],
}


def mfr(sections):
    return lambda series, year: [
        {"class": c, "label": c, "rows": [{"position": i + 1, "manufacturer": m, "points": 0}
                                           for i, m in enumerate(makes)]}
        for c, makes in sections]


def fake_standings(series, cls, year):
    if (series, cls) not in TABLES:
        raise HTTPException(status_code=502)
    return TABLES[(series, cls)]


def riders_of(out, make, cls="all"):
    sec = next(s for s in out if s["class"] == cls)
    row = next(m for m in sec["rows"] if m["manufacturer"] == make)
    return [(r["class"], r["position"], r["full_name"]) for r in row["riders"]]


def test_every_class_s_riders_under_their_bike_in_class_order(monkeypatch):
    monkeypatch.setattr(main, "_mfr_tables", mfr([("all", ["Yamaha", "Kawasaki", "KTM"])]))
    monkeypatch.setattr(main, "standings", fake_standings)
    out = main.manufacturer_standings("SX", 2026)
    # "YAMAHA" on one table is still Yamaha.
    assert riders_of(out, "Yamaha") == [("450", 3, "Cooper Webb"), ("250 East", 1, "Cole Davies")]
    assert riders_of(out, "Kawasaki") == [("450", 6, "Chase Sexton")]
    assert riders_of(out, "KTM") == []


def test_a_per_class_table_lists_that_class_only(monkeypatch):
    monkeypatch.setattr(main, "_mfr_tables", mfr([("450", ["Yamaha"]), ("250", ["Yamaha"])]))
    monkeypatch.setattr(main, "standings", fake_standings)
    out = main.manufacturer_standings("SX", 2019)
    assert riders_of(out, "Yamaha", "450") == [("450", 3, "Cooper Webb")]
    assert riders_of(out, "Yamaha", "250") == [("250 East", 1, "Cole Davies")]


def test_a_class_table_that_cannot_be_read_leaves_the_rest(monkeypatch):
    monkeypatch.setattr(main, "_mfr_tables", mfr([("all", ["Yamaha"])]))
    monkeypatch.setattr(main, "standings", fake_standings)
    out = main.manufacturer_standings("SMX", 2026)      # no SMX tables: every read fails
    assert riders_of(out, "Yamaha") == []

"""The race start reminder names the channels the RACE is on.

Salt Lake City 2027: the pre-race show is on Peacock alone, the race is on
Peacock and NBCSN. The reminder read the first listing and left NBCSN out.
"""

import json

from src import notify


class _Cursor:
    """One race about to start, nothing sent yet."""

    def __init__(self, broadcast):
        self.row = (3452, "Rice-Eccles Stadium", "SX", broadcast, 15.4)

    def execute(self, sql, params=None):
        self.sql = sql

    def fetchall(self):
        return [self.row] if "FROM events" in self.sql else [("token",)]

    def fetchone(self):
        return None


def _reminder(monkeypatch, blocks):
    sent = []
    monkeypatch.setattr(notify, "send_push", lambda tokens, title, body, data=None: sent.append(body))
    notify._gate_drop(_Cursor(json.dumps(blocks) if blocks is not None else None))
    assert len(sent) == 1
    return sent[0]


PRE = {"label": "Pre-Race Show", "providers": ["Peacock"]}
RACE = {"label": "Race", "providers": ["Peacock", "NBCSN"]}
ENCORE = {"label": "Sunday Encore", "providers": ["NBC"]}


def test_the_race_listing_wins_over_the_pre_race_show(monkeypatch):
    body = _reminder(monkeypatch, [PRE, RACE, ENCORE])
    assert body == ("Supercross Rice-Eccles Stadium — gate drop in ~15 min"
                    " · 📺 Peacock · NBCSN")


def test_last_seasons_label_still_works(monkeypatch):
    body = _reminder(monkeypatch, [PRE, {"label": "Gate Drop", "providers": ["NBC"]}])
    assert body.endswith("📺 NBC")


def test_a_race_day_show_is_not_the_race(monkeypatch):
    body = _reminder(monkeypatch, [{"label": "Race Day Live", "providers": ["Peacock"]}, RACE])
    assert body.endswith("📺 Peacock · NBCSN")


def test_no_tv_times_yet_still_sends_without_a_channel(monkeypatch):
    for blocks in (None, []):
        assert _reminder(monkeypatch, blocks).endswith("~15 min")

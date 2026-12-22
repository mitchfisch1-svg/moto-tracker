"""The one-off "2027 season starts tomorrow" message.

It goes to every phone once, 24 hours before A1's gate drop (Fri Jan 8, 7 PM
ET), and must never go twice or turn up after it stops being true.
"""

import contextlib
import datetime

from src import notify

UTC = datetime.timezone.utc
A1_START = datetime.datetime(2027, 1, 10, 0, 0, tzinfo=UTC)     # Sat 7 PM ET
DUE = datetime.datetime(2027, 1, 9, 0, 0, tzinfo=UTC)           # Fri 7 PM ET
KEY = "announce:2027-season"


class _DB:
    def __init__(self, tokens=("a", "b"), race=(A1_START, "Angel Stadium", "Anaheim")):
        self.ledger = {}
        self.committed = {}
        self.tokens = list(tokens)
        self.race = race
        self.lose_claim = False


class _Cur:
    def __init__(self, db):
        self.db, self.rows = db, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        db = self.db
        if s.startswith("SELECT value FROM push_sent"):
            k = params[0]
            self.rows = [(db.ledger[k],)] if k in db.ledger else []
        elif "FROM events" in s:
            assert params == ("SX", datetime.date(2027, 1, 9))
            self.rows = [db.race] if db.race else []
        elif s.startswith("INSERT INTO push_sent") and "DO NOTHING" in s:
            k = params[0]
            if k in db.ledger or db.lose_claim:
                self.rows = []
            else:
                db.ledger[k] = "sending"
                self.rows = [(k,)]
        elif s.startswith("INSERT INTO push_sent"):
            db.ledger[params[0]] = params[1]
        elif s.startswith("DELETE FROM push_sent"):
            db.ledger.pop(params[0], None)
        elif s.startswith("SELECT token FROM push_tokens"):
            assert params == ("gate",)
            self.rows = [(t,) for t in db.tokens]
        else:
            raise AssertionError(f"unexpected SQL: {s}")

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class _Conn:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return _Cur(self.db)

    def commit(self):
        self.db.committed = dict(self.db.ledger)


def _run(monkeypatch, db, now, delivered=None):
    """One pass at `now`. Returns (seconds until due, pushes sent)."""
    sent = []

    def push(tokens, title, body, data=None):
        # The claim is in the database before a single phone is contacted.
        assert db.committed.get(KEY) == "sending"
        sent.append((list(tokens), title, body, data))
        return len(tokens) if delivered is None else delivered

    monkeypatch.setattr(notify, "get_connection",
                        lambda: contextlib.nullcontext(_Conn(db)))
    monkeypatch.setattr(notify, "send_push", push)
    return notify._announcements(now), sent


def test_it_is_due_24_hours_before_the_gate_drop(monkeypatch):
    db = _DB()
    wait, sent = _run(monkeypatch, db, DUE - datetime.timedelta(minutes=37))
    assert sent == [] and wait == 37 * 60
    assert KEY not in db.ledger
    wait, sent = _run(monkeypatch, db, DUE)
    assert len(sent) == 1 and wait is None
    assert DUE.astimezone(notify._EASTERN).strftime("%a %b %d %H:%M") == "Fri Jan 08 19:00"


def test_the_message(monkeypatch):
    _, sent = _run(monkeypatch, _DB(), DUE)
    tokens, title, body, data = sent[0]
    assert tokens == ["a", "b"]
    assert title == "🏁 The 2027 season starts tomorrow"
    assert body == ("Supercross Round 1: Angel Stadium, Anaheim, Saturday 7:00 PM ET. "
                    "Find out more and follow along in the MXT app.")
    assert data == {"type": "gate"}            # a tap opens Race Day


def test_it_goes_once(monkeypatch):
    db = _DB()
    _run(monkeypatch, db, DUE)
    for minutes in (1, 30, 120):
        _, sent = _run(monkeypatch, db, DUE + datetime.timedelta(minutes=minutes))
        assert sent == []
    assert db.ledger[KEY] == "sent to 2 of 2"


def test_another_runner_got_there_first(monkeypatch):
    db = _DB()
    db.lose_claim = True
    _, sent = _run(monkeypatch, db, DUE)
    assert sent == []


def test_never_on_race_day(monkeypatch):
    db = _DB()
    _, sent = _run(monkeypatch, db, DUE + notify._ANNOUNCE_GRACE)
    assert sent == [] and KEY not in db.ledger


def test_a_failed_send_is_tried_again(monkeypatch):
    db = _DB()
    wait, sent = _run(monkeypatch, db, DUE, delivered=0)
    assert len(sent) == 1 and wait == notify._ANNOUNCE_RETRY_S
    assert KEY not in db.ledger and KEY not in db.committed
    _, sent = _run(monkeypatch, db, DUE + datetime.timedelta(minutes=1))
    assert len(sent) == 1 and db.ledger[KEY] == "sent to 2 of 2"


def test_no_phones_is_not_a_failure(monkeypatch):
    db = _DB(tokens=())
    wait, _ = _run(monkeypatch, db, DUE)
    assert wait is None and db.ledger[KEY] == "sent to 0 of 0"


def test_a_race_with_no_start_time_yet_waits(monkeypatch):
    wait, sent = _run(monkeypatch, _DB(race=None), DUE)
    assert sent == [] and wait is None


def test_the_quiet_loop_wakes_for_it():
    from src.api.main import _notify_wait
    assert _notify_wait(False, None) == 3600
    assert _notify_wait(False, 37 * 60) == 37 * 60 + 2
    assert _notify_wait(False, 0.4) == 5
    assert _notify_wait(False, 2 * 3600) == 3600
    assert _notify_wait(True, 37 * 60) == 60

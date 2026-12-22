"""The server keeps the pipelines' time (src/heartbeat.py), one runner at a time
(scheduler.run_job), and says so when it cannot reach a phone.

    python -m pytest tests/ -q
"""

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import heartbeat, scheduler  # noqa: E402
from src.pipeline import watch_moves  # noqa: E402

HOUR = 3600
T0 = 1_000 * HOUR + heartbeat.HOURLY_AT_S       # the start of an hourly pass


def test_every_job_runs_once_an_hour_on_a_quiet_day():
    last = {}
    ran = []
    for now in range(T0, T0 + 24 * HOUR, heartbeat.TICK_S):
        for job in heartbeat.due(now, last, racing=False):
            last[job] = now
            ran.append(job)
    assert {j: ran.count(j) for j in set(ran)} == {"news": 24, "results": 24, "audit": 24}


def test_a_restart_runs_everything_straight_away_in_order():
    assert heartbeat.due(T0 + 1800, {}, racing=False) == ["news", "results", "audit"]


def test_race_day_reads_results_every_five_minutes_and_never_audits():
    last = {}
    ran = []
    for now in range(T0, T0 + 6 * HOUR, heartbeat.TICK_S):
        for job in heartbeat.due(now, last, racing=True):
            last[job] = now
            ran.append(job)
    assert ran.count("results") == 72 and ran.count("news") == 6 and "audit" not in ran


def test_results_is_never_listed_twice_in_one_pass():
    last = {"news": T0 - HOUR, "results": T0 - HOUR, "audit": T0 - HOUR}
    assert heartbeat.due(T0, last, racing=True) == ["news", "results"]


def test_a_job_is_skipped_when_memory_is_short(monkeypatch):
    started = []
    monkeypatch.setattr(heartbeat, "free_mb", lambda: 40)
    monkeypatch.setattr(heartbeat.subprocess, "run", lambda *a, **k: started.append(a))
    assert heartbeat.run("results") is False and started == []


def test_a_job_that_hangs_is_stopped_and_does_not_raise(monkeypatch):
    def hang(*a, **k):
        raise heartbeat.subprocess.TimeoutExpired("x", k["timeout"])
    monkeypatch.setattr(heartbeat, "free_mb", lambda: None)
    monkeypatch.setattr(heartbeat.subprocess, "run", hang)
    assert heartbeat.run("news") is False


def test_the_loop_survives_anything_a_pass_throws(monkeypatch):
    class Stop(BaseException):
        pass

    naps = []

    def nap(seconds):
        naps.append(seconds)
        if len(naps) > 4:
            raise Stop

    def broken():
        raise RuntimeError("no database")

    monkeypatch.setattr(heartbeat.time, "sleep", nap)
    with pytest.raises(Stop):
        heartbeat.loop(broken, lambda: None)
    assert naps == [heartbeat.BOOT_WAIT_S] + [heartbeat.TICK_S] * 4


def test_it_never_starts_off_the_server(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    assert heartbeat.should_run() is False
    monkeypatch.setenv("RENDER", "true")
    assert heartbeat.should_run() is True


@pytest.fixture
def leases(monkeypatch):
    log = []
    monkeypatch.setattr(scheduler, "_claim", lambda job: (log.append(("claim", job)), True)[1])
    monkeypatch.setattr(scheduler, "_release", lambda job, error=None: log.append(("release", job, error)))
    return log


def test_a_job_that_works_is_released_clean(leases):
    assert scheduler.run_job("news", lambda: None) is True
    assert leases == [("claim", "news"), ("release", "news", None)]


def test_a_job_that_fails_is_released_with_why_and_still_fails(leases):
    with pytest.raises(ValueError):
        scheduler.run_job("news", lambda: (_ for _ in ()).throw(ValueError("bad feed")))
    assert leases[-1] == ("release", "news", "ValueError: bad feed")


def test_a_job_another_runner_has_is_left_alone(monkeypatch):
    monkeypatch.setattr(scheduler, "_claim", lambda job: False)
    monkeypatch.setattr(scheduler, "_release", lambda *a, **k: pytest.fail("not ours to release"))
    assert scheduler.run_job("results", lambda: pytest.fail("ran anyway")) is False


class Conn:
    """Just enough of a connection for a quiet day's results_work."""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def rollback(self):
        pass


@pytest.fixture
def quiet_day(monkeypatch):
    ran = []
    monkeypatch.setattr(scheduler, "_discover_tables", lambda: False)
    monkeypatch.setattr(scheduler, "get_connection", Conn)
    monkeypatch.setattr(scheduler, "update_event_statuses", lambda conn: 0)
    monkeypatch.setattr(scheduler, "_catch_up_missed_rounds", lambda conn: None)
    monkeypatch.setattr(scheduler.sync_entry_lists, "sync", lambda conn: 0)
    monkeypatch.setattr(scheduler.watch_moves, "scan", lambda conn: ([], []))
    monkeypatch.setattr(scheduler.watch_moves, "alert_stuck", lambda conn: ran.append("alert") or 0)
    monkeypatch.setattr(scheduler, "hours_since_ok", lambda conn, job: 1.0)
    monkeypatch.setattr(scheduler, "run_job", lambda job, work: ran.append(job))
    return ran


@pytest.mark.parametrize("hours,reads", [(None, True), (20.0, True), (25.0, True), (19.9, False), (1.0, False)])
def test_the_calendar_is_read_by_its_age_not_by_the_clock(quiet_day, monkeypatch, hours, reads):
    """"In the 06:00 hour" came true on five days out of thirty."""
    monkeypatch.setattr(scheduler, "hours_since_ok", lambda conn, job: hours)
    scheduler.results_work()
    assert ("schedule" in quiet_day) is reads


def test_a_failed_news_scan_does_not_stop_the_alert(quiet_day, monkeypatch):
    def boom(conn):
        raise RuntimeError("scan")
    monkeypatch.setattr(scheduler.watch_moves, "scan", boom)
    scheduler.results_work()
    assert "alert" in quiet_day


def test_an_alert_that_cannot_be_sent_marks_the_github_run(quiet_day, monkeypatch, capsys):
    def boom(conn):
        raise RuntimeError("https://ntfy.sh/secret-topic refused")
    monkeypatch.setattr(scheduler.watch_moves, "alert_stuck", boom)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    scheduler.results_work()
    out = capsys.readouterr().out
    assert "::warning::" in out and "secret-topic" not in out


def test_no_topic_is_an_error_on_github_and_quiet_elsewhere(monkeypatch):
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    monkeypatch.setattr(watch_moves, "stuck", lambda conn: [(1, "A Rider", "Title")])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(RuntimeError):
        watch_moves.alert_stuck(None)
    monkeypatch.delenv("GITHUB_ACTIONS")
    assert watch_moves.alert_stuck(None) == 0


def _cgroup(tmp_path, monkeypatch, limit, used, stat):
    (tmp_path / "max").write_text(limit)
    (tmp_path / "current").write_text(str(used))
    (tmp_path / "stat").write_text(stat)
    monkeypatch.setattr(heartbeat, "_CGROUPS", (
        (str(tmp_path / "max"), str(tmp_path / "current"), str(tmp_path / "stat"),
         ("active_file", "inactive_file")),))


MB = 1024 * 1024


def test_cached_files_are_not_used_memory(tmp_path, monkeypatch):
    # 512 MB container, 480 MB "used" of which 300 MB is file cache: a job has
    # 332 MB, not 32 MB (the likely reason the server ran nothing on 12-22).
    _cgroup(tmp_path, monkeypatch, str(512 * MB), 480 * MB,
            f"anon {170 * MB}\nfile {300 * MB}\nactive_file {120 * MB}\n"
            f"inactive_file {180 * MB}\nfile_mapped {10 * MB}\n")
    assert heartbeat.memory() == {"limit_mb": 512, "used_mb": 480,
                                  "cache_mb": 300, "free_mb": 332}
    assert heartbeat.free_mb() == 332


def test_real_memory_pressure_still_skips(tmp_path, monkeypatch):
    _cgroup(tmp_path, monkeypatch, str(512 * MB), 500 * MB,
            f"active_file {10 * MB}\ninactive_file {5 * MB}\n")
    assert heartbeat.free_mb() == 27
    started = []
    monkeypatch.setattr(heartbeat.subprocess, "run", lambda *a, **k: started.append(a))
    assert heartbeat.run("results") is False and started == []
    assert heartbeat.last_problem["job"] == "results"
    assert heartbeat.last_problem["what"] == "skipped, only 27 MB free"


def test_no_limit_or_no_stats(tmp_path, monkeypatch):
    _cgroup(tmp_path, monkeypatch, "max", 100 * MB, "")
    assert heartbeat.memory() is None
    _cgroup(tmp_path, monkeypatch, str(512 * MB), 100 * MB, "garbage line\n")
    assert heartbeat.free_mb() == 412


def test_a_killed_job_is_on_record(monkeypatch):
    class Done:
        returncode = -9
    monkeypatch.setattr(heartbeat, "free_mb", lambda: None)
    monkeypatch.setattr(heartbeat.subprocess, "run", lambda *a, **k: Done())
    assert heartbeat.run("audit") is False
    assert heartbeat.last_problem["what"] == "exited -9"


def test_health_shows_the_job_runner(monkeypatch):
    from src.api import main
    monkeypatch.setattr(main, "query", lambda *a, **k: [{"?column?": 1}])
    monkeypatch.setattr(heartbeat, "memory", lambda: {"free_mb": 300})
    heartbeat.last_problem.clear()
    monkeypatch.setattr(heartbeat, "last_tick", {"at": main.time.time() - 12})
    runner = main.health()["jobs_runner"]
    assert runner["memory"] == {"free_mb": 300} and runner["last_problem"] is None
    assert 11 <= runner["runner_tick_s"] <= 14
    assert "alerts_tick_s" in runner


def test_the_loop_marks_each_pass(monkeypatch):
    class Stop(BaseException):
        pass

    def nap(seconds):
        if seconds == heartbeat.TICK_S:
            raise Stop
    monkeypatch.setattr(heartbeat.time, "sleep", nap)
    monkeypatch.setattr(heartbeat, "due", lambda *a: [])
    heartbeat.last_tick.clear()
    try:
        heartbeat.loop(lambda: False, lambda: None)
    except Stop:
        pass
    assert abs(heartbeat.last_tick["at"] - heartbeat.time.time()) < 5

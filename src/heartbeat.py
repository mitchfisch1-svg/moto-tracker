"""Keep the pipelines running on time, from the always-on server.

GitHub drops most scheduled runs. Measured 12-02: pulse.yml, "hourly", ran 2-4
times a day with gaps up to 20 hours, and results.yml, "every 5 minutes" on a
race day, ran five or six times in the whole day. The Render service is paid
and always on, so it keeps the time itself.

Each job is its own process (python -m src.scheduler --job X):
  - the API never imports the scraper stack (tests/test_api_deps.py),
  - a crash or a leak dies with the job, not with live timing,
  - it runs at low priority, one at a time, with a time limit, and is skipped
    when the machine is short of memory.

GitHub's workflows stay as a backup; the lease in scheduler.run_job keeps two
runners off the same job. Standard library only: the API imports this.
"""

import logging
import os
import pathlib
import shutil
import subprocess
import sys
import time

log = logging.getLogger("moto.heartbeat")

ROOT = pathlib.Path(__file__).resolve().parents[1]
# Cached answers all expire at ten past the hour (_cache_expiry in the API), so
# the hourly pass starts early enough for readers to get what it brought in.
HOURLY_AT_S = 120
RACE_EVERY_S = 300
JOB_LIMIT_S = 480
MIN_FREE_MB = 150
TICK_S = 30
BOOT_WAIT_S = 60

HOURLY = ("news", "results", "audit")


def slot(now):
    """Which hourly pass `now` belongs to."""
    return int((now - HOURLY_AT_S) // 3600)


def due(now, last, racing):
    """The jobs to start now, in order. `last` is {job: when it last started}."""
    jobs = [j for j in HOURLY if j not in last or slot(now) != slot(last[j])]
    if racing:
        # Race day: results every five minutes, and nothing that loads the
        # server while people watch live timing (GitHub still runs the audit).
        jobs = [j for j in jobs if j != "audit"]
        if "results" not in jobs and now - last.get("results", 0) >= RACE_EVERY_S:
            jobs.append("results")
    return jobs


def free_mb():
    """Memory left in this container, or None where that cannot be read."""
    for limit, used in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                        ("/sys/fs/cgroup/memory/memory.limit_in_bytes",
                         "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        try:
            cap = pathlib.Path(limit).read_text().strip()
            now = int(pathlib.Path(used).read_text())
        except (OSError, ValueError):
            continue
        # "max", or a number in the exabytes, means no limit is set.
        if cap.isdigit() and int(cap) < 1 << 40:
            return (int(cap) - now) // (1024 * 1024)
    return None


def run(job):
    """Run one job to completion. True when it exited cleanly."""
    left = free_mb()
    if left is not None and left < MIN_FREE_MB:
        log.warning("heartbeat: skipping %s, only %s MB free", job, left)
        return False
    cmd = [sys.executable, "-m", "src.scheduler", "--job", job]
    if shutil.which("nice"):
        cmd = ["nice", "-n", "10", *cmd]
    try:
        code = subprocess.run(cmd, cwd=ROOT, timeout=JOB_LIMIT_S).returncode
    except subprocess.TimeoutExpired:
        log.warning("heartbeat: %s took over %s s and was stopped", job, JOB_LIMIT_S)
        return False
    if code:
        log.warning("heartbeat: %s exited %s", job, code)
    return code == 0


def loop(race_window_open, warm):
    """Forever, on a thread of the API. Nothing may escape: a thread that dies
    here stops every job until the next deploy, with no error on screen."""
    time.sleep(BOOT_WAIT_S)        # let a deploy finish coming up first
    last = {}
    while True:
        try:
            racing = race_window_open()
            for job in due(time.time(), last, racing):
                last[job] = time.time()
                run(job)
            if racing and time.time() - last.get("warm", 0) >= RACE_EVERY_S:
                last["warm"] = time.time()
                warm()
        except Exception:
            log.exception("heartbeat: pass failed")
        time.sleep(TICK_S)


def should_run():
    """Only on Render, which sets RENDER: never from a test or a laptop."""
    return bool(os.environ.get("RENDER"))

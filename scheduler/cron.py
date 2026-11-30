"""
Timed jobs run from outside the web process (SCHEDULER_JOBS=external).

On Cloudflare there is no always-on process to host APScheduler, so the Worker's Cron Triggers call
POST /internal/cron/<task>/ with the X-Cron-Secret header. Each task is one bounded tick of work that
already exists in the app; nothing here decides anything new.

Each call starts the work in the background and answers at once (?wait=1 waits for it instead):
the invite poll makes one Google Calendar call per open invite and can take minutes, longer than a
frequent Cron Trigger may wait. Only one run of a task happens at a time (a file lock shared by every
gunicorn worker in the container): a tick that arrives while the previous one still runs is skipped.
The last run of each task is shown by /healthz.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Callable

logger = logging.getLogger(__name__)


def _poll_invites() -> dict:
    from .orchestrator import poll_all_pending_invites
    poll_all_pending_invites()
    return {"status": "ok"}


def _shoot_reminders() -> dict:
    from .reminder_integration import run_reminder_cycle
    return run_reminder_cycle(reconcile=False)


def _reconcile_reminders() -> dict:
    from .reminder_integration import run_reminder_cycle
    return run_reminder_cycle(reconcile=True)


# task name -> what it runs. The schedule lives in the Worker (cloudflare/wrangler.jsonc).
TASKS: dict[str, Callable[[], dict]] = {
    # Was APScheduler's 5-minute "poll-pending-invites" job. Also escalates invites past their
    # deadline, which replaces the per-invite "escalate-invite-<id>" date jobs.
    "poll-invites": _poll_invites,
    # Was `manage.py run_shoot_reminders --loop` (never deployed on Railway; returns
    # {"status": "disabled"} until SHOOT_REMINDERS_ENABLED=true).
    "shoot-reminders": _shoot_reminders,
    "reconcile-reminders": _reconcile_reminders,
}


class TaskBusy(Exception):
    pass


def _state_dir() -> str:
    return os.getenv("CRON_LOCK_DIR") or tempfile.gettempdir()


def _try_lock(task: str):
    """Take the task's lock without waiting; returns the open handle, or raises TaskBusy."""
    handle = open(os.path.join(_state_dir(), f"scheduler-cron-{task}.lock"), "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise TaskBusy(task) from None
    return handle


def _unlock(handle) -> None:
    fcntl.flock(handle, fcntl.LOCK_UN)
    handle.close()


@contextmanager
def _task_lock(task: str):
    handle = _try_lock(task)
    try:
        yield
    finally:
        _unlock(handle)


# --- last run of each task, for /healthz (one small JSON file shared by every gunicorn worker) ---

def _status_path() -> str:
    return os.path.join(_state_dir(), "scheduler-cron-status.json")


def _record(task: str, status: str, seconds: float) -> None:
    path = _status_path()
    with open(path + ".lock", "w") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data[task] = {"status": status, "seconds": round(seconds, 1),
                      "finished": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)


def last_runs() -> dict:
    """{task: {"status": "ok"|"error", "seconds": n, "finished": iso}} since this container started."""
    try:
        with open(_status_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _execute(task: str) -> dict:
    started = time.monotonic()
    try:
        result = TASKS[task]()
    except Exception:
        _record(task, "error", time.monotonic() - started)
        raise
    seconds = time.monotonic() - started
    _record(task, "ok", seconds)
    logger.info("cron %s finished in %.3fs: %s", task, seconds, (result or {}).get("status"))
    return {"task": task, "seconds": round(seconds, 3), "result": result}


def run_task(task: str) -> dict:
    """Run one tick of `task` and wait for it. Raises KeyError (unknown task) or TaskBusy (already running)."""
    TASKS[task]  # unknown task -> KeyError before taking a lock
    with _task_lock(task):
        return _execute(task)


def start_task(task: str) -> threading.Thread:
    """Start one tick of `task` in the background and return at once (the Worker's cron can't wait
    minutes for a Google Calendar round per invite). Raises KeyError or TaskBusy like run_task."""
    TASKS[task]
    handle = _try_lock(task)

    def work():
        from django.db import connections
        try:
            _execute(task)
        except Exception:  # noqa: BLE001
            logger.exception("cron %s failed", task)
        finally:
            connections.close_all()
            _unlock(handle)

    thread = threading.Thread(target=work, name=f"cron-{task}", daemon=True)
    thread.start()
    return thread

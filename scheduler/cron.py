"""
Timed jobs run from outside the web process (SCHEDULER_JOBS=external).

On Cloudflare there is no always-on process to host APScheduler, so the Worker's Cron Triggers call
POST /internal/cron/<task>/ with the X-Cron-Secret header. Each task is one bounded tick of work that
already exists in the app; nothing here decides anything new.

Only one run of a task happens at a time (a file lock shared by every gunicorn worker in the
container): a tick that arrives while the previous one is still running is skipped, not queued.
"""
from __future__ import annotations

import fcntl
import logging
import os
import tempfile
import time
from contextlib import contextmanager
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


@contextmanager
def _task_lock(task: str):
    lock_dir = os.getenv("CRON_LOCK_DIR") or tempfile.gettempdir()
    path = os.path.join(lock_dir, f"scheduler-cron-{task}.lock")
    with open(path, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TaskBusy(task) from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def run_task(task: str) -> dict:
    """Run one tick of `task`. Raises KeyError (unknown task) or TaskBusy (already running)."""
    func = TASKS[task]
    started = time.monotonic()
    with _task_lock(task):
        result = func()
    seconds = round(time.monotonic() - started, 3)
    logger.info("cron %s finished in %.3fs: %s", task, seconds, (result or {}).get("status"))
    return {"task": task, "seconds": seconds, "result": result}

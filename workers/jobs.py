"""Every background job, run once per call: for hosts with no always-on worker (Render's free plan).

    run_due()   alert runner tick, then "still below" reminders and the Sunday shop report when their own
                interval has passed since this process last ran them

The webhook server's /tasks/tick calls this (an outside cron calls /tasks/tick). Each job is safe to run late
or twice: due alerts are "next_run_at <= now", reminders have cooldowns, and the weekly report is sent once
per shop per week (report_runs). Locally, the loops (python -m workers.alert_runner, the bridge's threads) do
the same work; don't run both against one database.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger(__name__)


@dataclass
class Job:
    name: str
    every_s: float                  # minimum seconds between runs in this process (0 = every call)
    run: Callable[[], int]          # returns how many messages it sent, for the log
    last_run: Optional[float] = None


def _alerts() -> int:
    from workers.alert_runner import tick
    fired = tick()
    for f in fired:
        print(f"[tick] alert {f.alert_id} -> {f.recipients} recipient(s): {f.text}", flush=True)
    return len(fired)


def _reminders() -> int:
    from workflows.alerts import reminders
    return len(reminders.run_once())


def _weekly_report() -> int:
    from workflows.inventory import weekly_report
    sent = weekly_report.run_once()
    for shop, n in sent.items():
        print(f"[tick] weekly report {shop}: sent to {n} owner(s)", flush=True)
    return sum(sent.values())


def default_jobs() -> list[Job]:
    from workflows.alerts.reminders import CHECK_S as REMINDER_S
    from workflows.inventory.weekly_report import CHECK_S as REPORT_S
    return [Job("alerts", 0, _alerts), Job("reminders", REMINDER_S, _reminders),
            Job("weekly_report", REPORT_S, _weekly_report)]


_jobs: Optional[list[Job]] = None


def run_due(jobs: Optional[list[Job]] = None, clock: Callable[[], float] = time.monotonic) -> dict[str, int]:
    """Run the jobs that are due; {job name: messages sent}. One job failing never stops the others."""
    global _jobs
    if jobs is None:
        _jobs = _jobs or default_jobs()
        jobs = _jobs
    ran = {}
    for job in jobs:
        now = clock()
        if job.last_run is not None and now - job.last_run < job.every_s:
            continue
        job.last_run = now
        try:
            ran[job.name] = job.run()
        except Exception:
            log.exception("job %s failed", job.name)
            ran[job.name] = -1
    return ran

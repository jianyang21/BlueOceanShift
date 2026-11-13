"""When a scheduled alert should fire next (alerts.next_run_at). The cron strings come from ScheduledRule."""
from __future__ import annotations

from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from croniter import croniter

from workflows.alerts.models import Frequency, ScheduledRule


def next_run(rule: ScheduledRule, after: datetime) -> Optional[datetime]:
    """The next firing strictly after `after`, in the rule's timezone. For "once": run_at itself
    (even if it's already past: then the runner fires it on its next tick)."""
    tz = ZoneInfo(rule.timezone)
    if rule.frequency is Frequency.once:
        run_at = rule.run_at
        return run_at.replace(tzinfo=tz) if run_at and run_at.tzinfo is None else run_at
    return croniter(rule.cron, after.astimezone(tz)).get_next(datetime)

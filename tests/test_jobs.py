"""Offline: workers/jobs.py runs each background job when its interval has passed; failures stay isolated."""
from workers.jobs import Job, run_due


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def counting(name, every_s, result=1):
    calls = []

    def run():
        calls.append(name)
        if isinstance(result, Exception):
            raise result
        return result
    return Job(name, every_s, run), calls


def test_every_job_runs_on_the_first_call():
    a, _ = counting("alerts", 0)
    r, _ = counting("reminders", 900, result=2)
    assert run_due([a, r], clock=Clock()) == {"alerts": 1, "reminders": 2}


def test_jobs_wait_for_their_interval():
    clock = Clock()
    a, alerts = counting("alerts", 0)
    r, reminders = counting("reminders", 900)
    run_due([a, r], clock=clock)
    clock.t += 840                                   # a 14-minute cron
    assert run_due([a, r], clock=clock) == {"alerts": 1}
    clock.t += 840
    assert run_due([a, r], clock=clock) == {"alerts": 1, "reminders": 1}
    assert (len(alerts), len(reminders)) == (3, 2)


def test_one_job_failing_doesnt_stop_the_others():
    bad, _ = counting("alerts", 0, result=RuntimeError("db down"))
    good, calls = counting("weekly_report", 300)
    assert run_due([bad, good], clock=Clock()) == {"alerts": -1, "weekly_report": 1}
    assert calls == ["weekly_report"]


def test_default_jobs():
    from workers.jobs import default_jobs
    assert [j.name for j in default_jobs()] == ["alerts", "reminders", "weekly_report"]

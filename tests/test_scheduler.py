"""The scheduler's one promise: a full interval between the end of one tick
and the start of the next, the first gap included."""

import datetime
import time
from collections.abc import Iterator
from typing import Any

import pytest
import schedule

from delta_neutral_alpha import scheduler
from delta_neutral_alpha.config import MIN_TICK_SECONDS

INTERVAL = datetime.timedelta(seconds=MIN_TICK_SECONDS)
# Long enough that a gap counted from the tick's start falls short of one
# counted from its end, whatever the clock's resolution.
TICK_DURATION_S = 0.01


class StopLoop(Exception):
    """Ends `Scheduler.schedule`'s endless loop at its first pass."""


class StubBot:
    def __init__(self) -> None:
        self.returned_at: datetime.datetime | None = None

    def do_fusion(self) -> None:
        time.sleep(TICK_DURATION_S)
        self.returned_at = datetime.datetime.now()


@pytest.fixture(autouse=True)
def clear_jobs() -> Iterator[None]:
    """`Scheduler` registers on `schedule`'s module-level default scheduler."""
    schedule.clear()
    yield
    schedule.clear()


def stop(*_args: Any, **_kwargs: Any) -> None:
    raise StopLoop


def assert_next_tick_a_full_interval_after(job: schedule.Job, bot: StubBot) -> None:
    assert bot.returned_at is not None
    assert job.next_run is not None
    assert job.next_run >= bot.returned_at + INTERVAL


def test_each_tick_comes_a_full_interval_after_the_previous_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scheduler.schedule, "run_pending", stop)
    bot = StubBot()
    with pytest.raises(StopLoop):
        scheduler.Scheduler(bot, MIN_TICK_SECONDS).schedule()  # type: ignore[arg-type]

    [job] = schedule.get_jobs()
    assert_next_tick_a_full_interval_after(job, bot)

    # A later tick, as `run_pending` runs it.
    job.run()
    assert_next_tick_a_full_interval_after(job, bot)

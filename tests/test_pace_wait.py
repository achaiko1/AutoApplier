"""The per-browser pace wait must never go negative: time.sleep() raises ValueError on a negative
length, which crashed an apply worker when the pace window ran out between the check and the sleep."""
import time

from job_agent.pipeline import pace_wait


def test_pace_window_passed_between_check_and_sleep_gives_zero():
    # pace of 120 s, last application started 120.5 s ago: the window has just closed
    assert pace_wait(120.0, 1000.0, now=1120.5) == 0.0
    time.sleep(min(5.0, pace_wait(120.0, 1000.0, now=1120.5)))  # must not raise


def test_pace_wait_inside_window_and_off():
    assert pace_wait(120.0, 1000.0, now=1100.0) == 20.0
    assert pace_wait(0.0, 1000.0, now=1100.0) == 0.0   # no pace set
    assert pace_wait(120.0, 0.0, now=1100.0) == 0.0    # nothing started yet

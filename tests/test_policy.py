from itertools import permutations

import pytest

from cliproxy_priority.policy import HOUR, MAX_AGE, Quota, Window, priorities

NOW = 1800000000


def quota(weekly=20, short=2, used=40, age=0):
    return Quota(NOW - age, Window(NOW + short * HOUR, used), Window(NOW + weekly * HOUR, used))


def test_week_then_short_then_tie():
    rows = {"a": quota(10, 4), "b": quota(20, 1), "c": quota(10, 2), "d": quota(10, 2)}
    for order in permutations(rows.items()):
        assert priorities(dict(order), NOW, -5) == {"a": -3, "b": -4, "c": -2, "d": -2}


@pytest.mark.parametrize(
    "bad",
    [
        quota(age=MAX_AGE),
        quota(0),
        quota(short=0),
        quota(169),
        quota(short=6),
        quota(used=-1),
        quota(used=float("nan")),
        quota(age=-120),
        None,
    ],
)
def test_bad_quota_never_promoted(bad):
    assert priorities({"a": bad, "b": quota()}, NOW, -5) == {"a": -5, "b": -4}


def test_known_exhaustion_and_unknown():
    assert priorities({"a": quota(1, used=100), "b": None, "c": quota()}, NOW, -5) == {
        "a": -6,
        "b": -5,
        "c": -4,
    }
    assert priorities({"a": quota(1, used=100), "b": None}, NOW, -5) == {"a": -5, "b": -5}


def test_either_window_can_exhaust():
    for q in (
        Quota(NOW, Window(NOW + 10, 100), Window(NOW + 20, 50)),
        Quota(NOW, Window(NOW + 10, 30), Window(NOW + 20, 100)),
        Quota(NOW, Window(NOW + 10, 0), Window(NOW + 20, 0), True),
    ):
        assert priorities({"a": q, "b": quota()}, NOW, 0)["a"] < 0

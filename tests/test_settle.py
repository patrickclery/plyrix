"""Settler: the quiet period and the max wait, with a fake clock."""

from plyrix.settle import Breaker, Settler

A = b"/lib/A"
B = b"/lib/B"


def settler() -> Settler:
    return Settler(quiet=10, max_wait=600)


def test_a_folder_touched_once_is_due_after_the_quiet_time() -> None:
    s = settler()
    s.changed(A, 0)
    assert s.due(9.9) == []
    assert s.due(10) == [A]


def test_a_folder_touched_again_waits_again() -> None:
    s = settler()
    s.changed(A, 0)
    s.changed(A, 8)
    assert s.due(17.9) == []
    assert s.due(18) == [A]


def test_a_folder_that_never_goes_quiet_is_due_at_max_wait() -> None:
    s = settler()
    now = 0.0
    while now < 600:
        s.changed(A, now)
        assert s.due(now) == []
        now += 5
    assert s.due(600) == [A]


def test_a_folder_touched_after_it_was_due_starts_fresh() -> None:
    s = settler()
    s.changed(A, 0)
    assert s.due(10) == [A]
    s.changed(A, 700)
    assert s.due(709) == []
    assert s.due(710) == [A]


def test_two_folders_are_independent() -> None:
    s = settler()
    s.changed(A, 0)
    s.changed(B, 6)
    assert s.due(10) == [A]
    assert s.due(15.9) == []
    assert s.due(16) == [B]


def test_due_is_sorted_and_forgets_what_it_returned() -> None:
    s = settler()
    s.changed(B, 0)
    s.changed(A, 0)
    assert s.due(10) == [A, B]
    assert s.due(1000) == []


def test_the_breaker_opens_past_200_folders_within_600_seconds() -> None:
    breaker = Breaker()
    assert breaker.settled(200, 0) is False
    assert breaker.is_open is False
    assert breaker.settled(1, 1) is True
    assert breaker.is_open is True

    # Settles older than the window no longer count; one at exactly the window's edge still does.
    slid = Breaker()
    assert slid.settled(150, 0) is False
    assert slid.settled(51, 601) is False
    edge = Breaker()
    assert edge.settled(150, 0) is False
    assert edge.settled(51, 600) is True


def test_a_batch_past_the_limit_opens_the_breaker_alone() -> None:
    assert Breaker().settled(201, 0) is True


def test_the_breaker_closes_after_60_quiet_seconds_and_returns_the_storm_start() -> None:
    breaker = Breaker()
    assert breaker.settled(201, 5) is True
    breaker.activity(10)
    breaker.activity(50)
    assert breaker.recovered(109) is None
    assert breaker.is_open is True
    assert breaker.recovered(110) == 5
    assert breaker.is_open is False
    assert breaker.recovered(111) is None


def test_the_storm_starts_at_the_earliest_settle_still_in_the_window() -> None:
    breaker = Breaker()
    breaker.settled(100, 0)
    breaker.settled(100, 700)
    assert breaker.settled(101, 750) is True
    assert breaker.recovered(750 + 60) == 700


def test_a_closed_breaker_never_recovers() -> None:
    breaker = Breaker()
    breaker.activity(5)
    assert breaker.recovered(1000) is None
    breaker.settled(10, 0)
    assert breaker.recovered(1000) is None
    assert breaker.is_open is False


def test_a_closed_breaker_counts_a_storm_again_from_nothing() -> None:
    breaker = Breaker()
    breaker.settled(201, 0)
    assert breaker.recovered(60) == 0
    assert breaker.settled(200, 61) is False
    assert breaker.settled(1, 62) is True

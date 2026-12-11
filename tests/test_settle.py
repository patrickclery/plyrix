"""Settler: the quiet period and the max wait, with a fake clock."""

from plyrix.settle import Settler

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

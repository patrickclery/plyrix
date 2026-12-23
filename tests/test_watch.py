"""The watcher core with fake events and a fake clock: no inotify, no child, no guard."""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest
import watchfiles

from conftest import CANARY, RunCli, copy_track, state_db_path
from plyrix import arrivals, cli, health, lidarr, spool, watch

Batch = list[bytes]


def added(batches: Iterable[Batch]) -> Iterator[list[watch.Event]]:
    """Wrap each path of each batch as an added event, so it always counts as a change."""
    for batch in batches:
        yield [watch.Event(path, "added") for path in batch]


def lib_of(tmp_path: Path) -> Path:
    lib = tmp_path / "lib"
    lib.mkdir(exist_ok=True)
    return lib


def options(tmp_path: Path, settle: float = 10, max_wait: float = 600) -> watch.Options:
    return watch.Options(
        root=os.fsencode(lib_of(tmp_path)),
        spool_dir=tmp_path / "spool",
        settle=settle,
        max_wait=max_wait,
        verbose=False,
    )


def test_the_drain_child_does_not_import_a_plyrix_from_the_working_directory(
    tmp_path: Path,
) -> None:
    shadow = tmp_path / "shadow" / "plyrix"
    shadow.mkdir(parents=True)
    (shadow / "__init__.py").write_text("raise SystemExit(99)\n")
    command = watch.drain_command(options(tmp_path))
    assert command[:3] == [sys.executable, "-P", "-m"]
    # Only the verb changes, so the interpreter flags and module are the ones the watcher uses.
    command = command[: command.index("drain")] + ["--help"]

    proc = subprocess.run(command, cwd=shadow.parent, capture_output=True, check=False, timeout=60)

    assert proc.returncode == 0, proc.stderr.decode()


def test_the_retry_child_is_a_refresh_only_drain(tmp_path: Path) -> None:
    opts = options(tmp_path)

    retry = watch.drain_command(opts, refresh_only=True)

    assert retry == [*watch.drain_command(opts), "--refresh-only"]
    assert retry[0] == sys.executable
    assert retry[retry.index("-m") + 1 :][:2] == ["plyrix", "drain"]


class Recorder:
    def __init__(self) -> None:
        self.ticks: list[float] = []
        self.shut = 0

    def tick(self, now: float) -> None:
        self.ticks.append(now)

    def shutdown(self) -> None:
        self.shut += 1


def drive(
    opts: watch.Options,
    events: Iterable[Batch],
    *,
    stop: threading.Event | None = None,
    ticker: watch.Ticker | None = None,
    step: float = 1.0,
) -> tuple[list[str], list[str]]:
    """Run the loop over events with a clock that moves step per batch; return (said, warned)."""
    moments = iter(float(n) * step for n in range(100_000))
    said: list[str] = []
    warned: list[str] = []
    watch.run(
        opts,
        events=added(events),
        clock=lambda: next(moments),
        stop=stop or threading.Event(),
        say=said.append,
        warn=warned.append,
        tickers=() if ticker is None else (ticker,),
    )
    return said, warned


def queued(opts: watch.Options) -> list[lidarr.Event]:
    found = [lidarr.parse(spool.read(path)) for path in spool.entries(opts.spool_dir)]
    return [event for event in found if event is not None]


def b(path: Path) -> bytes:
    return os.fsencode(path)


def quiet(n: int = 12) -> list[Batch]:
    return [[] for _ in range(n)]


def test_an_audio_change_then_quiet_queues_one_whole_folder_entry(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    tracks = [copy_track(lib, "A/B", name) for name in ("1.flac", "2.flac")]
    opts = options(tmp_path)
    drive(opts, [[b(tracks[0])], *quiet()])
    events = queued(opts)
    assert len(events) == 1
    assert events[0].type == lidarr.ALBUM_DOWNLOAD
    assert events[0].added == ()
    assert events[0].artist_path == str(lib / "A" / "B")


def test_the_drain_runs_the_queued_folder_with_or_without_a_path_map(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "A/B", "1.flac")
    opts = options(tmp_path)
    drive(opts, [[b(track)], *quiet()])
    (event,) = queued(opts)
    assert lidarr.album_folders(event) == [str(lib / "A" / "B")]
    mapped = lidarr.parse_path_map([f"/music={lib}"])
    moved = lidarr.Event(event.type, (), (), "/music/A/B", event.album_id)
    assert lidarr.album_folders(moved, mapped) == [str(lib / "A" / "B")]


def test_a_folder_of_thousands_of_tracks_queues_an_entry_the_drain_can_read(
    tmp_path: Path,
) -> None:
    lib = lib_of(tmp_path)
    folder = lib / "Singles"
    folder.mkdir()
    for n in range(5000):
        (folder / f"{n:05d}-{'x' * 200}.flac").write_bytes(b"")
    opts = options(tmp_path)
    drive(opts, [[b(folder / f"{0:05d}-{'x' * 200}.flac")], *quiet()])
    (entry,) = spool.entries(opts.spool_dir)
    assert entry.stat().st_size < spool.MAX_BYTES // 100
    assert [event.artist_path for event in queued(opts)] == [str(folder)]


def test_nothing_is_queued_before_the_quiet_time(tmp_path: Path) -> None:
    track = copy_track(lib_of(tmp_path), "A/B", "1.flac")
    opts = options(tmp_path)
    drive(opts, [[b(track)], *quiet(9)])
    assert queued(opts) == []


def test_non_audio_changes_queue_nothing(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "A/B", "1.flac")
    others = [
        track.with_suffix(".lrc"),
        track.parent / ".plyrix-0123abcd.part",
        track.parent / "cover.jpg",
    ]
    for other in others:
        other.write_bytes(b"x")
    opts = options(tmp_path)
    drive(opts, [[b(other) for other in others], *quiet()])
    assert queued(opts) == []


def test_a_folder_event_queues_each_subfolder_holding_audio(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    copy_track(lib, "Artist/One", "1.flac")
    copy_track(lib, "Artist/Two", "1.flac")
    (lib / "Artist" / "Scans").mkdir()
    (lib / "Artist" / "Scans" / "cover.jpg").write_bytes(b"x")
    opts = options(tmp_path)
    drive(opts, [[b(lib / "Artist")], *quiet()])
    assert sorted(event.artist_path for event in queued(opts)) == [
        str(lib / "Artist" / "One"),
        str(lib / "Artist" / "Two"),
    ]


def test_a_tree_arrival_queues_an_event_with_no_tracks(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    for n in range(201):
        copy_track(lib, f"Big/{n:03d}", "1.flac")
    opts = options(tmp_path)
    drive(opts, [[b(lib / "Big")], *quiet()])
    events = queued(opts)
    assert len(events) == 1
    assert list(events[0].added) == []
    assert events[0].artist_path == str(lib / "Big")


def test_an_excluded_folder_is_never_queued(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "Podcasts/Show", "1.flac")
    opts = watch.Options(
        root=b(lib),
        spool_dir=tmp_path / "spool",
        settle=10,
        max_wait=600,
        verbose=False,
        excludes=("Podcasts",),
    )
    drive(opts, [[b(track), b(lib / "Podcasts")], *quiet()])
    assert queued(opts) == []


def test_a_changed_track_queues_its_folder_again(tmp_path: Path) -> None:
    track = copy_track(lib_of(tmp_path), "A/B", "1.flac")
    opts = options(tmp_path)
    drive(opts, [[b(track)], *quiet(), [b(track)], *quiet()])
    assert len(queued(opts)) == 2


def test_a_vanished_folder_queues_nothing(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "A/B", "1.flac")
    opts = options(tmp_path)
    events: list[Batch] = [[b(track)]]

    def gone() -> Iterator[Batch]:
        yield from events
        shutil.rmtree(lib / "A")
        yield from quiet()

    drive(opts, gone())
    assert queued(opts) == []


def test_a_path_outside_the_root_queues_nothing(tmp_path: Path) -> None:
    elsewhere = copy_track(tmp_path / "other", "A", "1.flac")
    opts = options(tmp_path)
    drive(opts, [[b(elsewhere)], *quiet()])
    assert queued(opts) == []


def test_stop_ends_the_loop_and_shuts_the_ticker_down(tmp_path: Path) -> None:
    stop = threading.Event()
    ticker = Recorder()
    seen = 0

    def events() -> Iterator[Batch]:
        nonlocal seen
        for n in range(1000):
            seen += 1
            if n == 3:
                stop.set()
            yield []

    drive(options(tmp_path), events(), stop=stop, ticker=ticker)
    assert seen == 4
    assert len(ticker.ticks) == 4
    assert ticker.shut == 1


def test_the_ticker_is_shut_down_when_the_events_fail(tmp_path: Path) -> None:
    ticker = Recorder()

    def events() -> Iterator[Batch]:
        yield []
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        drive(options(tmp_path), events(), ticker=ticker)
    assert ticker.shut == 1


def test_a_spool_write_failure_warns_and_the_loop_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = lib_of(tmp_path)
    first = copy_track(lib, "A/One", "1.flac")
    second = copy_track(lib, "A/Two", "1.flac")
    opts = options(tmp_path)
    real_put = spool.put
    calls = 0

    def put(directory: Path, fields: dict[str, str]) -> Path:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise spool.SpoolError("no")
        if calls == 2:
            raise OSError("full")
        return real_put(directory, fields)

    monkeypatch.setattr(spool, "put", put)
    third = copy_track(lib, "A/Three", "1.flac")
    _, warned = drive(opts, [[b(first), b(second), b(third)], *quiet()])
    assert len(warned) == 2
    assert all("lidarr_spool (PLYRIX_LIDARR_SPOOL)" in line for line in warned)
    assert all(str(lib) not in line and "flac" not in line for line in warned)
    # The folders are queued in sorted order, so the third one is the one that gets through.
    assert [event.artist_path for event in queued(opts)] == [str(lib / "A" / "Two")]


def test_verbose_says_it_is_watching_once_and_what_it_queued(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "A/B", "1.flac")
    opts = watch.Options(
        root=b(lib), spool_dir=tmp_path / "spool", settle=10, max_wait=600, verbose=True
    )
    said, _ = drive(opts, [[b(track)], *quiet()])
    assert said == ["plyrix: watching music_root (PLYRIX_MUSIC_ROOT)", "queued A/B"]


def test_the_verbose_queued_line_cannot_drive_the_terminal(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "A\x1b[2JB", "1.flac")
    opts = watch.Options(
        root=b(lib), spool_dir=tmp_path / "spool", settle=10, max_wait=600, verbose=True
    )
    said, _ = drive(opts, [[b(track)], *quiet()])
    assert len(said) == 2
    assert said[1].isascii()
    assert "\x1b" not in said[1]
    assert said[1] == "queued A\\x1b[2JB"


class WaitingStop(threading.Event):
    """An event whose wait never sleeps, and which brings a folder back on its second wait."""

    def __init__(self, bring_back: Path | None) -> None:
        super().__init__()
        self.bring_back = bring_back
        self.timeouts: list[float | None] = []
        # How many waits had passed when each watch started.
        self.marks: list[int] = []

    def waits(self) -> list[float]:
        """Return the seconds waited before each watch start that waited at all.

        A wait is taken in ticks, so the ticks between two starts add up to the one wait.
        """
        bounds = [*self.marks, len(self.timeouts)]
        sums = [
            sum(t or 0.0 for t in self.timeouts[a:b])
            for a, b in zip(bounds, bounds[1:], strict=False)
        ]
        return [seconds for seconds in sums if seconds]

    def wait(self, timeout: float | None = None) -> bool:
        self.timeouts.append(timeout)
        if self.bring_back is not None and len(self.timeouts) == 2:
            self.bring_back.mkdir()
        return self.is_set()


class Fake:
    """A stand-in for watchfiles.watch: each call plays the next script, then stops the loop."""

    def __init__(
        self, stop: threading.Event, *scripts: Callable[[], Iterator[set[tuple[object, str]]]]
    ):
        self.stop = stop
        self.scripts = list(scripts)
        self.calls = 0

    def __call__(self, root: str, **kwargs: object) -> Iterator[set[tuple[object, str]]]:
        assert kwargs["watch_filter"] is None
        self.calls += 1
        if isinstance(self.stop, WaitingStop):
            self.stop.marks.append(len(self.stop.timeouts))
        if not self.scripts:
            self.stop.set()
            return iter(())
        return self.scripts.pop(0)()


class Moving:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_a_non_utf8_name_restarts_the_watch_with_one_warning(tmp_path: Path) -> None:
    stop = WaitingStop(None)
    clock = Moving()
    warned: list[str] = []
    root = b(lib_of(tmp_path))

    def bad() -> Iterator[set[tuple[object, str]]]:
        yield {(watchfiles.Change.added, os.fsdecode(root) + "/a.flac")}
        raise RuntimeError("Unable to decode path")

    def later() -> Iterator[set[tuple[object, str]]]:
        clock.now = 10
        raise RuntimeError("Unable to decode path")
        yield set()

    def much_later() -> Iterator[set[tuple[object, str]]]:
        clock.now = 100
        raise RuntimeError("Unable to decode path")
        yield set()

    fake = Fake(stop, bad, later, much_later)
    batches = list(watch.inotify_batches(root, stop, warned.append, watch_fn=fake, clock=clock))
    assert [batch for batch in batches if batch] == [[watch.Event(root + b"/a.flac", "added")]]
    assert fake.calls == 4
    assert len(warned) == 2
    assert all("UTF-8" in line for line in warned)
    assert all(os.fsdecode(root) not in line and "a.flac" not in line for line in warned)


def test_a_folder_the_user_cannot_read_does_not_stop_the_watch(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    lib = lib_of(tmp_path)
    locked = lib / "lost+found"
    locked.mkdir(mode=0o000)
    stop = threading.Event()
    try:
        batches = watch.inotify_batches(b(lib), stop, lambda line: None)
        assert next(batches) == []
        stop.set()
        assert list(batches) == []
    finally:
        locked.chmod(0o700)


def test_the_watch_asks_watchfiles_to_skip_folders_it_cannot_read(tmp_path: Path) -> None:
    stop = threading.Event()
    seen: dict[str, object] = {}

    def fake(root: str, **kwargs: object) -> Iterator[set[tuple[object, str]]]:
        seen.update(kwargs)
        stop.set()
        return iter(())

    list(watch.inotify_batches(b(lib_of(tmp_path)), stop, lambda line: None, watch_fn=fake))
    assert seen["ignore_permission_denied"] is True


def test_the_inotify_limit_degrades_to_scanning_and_names_the_sysctl(tmp_path: Path) -> None:
    root = b(lib_of(tmp_path))
    at_start = threading.Event()
    degraded: list[str] = []

    def full() -> Iterator[set[tuple[object, str]]]:
        raise OSError("OS file watch limit reached")
        yield set()

    fake = Fake(at_start, full, full)
    warned: list[str] = []
    batches = list(
        watch.inotify_batches(
            root, at_start, warned.append, watch_fn=fake, on_degraded=lambda: degraded.append("x")
        )
    )
    assert batches == []
    assert fake.calls == 1
    assert degraded == ["x"]

    mid_run = threading.Event()
    later: list[str] = []

    def one_batch_then_full() -> Iterator[set[tuple[object, str]]]:
        yield {(watchfiles.Change.added, os.fsdecode(root) + "/a.flac")}
        raise RuntimeError("error in underlying watcher: OS file watch limit reached")

    fake = Fake(mid_run, one_batch_then_full, one_batch_then_full)
    batches = list(
        watch.inotify_batches(
            root, mid_run, warned.append, watch_fn=fake, on_degraded=lambda: later.append("x")
        )
    )
    assert batches == [[watch.Event(root + b"/a.flac", "added")]]
    assert fake.calls == 1
    assert later == ["x"]
    assert str(tmp_path) not in "".join(warned)


def test_two_other_watch_errors_in_a_row_degrade(tmp_path: Path) -> None:
    stop = WaitingStop(None)
    warned: list[str] = []
    degraded: list[str] = []

    def broken() -> Iterator[set[tuple[object, str]]]:
        raise OSError("Too many open files")
        yield set()

    fake = Fake(stop, broken, broken, broken)
    list(
        watch.inotify_batches(
            b(lib_of(tmp_path)),
            stop,
            warned.append,
            watch_fn=fake,
            on_degraded=lambda: degraded.append("x"),
        )
    )
    assert fake.calls == 2
    assert len(warned) == 1
    assert "retrying" in warned[0]
    assert degraded == ["x"]


def test_a_batch_between_two_other_watch_errors_keeps_the_watch_going(tmp_path: Path) -> None:
    stop = WaitingStop(None)
    degraded: list[str] = []
    root = b(lib_of(tmp_path))

    def broken() -> Iterator[set[tuple[object, str]]]:
        raise OSError("Too many open files")
        yield set()

    def works_then_breaks() -> Iterator[set[tuple[object, str]]]:
        yield {(watchfiles.Change.added, os.fsdecode(root) + "/a.flac")}
        raise OSError("Too many open files")

    fake = Fake(stop, broken, works_then_breaks, broken, broken)
    list(
        watch.inotify_batches(
            root, stop, lambda line: None, watch_fn=fake, on_degraded=lambda: degraded.append("x")
        )
    )
    # An error, a batch, then two in a row: the batch cleared the first, so only the pair degrades.
    assert fake.calls == 3
    assert degraded == ["x"]


class TicksThenStops(threading.Event):
    """An event whose wait never sleeps, and which sets itself after a number of waits."""

    def __init__(self, waits: int) -> None:
        super().__init__()
        self.left = waits

    def wait(self, timeout: float | None = None) -> bool:
        self.left -= 1
        if self.left <= 0:
            self.set()
        return self.is_set()


def test_a_degraded_watcher_keeps_ticking_and_scanning(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    copy_track(lib, "Artist/Album")
    opts = replace(options(tmp_path, settle=2), poll_interval=60.0)
    status = watch.Status(started_at=time.time(), mode="degraded")
    stop = TicksThenStops(20)
    recorder = Recorder()
    moments = iter(float(n) for n in range(1000))
    watch.run(
        opts,
        events=watch.idle_batches(stop),
        clock=lambda: next(moments),
        stop=stop,
        say=lambda line: None,
        warn=lambda line: None,
        tickers=(recorder,),
        status=status,
    )
    assert len(recorder.ticks) >= 10
    assert recorder.shut == 1
    assert [event.artist_path for event in queued(opts)] == [str(lib / "Artist" / "Album")]
    assert status.mode == "degraded"


def full_mountinfo(folder: Path) -> str:
    return mountinfo_for(folder, "ext4")


def test_a_library_above_nine_tenths_of_the_limit_starts_degraded_and_names_the_sysctl(
    tmp_path: Path,
) -> None:
    lib = lib_of(tmp_path)
    opts = options(tmp_path)

    def count(root: bytes) -> int:
        assert root == opts.root
        return 10

    start = watch.start_mode(opts, mountinfo=full_mountinfo(lib), limit=10, count=count)
    assert start.mode == "degraded"
    assert start.line is None
    assert start.problem is not None
    assert "fs.inotify.max_user_watches" in start.problem
    assert "watch_poll_interval (PLYRIX_WATCH_POLL_INTERVAL)" in start.problem
    assert str(tmp_path) not in start.problem

    nine = watch.start_mode(opts, mountinfo=full_mountinfo(lib), limit=10, count=lambda root: 9)
    assert nine == watch.Start("inotify", None, None)
    unknown = watch.start_mode(opts, mountinfo=full_mountinfo(lib), limit=None, count=count)
    assert unknown == watch.Start("inotify", None, None)


def test_a_degrade_at_start_does_not_count_folders_when_the_limit_is_unknown(
    tmp_path: Path,
) -> None:
    def boom(root: bytes) -> int:
        raise AssertionError("counted with no limit to compare with")

    opts = options(tmp_path)
    start = watch.start_mode(opts, mountinfo="", limit=None, count=boom)
    assert start.mode == "inotify"


def test_another_watcher_error_is_not_blamed_on_a_file_name(tmp_path: Path) -> None:
    stop = WaitingStop(None)
    warned: list[str] = []

    def broken() -> Iterator[set[tuple[object, str]]]:
        raise RuntimeError("error in underlying watcher")
        yield set()

    fake = Fake(stop, broken)
    list(watch.inotify_batches(b(lib_of(tmp_path)), stop, warned.append, watch_fn=fake))
    assert len(warned) == 1
    assert "UTF-8" not in warned[0]
    assert "underlying" not in warned[0]


def test_a_dying_watch_restarts_after_a_doubling_wait_that_a_clean_batch_resets(
    tmp_path: Path,
) -> None:
    stop = WaitingStop(None)
    root = b(lib_of(tmp_path))

    def broken() -> Iterator[set[tuple[object, str]]]:
        raise RuntimeError("error in underlying watcher")
        yield set()

    def works_then_breaks() -> Iterator[set[tuple[object, str]]]:
        yield {(watchfiles.Change.added, os.fsdecode(root) + "/a.flac")}
        raise RuntimeError("error in underlying watcher")

    fake = Fake(stop, broken, broken, broken, works_then_breaks)
    list(watch.inotify_batches(root, stop, lambda line: None, watch_fn=fake))
    assert stop.waits() == [1.0, 2.0, 4.0, 1.0]


def test_a_quiet_tick_right_after_a_restart_does_not_reset_the_wait(tmp_path: Path) -> None:
    stop = WaitingStop(None)
    clock = Moving()

    def ticks_then_breaks() -> Iterator[set[tuple[object, str]]]:
        yield set()
        raise RuntimeError("Unable to decode path")

    fake = Fake(stop, *[ticks_then_breaks] * 4)
    list(
        watch.inotify_batches(
            b(lib_of(tmp_path)), stop, lambda line: None, watch_fn=fake, clock=clock
        )
    )
    assert stop.waits() == [1.0, 2.0, 4.0, 8.0]


def test_a_watch_that_has_run_for_a_while_resets_the_wait_on_a_quiet_tick(tmp_path: Path) -> None:
    stop = WaitingStop(None)
    clock = Moving()

    def broken() -> Iterator[set[tuple[object, str]]]:
        raise RuntimeError("error in underlying watcher")
        yield set()

    def long_quiet_then_breaks() -> Iterator[set[tuple[object, str]]]:
        yield set()
        clock.now += 31
        yield set()
        raise RuntimeError("error in underlying watcher")

    fake = Fake(stop, broken, broken, long_quiet_then_breaks)
    list(
        watch.inotify_batches(
            b(lib_of(tmp_path)), stop, lambda line: None, watch_fn=fake, clock=clock
        )
    )
    assert stop.waits() == [1.0, 2.0, 1.0]


def test_the_wait_between_restarts_stops_doubling_at_a_minute(tmp_path: Path) -> None:
    stop = WaitingStop(None)

    def broken() -> Iterator[set[tuple[object, str]]]:
        raise RuntimeError("error in underlying watcher")
        yield set()

    fake = Fake(stop, *[broken] * 9)
    list(watch.inotify_batches(b(lib_of(tmp_path)), stop, lambda line: None, watch_fn=fake))
    assert stop.waits() == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]


def test_a_folder_deleted_mid_setup_restarts_without_saying_the_root_is_gone(
    tmp_path: Path,
) -> None:
    stop = WaitingStop(None)
    warned: list[str] = []

    def raced() -> Iterator[set[tuple[object, str]]]:
        raise FileNotFoundError("No path was found.")
        yield set()

    fake = Fake(stop, raced)
    list(watch.inotify_batches(b(lib_of(tmp_path)), stop, warned.append, watch_fn=fake))
    assert fake.calls == 2
    assert warned == []
    assert stop.waits() == [1.0]


def test_a_deleted_root_waits_and_restarts_the_watch(tmp_path: Path) -> None:
    root = lib_of(tmp_path)
    stop = WaitingStop(root)
    warned: list[str] = []

    def dies() -> Iterator[set[tuple[object, str]]]:
        shutil.rmtree(root)
        yield {(watchfiles.Change.deleted, str(root))}
        raise AssertionError("the watch was not given up on")

    def back() -> Iterator[set[tuple[object, str]]]:
        yield set()

    fake = Fake(stop, dies, back)
    batches = list(watch.inotify_batches(b(root), stop, warned.append, watch_fn=fake))
    # The deleted event, a tick for each half second of the 2 second wait, then the quiet tick.
    assert batches == [[watch.Event(b(root), "deleted")], *[[]] * 4, []]
    assert fake.calls == 3
    assert stop.waits() == [2.0]
    assert len(warned) == 1
    assert "music_root (PLYRIX_MUSIC_ROOT)" in warned[0]
    assert str(root) not in warned[0]


def test_a_missing_root_at_start_waits_too(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    stop = WaitingStop(root)
    warned: list[str] = []

    def missing() -> Iterator[set[tuple[object, str]]]:
        raise FileNotFoundError("No path was found.")
        yield set()

    def back() -> Iterator[set[tuple[object, str]]]:
        yield set()

    fake = Fake(stop, missing, back)
    batches = list(watch.inotify_batches(b(root), stop, warned.append, watch_fn=fake))
    assert batches == [[]] * 5
    assert root.is_dir()
    assert len(warned) == 1
    assert "music_root (PLYRIX_MUSIC_ROOT)" in warned[0]
    assert str(root) not in warned[0]


def health_options(tmp_path: Path, settle: float = 10, max_wait: float = 600) -> watch.Options:
    """Options with a health file under tmp_path, in the state folder's usual place."""
    return replace(
        options(tmp_path, settle, max_wait),
        health_path=tmp_path / "state" / "plyrix" / "watch-health.json",
    )


def write_health(path: Path, covered_until: float, *, caught_up: bool = True) -> None:
    snapshot = health.Snapshot(
        heartbeat=covered_until,
        started_at=covered_until,
        mode="inotify",
        covered_until=covered_until,
        caught_up=caught_up,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(health.payload(snapshot)))


def stored(path: Path) -> dict[str, object]:
    loaded = json.loads(path.read_text())
    assert isinstance(loaded, dict)
    return loaded


class AlbumLandsOnWait(WaitingStop):
    """A stop whose first wait is the watch being down: an album lands during it."""

    def __init__(self, land: Callable[[], None]) -> None:
        super().__init__(None)
        self.land = land

    def wait(self, timeout: float | None = None) -> bool:
        if not self.timeouts:
            self.land()
        return super().wait(timeout)


def test_a_watch_restart_freezes_covered_until_and_scans_again(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    opts = health_options(tmp_path)
    assert opts.health_path is not None
    covered = time.time() - 3600
    write_health(opts.health_path, covered)
    status = watch.Status(started_at=time.time(), covered_until=covered)
    seen: dict[str, object] = {}

    def land() -> None:
        copy_track(lib, "A/B", "1.flac")

    stop = AlbumLandsOnWait(land)

    def first() -> Iterator[set[tuple[object, str]]]:
        yield set()
        raise RuntimeError("Unable to decode path")

    def second() -> Iterator[set[tuple[object, str]]]:
        # The watch is back and no batch was processed yet: the stored coverage is untouched.
        seen["file"] = stored(opts.health_path or Path())["covered_until"]
        seen["memory"] = status.covered_until
        seen["scan_from"] = status.scan_from
        seen["caught_up"] = status.caught_up
        for _ in range(6):
            yield set()

    fake = Fake(stop, first, second)
    said: list[str] = []
    warned: list[str] = []
    ticks = iter(float(n) * 31 for n in range(100_000))
    watch.run(
        opts,
        events=watch.inotify_batches(b(lib), stop, warned.append, watch_fn=fake, on_gap=status.gap),
        clock=lambda: next(ticks),
        stop=stop,
        say=said.append,
        warn=warned.append,
        tickers=(watch.Heartbeat(opts.health_path, opts.spool_dir, status, warned.append),),
        status=status,
    )

    assert seen == {
        "file": covered,
        "memory": covered,
        "scan_from": covered,
        "caught_up": False,
    }
    assert [event.artist_path for event in queued(opts)] == [str(lib / "A" / "B")]
    assert any("scans what changed meanwhile" in line for line in warned)
    written = stored(opts.health_path)
    covered_after = written["covered_until"]
    assert isinstance(covered_after, float) and covered_after > covered
    assert written["caught_up"] is True


def test_the_tickers_keep_ticking_while_the_watch_waits_to_restart(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    opts = health_options(tmp_path)
    recorder = Recorder()
    status = watch.Status(started_at=time.time(), covered_until=time.time() - 3600)
    stop = WaitingStop(None)
    seen: dict[str, object] = {}

    def first() -> Iterator[set[tuple[object, str]]]:
        raise RuntimeError("error in underlying watcher")
        yield set()

    def second() -> Iterator[set[tuple[object, str]]]:
        seen["ticks"] = len(recorder.ticks)
        seen["scan_from"] = status.scan_from
        yield set()

    # One second of wait is two half-second ticks, and the scan waits for the watch to be back.
    fake = Fake(stop, first, second)
    ticks = iter(float(n) for n in range(100_000))
    watch.run(
        opts,
        events=watch.inotify_batches(
            b(lib), stop, lambda line: None, watch_fn=fake, on_gap=status.gap
        ),
        clock=lambda: next(ticks),
        stop=stop,
        say=lambda line: None,
        warn=lambda line: None,
        tickers=(recorder,),
        status=status,
    )

    assert seen["ticks"] == 2
    assert seen["scan_from"] is not None
    assert recorder.shut == 1


IDLE = b"drained=0\nwaiting=0\nwritten=0\n"
WAITING = b"drained=0\nwaiting=1\nwritten=0\n"
# A drain that wrote a lyric file for an album Plex does not list yet.
WROTE_NOT_IN_PLEX = b"drained=1\nwaiting=0\nwritten=1\nnot_in_plex=1\n"
# What a refresh-only drain prints when Plex lists everything, and when it lacks an album.
LEFT_NONE = b"refreshed=1\nnot_in_plex=0\nleft_by_limit=0\nrefresh_failed=0\n"
LEFT_ONE = b"refreshed=0\nnot_in_plex=1\nleft_by_limit=0\nrefresh_failed=0\n"


class FakeChild:
    """A drain child that runs until the test finishes it."""

    def __init__(
        self, out: bytes = IDLE, err: bytes = b"", stubborn: bool = False, code: int = 0
    ) -> None:
        self.out = out
        self.err = err
        self.stubborn = stubborn
        self.code = code
        self.done = False
        self.terminated = False
        self.killed = False
        self.waits: list[float | None] = []

    def poll(self) -> int | None:
        return self.code if self.done else None

    def communicate(self, *, timeout: float | None = None) -> tuple[bytes, bytes]:
        if not self.done:
            raise subprocess.TimeoutExpired("drain", timeout or 0)
        return self.out, self.err

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self.done = True

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.stubborn and not self.killed:
            raise subprocess.TimeoutExpired("drain", timeout or 0)
        self.done = True
        return 0


class Rig:
    """A Supervisor over a real spool folder, a fake clock and fake children."""

    def __init__(self, tmp_path: Path, settle: float = 10) -> None:
        self.spool_dir = tmp_path / "spool"
        self.children: list[FakeChild] = []
        self.launched_at: list[float] = []
        self.kinds: list[str] = []
        self.out = IDLE
        # What a retry child prints, writes to stderr and exits with.
        self.retry_out = LEFT_NONE
        self.retry_err = b""
        self.retry_code = 0
        self.said: list[str] = []
        self.warned: list[str] = []
        self.now = 0.0
        self.supervisor = watch.Supervisor(
            self.launch, self.spool_dir, settle, self.said.append, self.warned.append
        )

    def launch(self, kind: str) -> FakeChild:
        if kind == "retry":
            child = FakeChild(self.retry_out, self.retry_err, code=self.retry_code)
        else:
            child = FakeChild(self.out)
        self.children.append(child)
        self.launched_at.append(self.now)
        self.kinds.append(kind)
        return child

    def put(self) -> Path:
        return spool.put(self.spool_dir, lidarr.arrival_event("/lib/a"))

    def tick(self, now: float) -> None:
        self.now = now
        self.supervisor.tick(now)

    def finish(self, now: float, *, remove: Iterable[Path] = ()) -> None:
        """End the running child at now, after it removed the given entries."""
        for path in remove:
            path.unlink()
        self.children[-1].done = True
        self.tick(now)

    def next_launch_after(self, now: float, horizon: int = 2000) -> float:
        """Tick once a second from now until a child starts, and return when."""
        count = len(self.children)
        for step in range(horizon):
            self.tick(now + step)
            if len(self.children) > count:
                return now + step
        raise AssertionError("no launch")

    def gaps(self, runs: int) -> list[float]:
        """End the running child at once, run times, and return the wait before each relaunch."""
        found = []
        for _ in range(runs):
            exited = self.now
            count = len(self.children)
            self.finish(exited)
            launched = exited
            while len(self.children) == count:
                launched += 1
                assert launched - exited < 2000, "no launch"
                self.tick(launched)
            found.append(launched - exited)
        return found


def test_the_supervisor_runs_one_drain_child_at_a_time(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put()
    rig.tick(0)
    rig.put()
    for now in (1, 2, 40, 400):
        rig.tick(now)

    assert len(rig.children) == 1


def test_nothing_is_launched_while_the_spool_is_empty(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    for now in (0, 100, 1000):
        rig.tick(now)

    assert rig.children == []


def test_a_launch_failure_warns_and_tries_again_in_30_seconds(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put()
    attempts = []

    def failing(kind: str) -> FakeChild:
        attempts.append(rig.now)
        raise OSError("no process")

    rig.supervisor = watch.Supervisor(
        failing, rig.spool_dir, 10, rig.said.append, rig.warned.append
    )
    rig.tick(0)
    rig.tick(29)
    rig.tick(30)

    assert attempts == [0, 30]
    assert len(rig.warned) == 2


def test_a_drain_that_wrote_lyrics_plex_lacks_starts_a_refresh_20_seconds_later(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    entry = rig.put()
    rig.out = WROTE_NOT_IN_PLEX
    rig.tick(0)
    rig.finish(5, remove=[entry])

    for now in (6, 24):
        rig.tick(now)
    assert rig.kinds == ["drain"]

    rig.tick(25)
    assert rig.kinds == ["drain", "retry"]
    assert rig.launched_at == [0, 25]


def open_window(rig: Rig, out: bytes = WROTE_NOT_IN_PLEX) -> None:
    """Run one drain that ends at now, after it wrote lyrics, and so opens the retry window."""
    rig.out = out
    entry = rig.put()
    rig.tick(rig.now)
    rig.finish(rig.now, remove=[entry])


def retry_times(rig: Rig, after: float, horizon: int = 4000) -> list[float]:
    """End each retry at once, and return when each started, until none follows within horizon."""
    found: list[float] = []
    at = after
    while True:
        try:
            at = rig.next_launch_after(at, horizon)
        except AssertionError:
            return found
        assert rig.kinds[-1] == "retry"
        found.append(at)
        rig.finish(at)


def test_retry_slots_are_20_60_300_then_every_300_to_3600() -> None:
    slots = watch.retry_slots(0.0)

    assert slots == (20, 60, 300, *range(600, 3601, 300))
    assert len(slots) == 14
    assert watch.retry_slots(1000.0) == tuple(1000 + slot for slot in slots)


def test_a_drain_with_nothing_plex_lacks_starts_no_retry(tmp_path: Path) -> None:
    rig = Rig(tmp_path)

    open_window(rig, b"drained=1\nwaiting=0\nwritten=2\n")

    assert retry_times(rig, 1) == []
    assert rig.kinds == ["drain"]


def test_a_drain_that_wrote_nothing_starts_no_retry(tmp_path: Path) -> None:
    rig = Rig(tmp_path)

    open_window(rig, b"drained=1\nwaiting=0\nwritten=0\nnot_in_plex=1\n")

    assert retry_times(rig, 1) == []


@pytest.mark.parametrize("name", ["not_in_plex", "left_by_limit", "refresh_failed"])
def test_each_count_of_albums_left_unrefreshed_opens_the_window(tmp_path: Path, name: str) -> None:
    rig = Rig(tmp_path)
    rig.retry_out = LEFT_ONE

    open_window(rig, f"drained=1\nwaiting=0\nwritten=1\n{name}=2\n".encode())

    assert retry_times(rig, 1)[0] == 20


def test_a_queued_drain_goes_before_a_due_retry(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    first = rig.put()
    second = rig.put()
    rig.out = WROTE_NOT_IN_PLEX
    rig.tick(0)
    # The first drain wrote; the ones after it print nothing the window cares about.
    rig.out = IDLE
    rig.finish(5, remove=[first])
    # The window opened at 5 and its first slot, 25, passes while the second drain runs.
    third = rig.put()
    rig.finish(30, remove=[second])

    assert rig.kinds == ["drain", "drain", "drain"]
    assert rig.launched_at == [0, 5, 30]

    rig.finish(31, remove=[third])

    assert rig.kinds == ["drain", "drain", "drain", "retry"]
    assert rig.launched_at[-1] == 31


def test_missed_retry_slots_run_once(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.retry_out = LEFT_ONE
    first = rig.put()
    second = rig.put()
    rig.out = WROTE_NOT_IN_PLEX
    rig.tick(0)
    rig.out = IDLE
    rig.finish(0, remove=[first])
    rig.finish(400, remove=[second])

    assert rig.kinds == ["drain", "drain", "retry"]
    assert rig.launched_at == [0, 0, 400]

    rig.finish(401)
    assert rig.next_launch_after(402) == 600


def test_a_retry_with_all_counts_zero_ends_the_retries(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.retry_out = LEFT_NONE
    open_window(rig)

    assert retry_times(rig, 1) == [20]


def test_a_failed_retry_with_all_counts_zero_keeps_the_retries_going(tmp_path: Path) -> None:
    # Plex down: refresh.drain returns early, the CLI prints every count at 0, then exits 1.
    rig = Rig(tmp_path)
    rig.retry_out = LEFT_NONE
    rig.retry_code = 1
    open_window(rig)

    assert retry_times(rig, 1) == [20, 60, 300, *range(600, 3601, 300)]


def test_a_retry_with_no_counts_keeps_the_retries_going(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.retry_out = b""
    rig.retry_code = 75
    open_window(rig)

    assert retry_times(rig, 1) == [20, 60, 300, *range(600, 3601, 300)]


def test_the_retries_end_after_an_hour(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.retry_out = LEFT_ONE
    open_window(rig)

    times = retry_times(rig, 1, horizon=5000)

    assert times == list(watch.retry_slots(0.0))
    assert times[-1] == 3600
    assert rig.kinds == ["drain", *["retry"] * 14]


def test_a_new_drain_that_writes_restarts_the_hour(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.retry_out = LEFT_ONE
    open_window(rig)
    assert rig.next_launch_after(1) == 20
    rig.finish(20)

    rig.now = 100
    open_window(rig)
    times = retry_times(rig, 101, horizon=5000)

    assert times == list(watch.retry_slots(100.0))
    assert times[-1] == 3700


def test_a_retry_failure_line_is_forwarded_once_per_window(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.retry_out = b""
    rig.retry_code = 1
    rig.retry_err = b"plyrix: Plex didn't answer at plex_url (PLYRIX_PLEX_URL)\n"
    open_window(rig)

    assert len(retry_times(rig, 1)) == 14

    assert rig.warned == ["plyrix: Plex didn't answer at plex_url (PLYRIX_PLEX_URL)"]


def test_a_retry_that_exits_0_or_75_forwards_no_stderr(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.retry_out = b""
    rig.retry_err = b"plyrix: asking Plex to refresh 1 album, one every 0 seconds\n"
    open_window(rig)
    assert rig.next_launch_after(1) == 20
    rig.finish(20)
    rig.retry_code = 75
    assert rig.next_launch_after(21) == 60
    rig.finish(60)

    assert rig.warned == []


def test_a_retry_that_cannot_be_started_is_said_once_and_the_slot_is_used(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    open_window(rig)
    kinds: list[str] = []

    def failing(kind: str) -> FakeChild:
        kinds.append(kind)
        raise OSError("no process")

    rig.supervisor = watch.Supervisor(
        failing, rig.spool_dir, 10, rig.said.append, rig.warned.append
    )
    rig.supervisor._open_window(0.0)
    for now in (20, 21, 60, 61):
        rig.tick(now)

    assert kinds == ["retry", "retry"]
    assert rig.warned == ["plyrix: the Plex refresh retry could not be started"]


def test_progress_relaunches_at_once_while_entries_remain(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    first = rig.put()
    rig.put()
    rig.tick(0)

    rig.finish(5, remove=[first])

    assert rig.launched_at == [0, 5]


def test_a_stalled_drain_backs_off_from_30_to_300_seconds_and_progress_resets_it(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    gone = rig.put()
    rig.put()
    rig.tick(0)

    assert rig.gaps(6) == [30, 60, 120, 240, 300, 300]

    rig.finish(rig.now, remove=[gone])
    assert rig.launched_at[-1] == rig.now
    assert rig.gaps(2) == [30, 60]


def test_an_entry_queued_during_a_stalled_drain_brings_the_next_launch_in_30_seconds(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    rig.put()
    rig.tick(0)
    assert rig.gaps(2) == [30, 60]

    rig.put()
    rig.finish(rig.now)
    exit_time = rig.now

    assert rig.next_launch_after(exit_time) == exit_time + 30
    assert rig.gaps(2) == [30, 60]


def test_an_arrival_during_a_backoff_is_drained_within_30_seconds(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put()
    rig.tick(0)
    assert rig.gaps(2) == [30, 60]
    rig.finish(rig.now)
    exit_time = rig.now
    rig.tick(exit_time + 5)
    assert len(rig.children) == 3

    rig.put()

    assert rig.next_launch_after(exit_time + 5) == exit_time + 35
    assert rig.gaps(2) == [30, 60]


def test_a_waiting_only_drain_relaunches_after_watch_settle(tmp_path: Path) -> None:
    rig = Rig(tmp_path, settle=10)
    rig.put()
    rig.tick(0)
    assert rig.gaps(2) == [30, 60]
    rig.children[-1].out = WAITING
    rig.finish(rig.now)
    exit_time = rig.now

    assert len(rig.children) == 3
    assert rig.next_launch_after(exit_time) == exit_time + 10
    assert rig.gaps(1) == [30]


def test_three_waiting_only_drains_in_a_row_step_the_relaunch_up_to_300_seconds(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, settle=10)
    stuck = rig.put()
    other = rig.put()
    rig.out = WAITING
    rig.tick(0)

    assert rig.gaps(8) == [10, 10, 30, 60, 120, 240, 300, 300]
    assert stuck.exists()

    rig.finish(rig.now, remove=[other])
    assert rig.launched_at[-1] == rig.now
    assert rig.gaps(1) == [10]

    assert rig.gaps(4) == [10, 30, 60, 120]
    rig.finish(rig.now)
    exit_time = rig.now
    rig.tick(exit_time + 5)
    rig.put()
    assert rig.next_launch_after(exit_time + 5) == exit_time + 35
    assert rig.gaps(1) == [10]
    assert stuck.exists()


def test_an_entry_queued_during_a_waiting_only_drain_launches_within_30_seconds(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, settle=10)
    rig.put()
    rig.out = WAITING
    rig.tick(0)
    assert rig.gaps(3) == [10, 10, 30]

    rig.put()
    rig.finish(rig.now)
    exit_time = rig.now

    assert rig.next_launch_after(exit_time) <= exit_time + 30
    assert rig.gaps(1) == [10]


def test_child_stderr_lines_are_forwarded_and_stdout_counts_make_one_summary(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    rig.put()
    rig.out = b"queued=2\ndrained=2\nwaiting=0\nleft=0\nwritten=5\n"
    rig.tick(0)
    rig.children[0].err = b"plyrix: first problem\n\nplyrix: second problem\n"
    rig.finish(1)

    assert rig.warned == ["plyrix: first problem", "plyrix: second problem"]
    assert rig.said == ["plyrix: albums drained: 2, lyric files written: 5"]


def test_a_drain_that_wrote_files_but_finished_no_album_still_prints_its_count(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    rig.put()
    rig.out = b"drained=0\nwaiting=1\nwritten=3\n"
    rig.tick(0)
    rig.finish(1)

    assert rig.said == ["plyrix: albums drained: 0, lyric files written: 3"]


def test_a_drain_that_ran_no_album_and_a_lock_wait_line_print_nothing(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put()
    rig.out = (
        IDLE + b"plyrix: another plyrix run is using the state database, so 1 queued albums wait\n"
    )
    rig.tick(0)
    rig.finish(1)

    assert rig.said == []
    assert rig.warned == []


def test_shutdown_terminates_a_running_child_and_waits_10_seconds(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put()
    rig.tick(0)

    rig.supervisor.shutdown()

    child = rig.children[0]
    assert (child.terminated, child.killed, child.waits) == (True, False, [10.0])


def test_shutdown_kills_a_child_that_ignores_terminate(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put()
    rig.tick(0)
    rig.children[0].stubborn = True

    rig.supervisor.shutdown()

    assert rig.children[0].killed


def test_shutdown_with_no_child_does_nothing(tmp_path: Path) -> None:
    Rig(tmp_path).supervisor.shutdown()


class UnkillableChild(FakeChild):
    """A child in uninterruptible I/O: it outlasts SIGTERM and SIGKILL alike."""

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        raise subprocess.TimeoutExpired("drain", timeout or 0)


def test_shutdown_leaves_a_child_that_survives_kill_and_still_returns(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put()
    rig.tick(0)
    stuck = UnkillableChild()
    rig.supervisor._child = stuck

    rig.supervisor.shutdown()

    assert (stuck.terminated, stuck.killed, stuck.waits) == (True, True, [10.0, 5.0])


def test_a_child_at_the_ceiling_is_stopped_with_one_line_and_the_next_launch_backs_off(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    rig.supervisor = watch.Supervisor(
        rig.launch, rig.spool_dir, 10, rig.said.append, rig.warned.append, drain_timeout=100.0
    )
    entry = rig.put()
    rig.tick(0)
    rig.tick(99.9)
    assert rig.warned == []

    rig.tick(100.0)

    child = rig.children[0]
    assert (child.terminated, child.waits) == (True, [10.0])
    assert rig.warned == [watch._OVERRAN_LINE]
    assert entry.exists()
    rig.tick(129.0)
    assert len(rig.children) == 1
    rig.tick(130.0)
    assert len(rig.children) == 2


def test_a_retry_child_past_the_ceiling_is_stopped_and_the_window_stays_open(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    rig.supervisor = watch.Supervisor(
        rig.launch, rig.spool_dir, 10, rig.said.append, rig.warned.append, drain_timeout=100.0
    )
    rig.out = WROTE_NOT_IN_PLEX
    entry = rig.put()
    rig.tick(0)
    rig.finish(1, remove=[entry])
    assert rig.supervisor._slots is not None
    rig.tick(21)
    assert rig.kinds == ["drain", "retry"]

    rig.tick(120.9)
    assert rig.warned == []
    rig.tick(121.0)

    assert rig.children[1].terminated
    assert rig.warned == [watch._OVERRAN_LINE]
    assert rig.supervisor._slots is not None


def hang_forever(ignore_term: bool = False) -> subprocess.Popen[bytes]:
    """Start a real child that sleeps a minute, and return once it has set up its signals."""
    code = "import signal, sys, time\n"
    if ignore_term:
        code += "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    code += "sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(60)"
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline() == b"ready\n"
    return proc


def tick_until_warned(supervisor: watch.Supervisor, warned: list[str], limit: float) -> None:
    deadline = time.monotonic() + limit
    while not warned and time.monotonic() < deadline:
        supervisor.tick(time.monotonic())
        time.sleep(0.05)


def test_a_drain_child_past_the_ceiling_is_stopped_and_its_entry_stays_queued(
    tmp_path: Path,
) -> None:
    spool_dir = tmp_path / "spool"
    entry = spool.put(spool_dir, lidarr.arrival_event("/lib/a"))
    procs: list[subprocess.Popen[bytes]] = []
    said: list[str] = []
    warned: list[str] = []

    def launch(kind: str) -> subprocess.Popen[bytes]:
        procs.append(hang_forever())
        return procs[-1]

    supervisor = watch.Supervisor(
        launch, spool_dir, 10, said.append, warned.append, drain_timeout=1.0
    )
    try:
        tick_until_warned(supervisor, warned, 15)
        assert warned == [watch._OVERRAN_LINE]
        assert "watch_drain_timeout (PLYRIX_WATCH_DRAIN_TIMEOUT)" in warned[0]
        assert len(procs) == 1
        assert procs[0].poll() is not None
        assert entry.exists()
        for _ in range(10):
            supervisor.tick(time.monotonic())
            time.sleep(0.05)
        assert len(procs) == 1
        assert warned == [watch._OVERRAN_LINE]
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()


def test_a_child_that_ignores_sigterm_is_killed_and_the_watcher_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watch, "_STOP_WAIT_SECONDS", 0.5)
    spool_dir = tmp_path / "spool"
    entry = spool.put(spool_dir, lidarr.arrival_event("/lib/a"))
    procs: list[subprocess.Popen[bytes]] = []
    said: list[str] = []
    warned: list[str] = []

    def launch(kind: str) -> subprocess.Popen[bytes]:
        procs.append(hang_forever(ignore_term=True))
        return procs[-1]

    supervisor = watch.Supervisor(
        launch, spool_dir, 10, said.append, warned.append, drain_timeout=1.0
    )
    try:
        tick_until_warned(supervisor, warned, 15)
        assert warned == [watch._OVERRAN_LINE]
        assert procs[0].poll() == -9
        assert entry.exists()
        supervisor.shutdown()
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()


DEAD_LRCLIB = "http://127.0.0.1:9/api"


def test_watch_refuses_dry_run_with_exit_2(tmp_path: Path, run_cli: RunCli) -> None:
    lib = lib_of(tmp_path)

    proc = run_cli(
        ["watch"],
        {"PLYRIX_MUSIC_ROOT": str(lib), "PLYRIX_LRCLIB_URL": DEAD_LRCLIB, "PLYRIX_DRY_RUN": "1"},
    )

    assert proc.returncode == 2
    assert cli.WATCH_DRY_RUN in proc.stderr.decode()
    assert list(lib.iterdir()) == []
    assert not (tmp_path / "state").exists()


def test_watch_refuses_a_music_root_that_is_not_a_folder(tmp_path: Path, run_cli: RunCli) -> None:
    not_a_folder = tmp_path / "file"
    not_a_folder.write_bytes(b"x")

    proc = run_cli(
        ["watch"], {"PLYRIX_MUSIC_ROOT": str(not_a_folder), "PLYRIX_LRCLIB_URL": DEAD_LRCLIB}
    )

    assert proc.returncode == 2
    assert "plyrix: music_root (PLYRIX_MUSIC_ROOT) is not a folder" in proc.stderr.decode()


def test_watch_refuses_a_settle_time_below_the_floor_with_exit_2(
    tmp_path: Path, run_cli: RunCli
) -> None:
    lib = lib_of(tmp_path)

    proc = run_cli(
        ["watch"],
        {
            "PLYRIX_MUSIC_ROOT": str(lib),
            "PLYRIX_LRCLIB_URL": DEAD_LRCLIB,
            "PLYRIX_WATCH_SETTLE": "0",
        },
    )

    assert proc.returncode == 2
    assert cli.WATCH_SETTLE_TOO_SHORT in proc.stderr.decode()
    assert "watch_settle (PLYRIX_WATCH_SETTLE)" in cli.WATCH_SETTLE_TOO_SHORT
    assert not (tmp_path / "spool").exists()


def test_watch_refuses_a_max_wait_below_the_settle_time_with_exit_2(
    tmp_path: Path, run_cli: RunCli
) -> None:
    lib = lib_of(tmp_path)

    proc = run_cli(
        ["watch"],
        {
            "PLYRIX_MUSIC_ROOT": str(lib),
            "PLYRIX_LRCLIB_URL": DEAD_LRCLIB,
            "PLYRIX_WATCH_SETTLE": "30",
            "PLYRIX_WATCH_MAX_WAIT": "5",
        },
    )

    assert proc.returncode == 2
    assert cli.WATCH_MAX_WAIT_TOO_SHORT in proc.stderr.decode()


def test_importing_the_cli_does_not_load_watchfiles() -> None:
    code = "import sys, plyrix.cli; sys.exit(int(bool({'watchfiles', 'anyio'} & set(sys.modules))))"
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, check=False, timeout=60
    )
    assert proc.returncode == 0, proc.stderr.decode()


class Wall:
    """A wall clock the test moves by hand."""

    def __init__(self, at: float = 1_000_000.0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at


def beat(tmp_path: Path, wall: Wall, warned: list[str]) -> tuple[watch.Heartbeat, Path, Path]:
    health_file = tmp_path / "state" / "plyrix" / "watch-health.json"
    spool_dir = tmp_path / "spool"
    status = watch.Status(started_at=wall.at, wall=wall)
    return watch.Heartbeat(health_file, spool_dir, status, warned.append), health_file, spool_dir


def test_the_heartbeat_writes_at_once_then_every_30_seconds_and_says_stopped_on_shutdown(
    tmp_path: Path,
) -> None:
    wall = Wall()
    heart, health_file, _ = beat(tmp_path, wall, [])

    heart.tick(0.0)
    assert json.loads(health_file.read_text())["heartbeat"] == 1_000_000.0
    assert json.loads(health_file.read_text())["stopped"] is False

    wall.at += 29
    heart.tick(29.0)
    assert json.loads(health_file.read_text())["heartbeat"] == 1_000_000.0

    wall.at += 1
    heart.tick(30.0)
    assert json.loads(health_file.read_text())["heartbeat"] == 1_000_030.0

    wall.at += 5
    heart.shutdown()
    written = json.loads(health_file.read_text())
    assert written["stopped"] is True
    assert written["heartbeat"] == 1_000_035.0
    assert written["mode"] == "inotify"
    assert oct(health_file.parent.stat().st_mode & 0o777) == "0o700"


def test_a_health_write_failure_warns_once_a_minute_and_the_watch_goes_on(
    tmp_path: Path,
) -> None:
    wall = Wall()
    warned: list[str] = []
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a folder")
    status = watch.Status(started_at=wall.at, wall=wall)
    heart = watch.Heartbeat(
        blocker / "watch-health.json", tmp_path / "spool", status, warned.append
    )

    for now in (0.0, 30.0, 59.0, 60.0, 90.0, 120.0):
        heart.tick(now)
    heart.shutdown()

    assert len(warned) == 3
    assert "state_db (PLYRIX_STATE_DB)" in warned[0]
    assert str(tmp_path) not in warned[0]


def test_the_heartbeat_keeps_the_watch_going_when_it_cannot_write(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a folder")
    wall = Wall()
    status = watch.Status(started_at=wall.at, wall=wall)
    warned: list[str] = []
    heart = watch.Heartbeat(blocker / "h.json", tmp_path / "spool", status, warned.append)
    opts = options(tmp_path, settle=1)
    track = lib_of(tmp_path) / "Artist" / "Album" / "01.flac"
    track.parent.mkdir(parents=True)
    track.write_bytes(b"x")
    batches: list[Batch] = [[b(track)], *quiet(4)]
    moments = iter(float(n) for n in range(100))

    watch.run(
        opts,
        events=added(batches),
        clock=lambda: next(moments),
        stop=threading.Event(),
        say=lambda _: None,
        warn=warned.append,
        tickers=(heart,),
        status=status,
    )

    assert len(queued(opts)) == 1
    assert len(warned) >= 1


def test_the_heartbeat_reports_queue_depth_and_oldest_entry_age(tmp_path: Path) -> None:
    wall = Wall(spool.now())
    heart, health_file, spool_dir = beat(tmp_path, wall, [])
    first = spool.put(spool_dir, lidarr.arrival_event("/lib/a"))
    spool.put(spool_dir, lidarr.arrival_event("/lib/b"))
    old = first.with_name("20200101T000000Z-" + first.name.partition("-")[2])
    first.rename(old)

    heart.tick(0.0)

    written = json.loads(health_file.read_text())
    assert written["queue_depth"] == 2
    assert written["oldest_entry_age"] > 5 * 365 * 86400

    for path in spool.entries(spool_dir):
        path.unlink()
    heart.shutdown()
    written = json.loads(health_file.read_text())
    assert written["queue_depth"] == 0
    assert written["oldest_entry_age"] is None


def test_the_last_drain_is_recorded_with_its_exit_code_and_counts(tmp_path: Path) -> None:
    wall = Wall()
    status = watch.Status(started_at=wall.at, wall=wall)
    rig = Rig(tmp_path)
    rig.supervisor = watch.Supervisor(
        rig.launch, rig.spool_dir, 10, rig.said.append, rig.warned.append, status=status
    )
    rig.out = b"drained=2\nwaiting=1\nwritten=7\n"
    entry = rig.put()
    rig.tick(0)
    assert status.last_drain is None

    wall.at += 12
    rig.finish(5, remove=[entry])

    assert status.last_drain == health.Drain(
        at=1_000_012.0, exit=0, drained=2, written=7, waiting=1
    )
    heart = watch.Heartbeat(tmp_path / "h" / "watch-health.json", rig.spool_dir, status, print)
    heart.tick(0.0)
    written = json.loads((tmp_path / "h" / "watch-health.json").read_text())
    assert written["last_drain"] == {
        "at": 1_000_012.0,
        "exit": 0,
        "drained": 2,
        "written": 7,
        "waiting": 1,
    }


def test_the_health_file_records_the_last_retry(tmp_path: Path) -> None:
    wall = Wall()
    status = watch.Status(started_at=wall.at, wall=wall)
    rig = Rig(tmp_path)
    rig.supervisor = watch.Supervisor(
        rig.launch, rig.spool_dir, 10, rig.said.append, rig.warned.append, status=status
    )
    rig.retry_out = LEFT_ONE
    rig.retry_code = 1
    open_window(rig)
    assert status.last_retry is None
    assert rig.next_launch_after(1) == 20

    wall.at += 25
    rig.finish(20)

    assert status.last_retry == health.Retry(at=1_000_025.0, exit=1, not_in_plex=1)
    heart = watch.Heartbeat(tmp_path / "h" / "watch-health.json", rig.spool_dir, status, print)
    heart.tick(0.0)
    written = json.loads((tmp_path / "h" / "watch-health.json").read_text())
    assert written["last_retry"] == {"at": 1_000_025.0, "exit": 1, "not_in_plex": 1}


def test_the_heartbeat_holds_no_path_tag_or_lyric_text(tmp_path: Path) -> None:
    wall = Wall()
    lib = tmp_path / f"lib-{CANARY}"
    album = lib / f"Album {CANARY}"
    album.mkdir(parents=True)
    track = album / "01.flac"
    track.write_bytes(b"x")
    opts = watch.Options(
        root=b(lib),
        spool_dir=tmp_path / "spool",
        settle=1,
        max_wait=60,
        verbose=False,
    )
    status = watch.Status(started_at=wall.at, wall=wall)
    health_file = tmp_path / "state" / "watch-health.json"
    heart = watch.Heartbeat(health_file, opts.spool_dir, status, print)
    moments = iter(float(n) for n in range(100))

    watch.run(
        opts,
        events=added([[b(track)], *quiet(4)]),
        clock=lambda: next(moments),
        stop=threading.Event(),
        say=lambda _: None,
        warn=lambda _: None,
        tickers=(heart,),
        status=status,
    )

    data = health_file.read_bytes()
    assert queued(opts)
    assert CANARY.encode() not in data
    assert str(tmp_path).encode() not in data
    assert json.loads(data)["stopped"] is True


def age(*folders: Path, by: float = 36000.0) -> None:
    """Give each folder an old time, as one that last changed long before the watcher stopped."""
    old = time.time() - by
    for folder in folders:
        os.utime(folder, (old, old))


def go(
    opts: watch.Options,
    status: watch.Status,
    events: Iterable[Batch],
    *,
    step: float = 31.0,
) -> tuple[list[str], list[str]]:
    """Run the loop over events with a heartbeat and a clock that moves step per call."""
    ticks = iter(float(n) * step for n in range(100_000))
    said: list[str] = []
    warned: list[str] = []
    tickers: list[watch.Ticker] = []
    if opts.health_path is not None:
        tickers.append(watch.Heartbeat(opts.health_path, opts.spool_dir, status, warned.append))
    watch.run(
        opts,
        events=added(events),
        clock=lambda: next(ticks),
        stop=threading.Event(),
        say=said.append,
        warn=warned.append,
        tickers=tickers,
        status=status,
    )
    return said, warned


def no_scan(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the folder-time scan with one that records each since and finds nothing."""
    calls: list[float] = []

    def scan(root: bytes, since: float, *args: object, **kwargs: object) -> arrivals.Scan:
        calls.append(since)
        return arrivals.Scan((), True)

    monkeypatch.setattr(arrivals, "changed_dirs", scan)
    return calls


def test_a_first_start_says_to_run_plyrix_run_once_and_scans_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = lib_of(tmp_path)
    copy_track(lib, "Old/Album")
    opts = health_options(tmp_path)
    assert opts.health_path is not None
    calls = no_scan(monkeypatch)
    wall = Wall(at=2_000_000.0)
    status = watch.Status(started_at=wall.at, wall=wall)
    said: list[str] = []

    watch.resume(opts, status, said.append)
    wall.at += 5
    more, _ = go(opts, status, quiet(3))

    assert calls == []
    assert len(said) == 1 and "plyrix run" in said[0]
    assert more == []
    assert queued(opts) == []
    assert stored(opts.health_path)["covered_until"] == 2_000_000.0


def hostile_health(path: Path, kind: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "not json":
        path.write_text("{ not json")
    elif kind == "a symlink":
        real = path.parent / "real.json"
        write_health(real, time.time() - 3600)
        path.symlink_to(real)
    else:
        path.write_text(
            json.dumps({**json.loads(json.dumps(valid_payload())), "covered_until": "1"})
        )


def valid_payload() -> dict[str, object]:
    return health.payload(health.Snapshot(heartbeat=1.0, started_at=1.0, mode="inotify"))


@pytest.mark.parametrize("kind", ["not json", "a symlink", "covered_until a string"])
def test_an_unreadable_health_file_is_treated_as_a_first_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    opts = health_options(tmp_path)
    assert opts.health_path is not None
    hostile_health(opts.health_path, kind)
    calls = no_scan(monkeypatch)
    status = watch.Status(started_at=time.time())
    said: list[str] = []

    watch.resume(opts, status, said.append)
    go(replace(opts, health_path=None), status, quiet(3))

    assert calls == []
    assert len(said) == 1 and "plyrix run" in said[0]
    assert status.scan_from is None
    assert status.covered_until is not None


@pytest.mark.parametrize(("max_wait", "reach"), [(600.0, 600.0), (900.0, 900.0)])
def test_catch_up_scans_from_covered_until_less_the_skew_after_the_first_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_wait: float, reach: float
) -> None:
    opts = health_options(tmp_path, max_wait=max_wait)
    assert opts.health_path is not None
    covered = 1_500_000.0
    write_health(opts.health_path, covered)
    calls = no_scan(monkeypatch)
    status = watch.Status(started_at=covered + 10, wall=Wall(covered + 10))
    watch.resume(opts, status, lambda line: None)
    before: list[int] = []

    def events() -> Iterator[Batch]:
        before.append(len(calls))
        yield []
        yield []

    go(opts, status, events())

    assert before == [0]
    assert calls == [covered - reach]


def test_covered_until_advances_only_after_a_complete_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opts = health_options(tmp_path)
    assert opts.health_path is not None
    health_file = opts.health_path
    covered = 1_500_000.0
    write_health(health_file, covered)
    results = iter([arrivals.Scan((), False), arrivals.Scan((), True)])
    monkeypatch.setattr(arrivals, "changed_dirs", lambda *a, **k: next(results))
    wall = Wall(covered + 100)
    status = watch.Status(started_at=wall.at, wall=wall)
    watch.resume(opts, status, lambda line: None)
    seen: list[dict[str, object]] = []

    def events() -> Iterator[Batch]:
        yield []
        seen.append(stored(health_file))
        wall.at += 50
        yield []
        seen.append(stored(health_file))

    go(opts, status, events())

    assert seen[0]["covered_until"] == covered
    assert seen[0]["caught_up"] is False
    assert seen[1]["covered_until"] == covered + 150
    assert seen[1]["caught_up"] is True


def test_cover_moves_covered_until_only_for_a_scan_that_reached_back_to_it() -> None:
    covered = 1_000_000.0
    status = watch.Status(started_at=covered, covered_until=covered)

    status.cover(covered - 600, covered + 5)
    assert status.covered_until == covered + 5

    status = watch.Status(started_at=covered, covered_until=covered)
    status.cover(covered + 1, covered + 9)
    assert status.covered_until == covered


def test_a_deaf_watch_leaves_covered_until_alone_and_a_restart_finds_the_album(
    tmp_path: Path,
) -> None:
    lib = lib_of(tmp_path)
    opts = health_options(tmp_path)
    assert opts.health_path is not None
    health_file = opts.health_path
    write_health(health_file, time.time() - 7200)
    wall = Wall(at=time.time())
    status = watch.Status(started_at=wall.at, wall=wall)
    watch.resume(opts, status, lambda line: None)
    covered = wall.at
    held: list[object] = []

    def deaf() -> Iterator[Batch]:
        yield []
        for _ in range(6):
            wall.at += 31
            copy = lib / "New" / "Album"
            if not copy.exists():
                time.sleep(0.1)
                copy_track(lib, "New/Album")
            yield []
            held.append(stored(health_file)["covered_until"])

    go(opts, status, deaf())
    assert queued(opts) == []
    assert held == [covered] * 6

    again = watch.Status(started_at=wall.at, wall=wall)
    watch.resume(opts, again, lambda line: None)
    assert again.scan_from == covered
    go(opts, again, quiet(4))

    assert [event.artist_path for event in queued(opts)] == [str(lib / "New" / "Album")]


def test_catch_up_results_go_through_the_settler(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    copy_track(lib, "A/B")
    opts = health_options(tmp_path, settle=10)
    assert opts.health_path is not None
    write_health(opts.health_path, time.time() - 3600)
    status = watch.Status(started_at=time.time())
    watch.resume(opts, status, lambda line: None)
    depth: list[int] = []

    def events() -> Iterator[Batch]:
        for _ in range(14):
            yield []
            depth.append(len(queued(opts)))

    go(opts, status, events(), step=1.0)

    assert depth[0] == 0 and depth[8] == 0
    assert depth[-1] == 1
    assert [event.artist_path for event in queued(opts)] == [str(lib / "A" / "B")]


def test_catch_up_queues_again_an_album_that_got_lyrics_since_covered_until(
    tmp_path: Path,
) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "A/B", "1.flac")
    age(track, lib / "A" / "B", lib / "A", lib)
    opts = health_options(tmp_path)
    assert opts.health_path is not None
    covered = time.time()
    write_health(opts.health_path, covered)
    time.sleep(0.1)
    # The drain's own lyric file moves the album folder's time past covered_until.
    track.with_suffix(".lrc").write_text("[00:01.00]x\n")
    status = watch.Status(started_at=time.time())

    watch.resume(opts, status, lambda line: None)
    go(opts, status, quiet(4))

    assert [event.artist_path for event in queued(opts)] == [str(lib / "A" / "B")]


def test_with_no_file_events_poll_mode_queues_an_arriving_album(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    opts = replace(options(tmp_path, settle=0.5), poll_interval=0.5)
    status = watch.Status(started_at=time.time(), mode="poll")
    stop = threading.Event()

    def silent() -> Iterator[Batch]:
        # No file event ever arrives, as on a mount that delivers none.
        while not stop.is_set():
            time.sleep(0.05)
            yield []

    runner = threading.Thread(
        target=watch.run,
        kwargs={
            "options": opts,
            "events": silent(),
            "clock": time.monotonic,
            "stop": stop,
            "say": lambda line: None,
            "warn": lambda line: None,
            "status": status,
        },
    )
    runner.start()
    try:
        time.sleep(0.2)
        copy_track(lib, "Artist/Album")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not queued(opts):
            time.sleep(0.05)
        # Later scans overlap this one's window, and must not queue the album again.
        time.sleep(1.5)
        found = queued(opts)
    finally:
        stop.set()
        runner.join(timeout=10)

    assert [event.artist_path for event in found] == [str(lib / "Artist" / "Album")]


Step = tuple[float, Callable[[], None] | None, list[bytes]]


def at(moment: float, action: Callable[[], None] | None = None, *paths: Path) -> Step:
    """One batch at this many seconds in: the action runs first, then the paths are heard."""
    return moment, action, [b(path) for path in paths]


class PollRig:
    """A poll-mode loop over a real tmp library with the folder scan replaced by a script.

    One batch is played per step, at the loop time and wall time it names. Each scan returns the
    next entry of scans, or finds nothing once they run out.
    """

    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interval: float = 60.0
    ) -> None:
        self.lib = lib_of(tmp_path)
        self.opts = replace(options(tmp_path, settle=1), poll_interval=interval)
        self.start = 1_000_000.0
        self.wall = Wall(at=self.start)
        self.status = watch.Status(started_at=self.start, mode="poll", wall=self.wall)
        self.now = 0.0
        self.since: list[float] = []
        self.stop = threading.Event()
        self.scans: list[Callable[[], arrivals.Scan]] = []
        monkeypatch.setattr(arrivals, "changed_dirs", self._scan)

    def _scan(self, root: bytes, since: float, *args: object, **kwargs: object) -> arrivals.Scan:
        self.since.append(since)
        return self.scans.pop(0)() if self.scans else arrivals.Scan((), True)

    def found(self, *folders: Path, complete: bool = True) -> Callable[[], arrivals.Scan]:
        """Return a scan result for these folders, with their mtimes at the moment of the scan."""

        def scan() -> arrivals.Scan:
            names = tuple(sorted(b(folder) for folder in folders))
            mtimes = tuple(os.lstat(name).st_mtime for name in names)
            return arrivals.Scan(names, complete, mtimes)

        return scan

    def play(self, *steps: Step) -> None:
        def events() -> Iterator[Batch]:
            for moment, action, paths in steps:
                self.now = moment
                self.wall.at = self.start + moment
                if action is not None:
                    action()
                yield paths

        watch.run(
            self.opts,
            events=added(events()),
            clock=lambda: self.now,
            stop=self.stop,
            say=lambda line: None,
            warn=lambda line: None,
            status=self.status,
        )

    def entries(self) -> list[str]:
        # Sorted, as entries queued in the same second have no order.
        return sorted(str(event.artist_path) for event in queued(self.opts))


def bump(folder: Path, by: float) -> None:
    """Give a folder a distinct, later mtime, as a write into it would."""
    stamp = os.lstat(folder).st_mtime + by
    os.utime(folder, (stamp, stamp))


def lyrics_written(track: Path, folder: Path, suffix: str = ".lrc") -> Callable[[], None]:
    """Return an action that writes the track's lyric file, which moves the folder's time."""

    def write() -> None:
        track.with_suffix(suffix).write_text("[00:01.00]x\n")
        bump(folder, 100)

    return write


def test_a_poll_scan_does_not_queue_a_folder_again_while_its_mtime_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    album = rig.lib / "A" / "B"
    copy_track(rig.lib, "A/B")
    rig.scans = [rig.found(album)] * 3

    rig.play(at(0), at(2), at(60), at(62), at(120), at(122))

    assert len(rig.since) == 3
    assert rig.entries() == [str(album)]


def test_a_folder_whose_mtime_moved_is_queued_again_by_the_next_poll_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    album = rig.lib / "A" / "B"
    copy_track(rig.lib, "A/B", "1.flac")
    rig.scans = [rig.found(album), rig.found(album)]

    def second_track() -> None:
        copy_track(rig.lib, "A/B", "2.flac")
        bump(album, 100)

    rig.play(at(0), at(2), at(60, second_track), at(62))

    assert rig.entries() == [str(album), str(album)]


def test_a_poll_scan_ignores_a_folder_whose_only_new_names_are_plyrix_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    album = rig.lib / "A" / "B"
    track = copy_track(rig.lib, "A/B", "1.flac")
    rig.scans = [rig.found(album)] * 3
    listed: list[bytes] = []
    real = arrivals.listing

    def counting(folder: bytes) -> arrivals.Listing | None:
        listed.append(folder)
        return real(folder)

    monkeypatch.setattr(arrivals, "listing", counting)

    rig.play(at(0), at(2), at(60, lyrics_written(track, album)), at(62), at(120), at(122))

    assert rig.entries() == [str(album)]
    # One listing when it was queued and one for the new mtime; the third scan found that
    # mtime remembered, so it listed nothing.
    assert listed == [b(album)] * 2


def test_an_album_queued_by_inotify_is_not_queued_again_by_the_poll_scan_after_its_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    album = rig.lib / "A" / "B"
    track = copy_track(rig.lib, "A/B", "1.flac")
    rig.scans = [rig.found(), rig.found(album)]

    rig.play(at(0, None, track), at(2), at(60, lyrics_written(track, album)), at(62))

    assert rig.entries() == [str(album)]
    assert len(rig.since) == 2


@pytest.mark.parametrize(("interval", "reach"), [(60.0, 120.0), (90.0, 180.0)])
def test_the_poll_window_reaches_back_120_seconds_or_two_intervals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interval: float, reach: float
) -> None:
    rig = PollRig(tmp_path, monkeypatch, interval)

    rig.play(at(0), at(interval), at(2 * interval))

    assert rig.since == [
        rig.start - reach,
        rig.start - reach,
        rig.start + interval - reach,
    ]


def test_remembered_folders_are_forgotten_after_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    album = rig.lib / "A" / "B"
    track = copy_track(rig.lib, "A/B", "1.flac")
    rig.scans = [rig.found(album)] * 3

    rig.play(
        at(0),
        at(2),
        at(3600, lyrics_written(track, album)),
        at(3602),
        at(86_500, lyrics_written(track, album, ".txt")),
        at(86_502),
    )

    assert rig.entries() == [str(album), str(album)]


def test_folders_a_whole_tree_drain_gave_lyrics_can_be_queued_once_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The accepted limit: a whole-tree entry remembers no folder, so the next scan can queue an
    # album its drain wrote lyrics into, and that drain writes nothing.
    monkeypatch.setattr(arrivals, "_TREE_CAP", 1)
    rig = PollRig(tmp_path, monkeypatch)
    one = rig.lib / "A" / "One"
    two = rig.lib / "A" / "Two"
    track = copy_track(rig.lib, "A/One", "1.flac")
    copy_track(rig.lib, "A/Two", "1.flac")
    rig.scans = [rig.found(one, two), rig.found(one), rig.found(one)]

    rig.play(at(0), at(2), at(60, lyrics_written(track, one)), at(62), at(120), at(122))

    assert rig.entries() == [str(rig.lib), str(one)]


def test_a_poll_scan_cut_short_by_stop_queues_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    album = rig.lib / "A" / "B"
    copy_track(rig.lib, "A/B")
    before = rig.status.covered_until

    def cut() -> arrivals.Scan:
        rig.stop.set()
        return rig.found(album, complete=False)()

    rig.scans = [cut]
    rig.play(at(0), at(2), at(4))

    assert rig.entries() == []
    assert rig.status.covered_until == before
    assert len(rig.since) == 1


def test_an_incomplete_poll_scan_leaves_the_next_one_reaching_back_as_far(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    rig.scans = [rig.found(complete=False)]

    rig.play(at(0), at(60))

    assert rig.since == [rig.start - 120, rig.start - 120]


def test_inotify_mode_runs_no_poll_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    rig.status.mode = "inotify"

    rig.play(at(0), at(60), at(120))

    assert rig.since == []


def test_a_complete_poll_scan_moves_covered_until_to_its_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    rig.status.covered_until = rig.start - 5
    seen: list[float | None] = []

    rig.play(at(0), at(60, lambda: seen.append(rig.status.covered_until)))

    assert seen == [rig.start]
    assert rig.status.covered_until == rig.start + 60


def test_a_poll_scan_leaves_covered_until_while_a_catch_up_is_still_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = PollRig(tmp_path, monkeypatch)
    old = rig.start - 7200
    rig.status.covered_until = old
    rig.status.scan_from = old
    rig.status.caught_up = False
    # The catch-up's scan is cut short, so it is still pending when the poll scan runs.
    rig.scans = [lambda: arrivals.Scan((), False), lambda: arrivals.Scan((), True)]

    rig.play(at(0))

    assert len(rig.since) == 2
    assert rig.status.scan_from == old
    assert rig.status.covered_until == old


def mountinfo_for(folder: Path, fstype: str) -> str:
    real = os.path.realpath(folder)
    return (
        f"22 1 0:21 / / rw - ext4 /dev/fixture rw\n30 22 0:30 / {real} rw - {fstype} fixture rw\n"
    )


def test_auto_mode_also_scans_on_a_network_filesystem(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    opts = replace(options(tmp_path, settle=2), poll_interval=60.0)

    start = watch.start_mode(opts, mountinfo=mountinfo_for(lib, "nfs4"))
    mode, line = start.mode, start.line
    assert mode == "poll"
    assert start.problem is None
    assert line is not None
    assert "nfs4" in line
    assert "watch_poll_interval (PLYRIX_WATCH_POLL_INTERVAL)" in line
    assert str(tmp_path) not in line

    local = watch.Start("inotify", None, None)
    assert watch.start_mode(opts, mountinfo=mountinfo_for(lib, "ext4")) == local
    assert watch.start_mode(opts, mountinfo="") == local
    by_hand = replace(opts, watch_mode="inotify")
    assert watch.start_mode(by_hand, mountinfo=mountinfo_for(lib, "nfs4")) == local

    # With that mode and no file event ever arriving, the scan queues a copied album.
    copy_track(lib, "Artist/Album")
    status = watch.Status(started_at=time.time(), mode=mode)
    ticks = iter(float(n) for n in range(1000))
    watch.run(
        opts,
        events=added(quiet(8)),
        clock=lambda: next(ticks),
        stop=threading.Event(),
        say=lambda line: None,
        warn=lambda line: None,
        status=status,
    )
    assert [event.artist_path for event in queued(opts)] == [str(lib / "Artist" / "Album")]


# The storm rule (CONTEXT [Storm rule], ARR-09): the wall clock and file times are set by hand.
T0 = 1_000_000.0
Step2 = tuple[float, list[watch.Event]]


class Storm:
    """Replay timed batches through the loop, with a wall clock and a loop clock moved by hand."""

    def __init__(self, tmp_path: Path, status: watch.Status | None = None) -> None:
        self.opts = options(tmp_path)
        self.wall = Wall(T0)
        self.now = 0.0
        self.status = status or watch.Status(started_at=T0, wall=self.wall)
        self.status.wall = self.wall

    def play(
        self, *steps: Step2, before: dict[float, Callable[[], None]] | None = None
    ) -> list[str]:
        """Run the steps, then 15 quiet seconds, and return the folders queued.

        before maps a step's time to something done just ahead of its batch.
        """
        last = steps[-1][0]
        tail: list[Step2] = [(last + n, []) for n in range(1, 16)]

        def events() -> Iterator[list[watch.Event]]:
            for at, batch in (*steps, *tail):
                self.now = at
                self.wall.at = T0 + at
                if before is not None and at in before:
                    before[at]()
                yield batch

        watch.run(
            self.opts,
            events=events(),
            clock=lambda: self.now,
            stop=threading.Event(),
            say=lambda line: None,
            warn=lambda line: None,
            status=self.status,
        )
        return sorted(str(event.artist_path) for event in queued(self.opts))


def album_with(tmp_path: Path, track_mtime: float, folder_mtime: float | None = None) -> Path:
    """An album whose audio file and folder carry the given times, not the real clock's."""
    track = copy_track(lib_of(tmp_path), "Artist/Album", "01.flac")
    os.utime(track, (track_mtime, track_mtime))
    folder_mtime = T0 - 1000 if folder_mtime is None else folder_mtime
    os.utime(track.parent, (folder_mtime, folder_mtime))
    return track


def modified(path: Path) -> watch.Event:
    return watch.Event(b(path), "modified")


def test_inotify_batches_keep_the_change_kind(tmp_path: Path) -> None:
    root = b(lib_of(tmp_path))
    stop = threading.Event()
    base = os.fsdecode(root)

    def changes() -> Iterator[set[tuple[object, str]]]:
        yield {
            (watchfiles.Change.added, base + "/a.flac"),
            (watchfiles.Change.modified, base + "/b.flac"),
            (watchfiles.Change.deleted, base + "/c.flac"),
        }

    fake = Fake(stop, changes)
    batches = list(watch.inotify_batches(root, stop, lambda line: None, watch_fn=fake))
    assert batches == [
        [
            watch.Event(root + b"/a.flac", "added"),
            watch.Event(root + b"/b.flac", "modified"),
            watch.Event(root + b"/c.flac", "deleted"),
        ]
    ]


def test_a_modified_event_with_old_times_queues_nothing(tmp_path: Path) -> None:
    track = album_with(tmp_path, T0 - 3600)
    assert Storm(tmp_path).play((0, [modified(track), modified(track.parent)])) == []


def test_an_added_event_queues_even_with_old_times(tmp_path: Path) -> None:
    track = album_with(tmp_path, T0 - 3600)
    found = Storm(tmp_path).play((0, [watch.Event(b(track), "added")]))
    assert found == [str(track.parent)]


def test_a_deleted_audio_file_queues_its_folder(tmp_path: Path) -> None:
    track = album_with(tmp_path, T0 - 3600)
    gone = track.parent / "02.flac"
    found = Storm(tmp_path).play((0, [watch.Event(b(gone), "deleted")]))
    assert found == [str(track.parent)]


def test_a_modified_audio_file_with_a_new_mtime_queues_its_folder(tmp_path: Path) -> None:
    track = album_with(tmp_path, T0 + 0.2)
    assert Storm(tmp_path).play((0, [modified(track)])) == [str(track.parent)]


def test_a_new_folder_mtime_alone_queues_a_modified_folder(tmp_path: Path) -> None:
    track = album_with(tmp_path, T0 - 3600, folder_mtime=T0)
    assert Storm(tmp_path).play((0, [modified(track.parent)])) == [str(track.parent)]


def test_the_change_floor_allows_5_seconds_of_skew_and_no_more(tmp_path: Path) -> None:
    track = album_with(tmp_path, T0 - 4.9)
    assert Storm(tmp_path).play((0, [modified(track)])) == [str(track.parent)]
    for entry in spool.entries(options(tmp_path).spool_dir):
        entry.unlink()
    os.utime(track, (T0 - 5.1, T0 - 5.1))
    assert Storm(tmp_path).play((0, [modified(track)])) == []


def test_the_floor_is_the_folders_first_event_in_its_window(tmp_path: Path) -> None:
    track = album_with(tmp_path, T0 - 5.1)
    assert Storm(tmp_path).play((0, [modified(track)]), (0.4, [modified(track)])) == []
    # 4.9 s before the first event is inside its margin but 5.3 s before the second: only a floor
    # that stayed at the first event queues it.
    os.utime(track, (T0 - 4.9, T0 - 4.9))
    assert Storm(tmp_path).play((0, [modified(track)]), (0.4, [modified(track)])) == [
        str(track.parent)
    ]


def test_a_new_settle_window_takes_a_new_floor(tmp_path: Path) -> None:
    def touch(track: Path, when: float) -> Callable[[], None]:
        return lambda: os.utime(track, (when, when))

    # The first window drops the folder; the file then changes 4 s before a modified event at 30.
    first = tmp_path / "first"
    first.mkdir()
    track = album_with(first, T0 - 3600)
    found = Storm(first).play(
        (0, [modified(track)]),
        (15, []),
        (30, [modified(track)]),
        before={30: touch(track, T0 + 26)},
    )
    assert found == [str(track.parent)]

    # A change 10 s before it is outside the new floor, whatever the first window's was.
    second = tmp_path / "second"
    second.mkdir()
    track = album_with(second, T0 - 3600)
    found = Storm(second).play(
        (0, [modified(track)]),
        (15, []),
        (30, [modified(track)]),
        before={30: touch(track, T0 + 20)},
    )
    assert found == []


def scan_taking(wall: Wall, seconds: float, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the folder-time scan with one that finds nothing and takes seconds of wall time."""

    def scan(root: bytes, since: float, *args: object, **kwargs: object) -> arrivals.Scan:
        wall.at += seconds
        return arrivals.Scan((), True)

    monkeypatch.setattr(arrivals, "changed_dirs", scan)


def pending_scan(storm: Storm) -> None:
    storm.status.scan_from = T0 - 1000
    storm.status.caught_up = False


def test_a_change_made_in_place_during_a_long_scan_is_still_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    track = album_with(tmp_path, T0 + 1)
    storm = Storm(tmp_path)
    pending_scan(storm)
    scan_taking(storm.wall, 8, monkeypatch)
    found = storm.play((0, []), (8.3, [modified(track)]))
    assert found == [str(track.parent)]


def test_a_busy_stretch_of_1_second_or_less_keeps_the_receipt_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storm = Storm(tmp_path)
    pending_scan(storm)
    scan_taking(storm.wall, 0.9, monkeypatch)
    track = album_with(tmp_path, T0 + 1.2 - 5.1)
    assert storm.play((0, []), (1.2, [modified(track)])) == []


def test_after_a_busy_stretch_an_attribute_change_can_queue_an_album_changed_during_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    track = album_with(tmp_path, T0 + 0.5)
    storm = Storm(tmp_path)
    pending_scan(storm)
    scan_taking(storm.wall, 8, monkeypatch)
    # The event is an attribute change, but the batch is judged from when the loop went busy, so
    # an album whose audio changed during the scan queues, and its drain writes nothing.
    assert storm.play((0, []), (8.3, [modified(track)])) == [str(track.parent)]


def test_folders_found_by_a_scan_skip_the_storm_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = lib_of(tmp_path)
    caught = copy_track(lib, "Caught/Album", "01.flac")
    polled = copy_track(lib, "Polled/Album", "01.flac")
    for track in (caught, polled):
        os.utime(track, (T0 - 3600, T0 - 3600))
        os.utime(track.parent, (T0 - 3600, T0 - 3600))
    found_by = {"catch-up": caught.parent, "poll": polled.parent}
    calls: list[str] = []

    def scan(root: bytes, since: float, *args: object, **kwargs: object) -> arrivals.Scan:
        calls.append("scan")
        folder = found_by["catch-up" if len(calls) == 1 else "poll"]
        return arrivals.Scan((b(folder),), True, (T0 - 3600,))

    monkeypatch.setattr(arrivals, "changed_dirs", scan)
    storm = Storm(tmp_path)
    storm.status.mode = "poll"
    pending_scan(storm)
    found = storm.play((0, []))
    assert found == sorted(str(folder) for folder in found_by.values())


def test_a_retag_that_restores_the_mtime_queues_nothing(tmp_path: Path) -> None:
    # The documented limit: a tagger that puts the old mtime back is not seen as a change.
    track = album_with(tmp_path, T0 - 3600)
    track.write_bytes(track.read_bytes() + b"x")
    os.utime(track, (T0 - 3600, T0 - 3600))
    os.utime(track.parent, (T0 - 3600, T0 - 3600))
    assert Storm(tmp_path).play((0, [modified(track)])) == []


# The storm breaker (CONTEXT [Storm], ARR-09): 201 folders settling at once open it.
def storm_events(tmp_path: Path, count: int, prefix: str = "S") -> list[bytes]:
    lib = lib_of(tmp_path)
    return [os.fsencode(lib / f"{prefix}{n:03d}" / "Album" / "01.flac") for n in range(count)]


def storm_options(tmp_path: Path) -> watch.Options:
    lib_of(tmp_path)
    return options(tmp_path)


def test_while_the_breaker_is_open_nothing_is_queued_and_the_line_is_said_once(
    tmp_path: Path,
) -> None:
    opts = storm_options(tmp_path)
    lib = lib_of(tmp_path)
    copy_track(lib, "Real/Album", "01.flac")
    wave = storm_events(tmp_path, 201)
    # A second wave while the breaker is open, and one more settle after it.
    batches = [wave, *quiet(10), [os.fsencode(lib / "Real" / "Album" / "01.flac")], *quiet(30)]
    _said, warned = drive(opts, batches)
    assert queued(opts) == []
    assert len([line for line in warned if "more than 200 folders" in line]) == 1
    assert len(warned) == 1


def test_events_are_not_walked_while_the_breaker_is_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opts = storm_options(tmp_path)
    walked: list[bytes] = []
    real = arrivals.classify

    def counting(
        root: bytes, path: bytes, excludes: tuple[str, ...] = ()
    ) -> list[arrivals.Arrival]:
        walked.append(path)
        return real(root, path, excludes)

    monkeypatch.setattr(arrivals, "classify", counting)
    first = storm_events(tmp_path, 201)
    # The wave settles at t=10, which opens the breaker; the batch at t=11 is not walked.
    drive(opts, [first, *quiet(10), storm_events(tmp_path, 50, "T"), *quiet(5)])
    assert len(walked) == 201


def test_a_quiet_breaker_closes_and_events_are_walked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opts = storm_options(tmp_path)
    monkeypatch.setattr(watch, "_STORM_QUIET_SECONDS", 5.0)
    monkeypatch.setattr(arrivals, "changed_dirs", lambda *a, **k: arrivals.Scan((), True))
    lib = lib_of(tmp_path)
    copy_track(lib, "Real/Album", "01.flac")
    real = os.fsencode(lib / "Real" / "Album" / "01.flac")
    _said, warned = drive(opts, [storm_events(tmp_path, 201), *quiet(20), [real], *quiet(15)])
    assert [event.artist_path for event in queued(opts)] == [str(lib / "Real" / "Album")]
    assert len(warned) == 1


def test_after_a_storm_one_scan_queues_what_really_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opts = storm_options(tmp_path)
    monkeypatch.setattr(watch, "_STORM_QUIET_SECONDS", 5.0)
    lib = lib_of(tmp_path)
    found = [lib / f"Found {n}" / "Album" for n in range(3)]
    for folder in found:
        copy_track(lib, str(folder.relative_to(lib)), "01.flac")
    calls: list[float] = []

    def scan(root: bytes, since: float, *args: object, **kwargs: object) -> arrivals.Scan:
        calls.append(since)
        return arrivals.Scan(tuple(b(folder) for folder in found), True)

    monkeypatch.setattr(arrivals, "changed_dirs", scan)
    drive(opts, [storm_events(tmp_path, 201), *quiet(40)])
    assert len(calls) == 1
    assert sorted(event.artist_path for event in queued(opts)) == sorted(str(f) for f in found)


def test_the_storm_scan_reaches_back_600_seconds_before_the_storm_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opts = storm_options(tmp_path)
    monkeypatch.setattr(watch, "_STORM_QUIET_SECONDS", 5.0)
    since: list[float] = []

    def scan(root: bytes, start: float, *args: object, **kwargs: object) -> arrivals.Scan:
        since.append(start)
        return arrivals.Scan((), True)

    monkeypatch.setattr(arrivals, "changed_dirs", scan)
    # The storm began at loop time 10 (the wave settled), and recovery came at 15: the scan starts
    # 5 s plus 600 s before the wall time it runs at.
    wall = Wall(T0)
    status = watch.Status(started_at=T0, wall=wall)
    moments = iter(float(n) for n in range(10_000))

    def events() -> Iterator[list[watch.Event]]:
        for batch in added([storm_events(tmp_path, 201), *quiet(30)]):
            wall.at += 1
            yield batch

    watch.run(
        opts,
        events=events(),
        clock=lambda: next(moments),
        stop=threading.Event(),
        say=lambda line: None,
        warn=lambda line: None,
        status=status,
    )
    assert len(since) == 1
    # Recovery ran on batch 16 (wall T0 + 16); the storm began 5 batches earlier, at wall T0 + 11.
    assert since[0] == pytest.approx(T0 + 11 - 600, abs=1.5)
    assert status.breaker == "closed"


def test_after_a_storm_more_than_200_changed_folders_become_one_tree_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opts = storm_options(tmp_path)
    monkeypatch.setattr(watch, "_STORM_QUIET_SECONDS", 5.0)
    lib = lib_of(tmp_path)
    folders = tuple(os.fsencode(lib / f"F{n:03d}") for n in range(201))
    monkeypatch.setattr(arrivals, "changed_dirs", lambda *a, **k: arrivals.Scan(folders, True))
    drive(opts, [storm_events(tmp_path, 201), *quiet(40)])
    assert [event.artist_path for event in queued(opts)] == [str(lib)]


def test_a_storm_scan_that_is_stopped_part_way_queues_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opts = storm_options(tmp_path)
    monkeypatch.setattr(watch, "_STORM_QUIET_SECONDS", 5.0)
    lib = lib_of(tmp_path)
    folder = copy_track(lib, "Found/Album", "01.flac").parent
    monkeypatch.setattr(
        arrivals, "changed_dirs", lambda *a, **k: arrivals.Scan((b(folder),), False)
    )
    drive(opts, [storm_events(tmp_path, 201), *quiet(40)])
    assert queued(opts) == []


def test_the_health_file_says_when_the_breaker_is_open(tmp_path: Path) -> None:
    opts = health_options(tmp_path)
    assert opts.health_path is not None
    status = watch.Status(started_at=time.time())
    heartbeat = watch.Heartbeat(opts.health_path, opts.spool_dir, status, lambda line: None)
    heartbeat.tick(0.0)
    assert stored(opts.health_path)["breaker"] == "closed"
    status.breaker = "open"
    heartbeat.tick(31.0)
    assert stored(opts.health_path)["breaker"] == "open"


# The audit (CONTEXT [Catch-up] overflow, OPS-01): a watcher that is alive but deaf.
def test_a_deaf_watcher_queues_the_missed_album_and_plyrix_health_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_cli: RunCli
) -> None:
    monkeypatch.setattr(watch, "_HEARTBEAT_SECONDS", 0.2)
    monkeypatch.setattr(watch, "_AUDIT_GRACE_SECONDS", 0.2)
    lib = lib_of(tmp_path)
    opts = replace(
        health_options(tmp_path, settle=0.5), audit_interval=0.5, spool_dir=tmp_path / "spool"
    )
    assert opts.health_path == state_db_path(tmp_path).parent / "watch-health.json"
    stop = threading.Event()
    status = watch.Status(started_at=time.time())
    heartbeat = watch.Heartbeat(opts.health_path, opts.spool_dir, status, lambda line: None)

    def deaf() -> Iterator[list[watch.Event]]:
        while not stop.is_set():
            time.sleep(0.05)
            yield []

    thread = threading.Thread(
        target=watch.run,
        kwargs={
            "options": opts,
            "events": deaf(),
            "clock": time.monotonic,
            "stop": stop,
            "say": lambda line: None,
            "warn": lambda line: None,
            "tickers": (heartbeat,),
            "status": status,
        },
    )
    thread.start()
    try:
        copy_track(lib, "Artist/Album", "01.flac")
        env = {"PLYRIX_MUSIC_ROOT": str(lib), "PLYRIX_LRCLIB_URL": "http://127.0.0.1:1"}
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if len(queued(opts)) == 1 and status.watch_missed == 1:
                time.sleep(0.5)  # the next heartbeat carries the count
                break
            time.sleep(0.05)
        assert [event.artist_path for event in queued(opts)] == [str(lib / "Artist" / "Album")]
        assert stored(opts.health_path)["watch_missed"] == 1

        result = run_cli(["health"], env)

        lines = result.stdout.decode().splitlines()
        assert result.returncode == 1
        assert len(lines) == 1
        assert lines[0].startswith("unhealthy mode=inotify")
        assert "watch_missed=1" in lines[0]
        assert "watch_mode (PLYRIX_WATCH_MODE)" in lines[0]
    finally:
        stop.set()
        thread.join(timeout=10)


class AuditRig(PollRig):
    """An inotify-mode loop over a real tmp library, with the folder scan replaced by a script.

    The wall clock starts at the real time, so folders made by the test are inside the audit's
    window. An audit runs once 100 seconds of loop time have passed.
    """

    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interval: float = 100.0
    ) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.start = time.time()
        self.wall.at = self.start
        self.status = watch.Status(
            started_at=self.start, mode="inotify", covered_until=self.start, wall=self.wall
        )
        self.opts = replace(self.opts, audit_interval=interval)

    def plain(self, *folders: Path, complete: bool = True) -> Callable[[], arrivals.Scan]:
        """Return a scan result for these folders that carries no mtimes."""
        return lambda: arrivals.Scan(tuple(sorted(b(f) for f in folders)), complete)


def ticks(first: int, last: int) -> list[Step]:
    """Quiet batches one second apart, from first to last."""
    return [at(float(n)) for n in range(first, last + 1)]


def audited_album(tmp_path: Path, name: str = "Artist/Album") -> Path:
    return copy_track(lib_of(tmp_path), name, "01.flac").parent


def test_the_audit_counts_a_folder_the_watch_never_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    album = audited_album(tmp_path)
    rig.scans = [rig.found(album)]

    rig.play(at(0), at(5), at(100), *ticks(101, 105))

    assert rig.entries() == [str(album)]
    assert len(rig.since) == 1
    assert rig.status.watch_missed == 1
    assert rig.status.last_audit == health.Audit(at=rig.start + 100, missed=1)


def test_the_audit_reaches_back_past_the_watchs_start_by_60_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)

    rig.play(at(0), at(100), at(200))

    assert rig.since[0] == rig.start - 60
    # The second audit reaches back from the first one's start.
    assert rig.since[1] == rig.start + 100 - 60


def test_the_audit_does_not_count_the_drains_own_lyric_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    album = audited_album(tmp_path)
    rig.scans = [rig.found(album)]

    # Only the drain's .lrc was heard in this period: it moved the folder's time.
    rig.play(at(0), at(50, None, album / "01.lrc"), at(100), *ticks(101, 105))

    assert rig.entries() == []
    assert rig.status.watch_missed == 0
    assert rig.status.last_audit == health.Audit(at=rig.start + 100, missed=0)


def test_a_folder_heard_in_the_previous_period_is_not_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    album = audited_album(tmp_path)
    rig.scans = [rig.plain(album), rig.plain(album), rig.plain(album)]

    seen: list[tuple[list[str], int]] = []

    def look() -> None:
        seen.append((rig.entries(), rig.status.watch_missed))

    # Heard at 50, found at 100 and 200, and forgotten by the audit at 300.
    rig.play(
        at(0),
        at(50, None, album / "01.lrc"),
        at(100),
        at(200),
        at(250, look),
        at(300),
        *ticks(301, 305),
    )

    assert seen == [([], 0)]
    assert rig.entries() == [str(album)]
    assert rig.status.watch_missed == 1


def test_folders_the_catch_up_queued_count_as_heard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    album = audited_album(tmp_path)
    rig.status.scan_from = rig.start - 1000
    rig.status.covered_until = rig.start - 1000
    rig.status.caught_up = False
    rig.scans = [rig.found(album), rig.found(album)]

    rig.play(at(0), at(100), *ticks(101, 105))

    assert len(rig.since) == 2
    assert rig.entries() == [str(album)]
    assert rig.status.watch_missed == 0


def test_a_folder_the_audit_found_is_not_counted_again_while_its_mtime_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch, interval=10.0)
    album = audited_album(tmp_path)
    seen: list[tuple[int, health.Audit | None]] = []

    def look() -> None:
        seen.append((rig.status.watch_missed, rig.status.last_audit))

    rig.scans = [rig.found(album), rig.found(album), rig.found(album)]
    # Audits at 10, 20 and 30, each judged 2 seconds on: the folder's mtime moves, with no event,
    # only before the third.
    rig.play(
        at(0),
        at(10),
        at(20),
        at(22),
        at(23, look),
        at(25, lambda: bump(album, 5)),
        at(30),
        *ticks(31, 35),
    )

    # The second audit found it again with the same mtime: still said, not counted twice.
    assert seen == [(1, health.Audit(at=rig.start + 20, missed=1))]
    assert rig.status.watch_missed == 2


@pytest.mark.parametrize("mode", ["poll", "degraded"])
def test_no_audit_runs_in_poll_or_degraded_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    rig.status.mode = mode
    album = audited_album(tmp_path)
    rig.scans = [rig.found(album)]

    rig.play(at(0), at(100), at(200), *ticks(201, 205))

    assert rig.status.last_audit is None
    assert rig.status.watch_missed == 0


def test_no_audit_runs_while_the_breaker_is_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch, interval=30.0)
    seen: list[tuple[int, health.Audit | None, str]] = []

    def look() -> None:
        seen.append((len(rig.since), rig.status.last_audit, rig.status.breaker))

    # 201 folders settle at t=2 and open the breaker, which stays open for 60 quiet seconds.
    rig.play(
        at(0),
        at(1, None, *[Path(os.fsdecode(path)) for path in storm_events(tmp_path, 201)]),
        *ticks(2, 40),
        at(41, look),
        at(50, look),
    )

    assert seen == [(0, None, "open"), (0, None, "open")]


def test_an_audit_cut_short_by_stop_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    album = audited_album(tmp_path)
    rig.scans = [lambda: arrivals.Scan((b(album),), False)]

    rig.play(at(0), at(100), *ticks(101, 105))

    assert rig.entries() == []
    assert rig.status.watch_missed == 0
    assert rig.status.last_audit is None
    assert rig.status.covered_until == rig.start


def test_a_complete_audit_moves_covered_until_to_its_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    seen: list[float | None] = []

    def look() -> None:
        seen.append(rig.status.covered_until)

    rig.play(at(0), at(99, look), at(100), at(103, look), *ticks(104, 105))

    assert seen == [rig.start, rig.start + 100]
    assert rig.status.covered_until == rig.start + 100


def test_the_audit_leaves_covered_until_while_a_catch_up_is_still_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    old = rig.start - 5000
    rig.status.covered_until = old
    # The catch-up scan is cut short, so the span before the audit's reach is still unlooked at.
    rig.scans = [lambda: arrivals.Scan((), False), lambda: arrivals.Scan((), True)]

    rig.play(at(0), at(100), *ticks(101, 103))

    assert rig.status.covered_until == old


# The soak of 2026-12-21: the hourly audit began 5 seconds into a 31-second copy of 25 albums. Its
# scan held the loop while watchfiles collected the copy's events, and handed them over only after
# the audit had judged, so it called 22 heard folders missed, and the next audit 2 of them again.
def test_a_folder_heard_in_the_batch_after_the_audits_scan_is_not_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    album = audited_album(tmp_path)
    rig.scans = [rig.found(album), rig.found(album)]
    seen: list[tuple[int, health.Audit | None]] = []

    def look() -> None:
        seen.append((rig.status.watch_missed, rig.status.last_audit))

    # The scan at 100 finds the album; its events, raised during the scan, come in the next batch.
    # The second audit finds it again with the same mtime, as no lyric file was written.
    rig.play(
        at(0),
        at(100),
        at(100.3, None, album / "01.flac"),
        *ticks(101, 105),
        at(106, look),
        at(200),
        *ticks(201, 205),
        at(206, look),
    )

    assert seen == [
        (0, health.Audit(at=rig.start + 100, missed=0)),
        (0, health.Audit(at=rig.start + 200, missed=0)),
    ]
    # The audit still queued it: the safety net does not wait for the verdict.
    assert rig.entries() == [str(album)]


def test_the_audit_is_judged_once_the_batches_of_two_seconds_after_its_scan_are_heard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    album = audited_album(tmp_path)
    rig.scans = [rig.found(album)]
    seen: list[health.Audit | None] = []

    def look() -> None:
        seen.append(rig.status.last_audit)

    # The notify thread was behind: the album's event comes in a batch 1.5 seconds after the scan.
    rig.play(
        at(0),
        at(100),
        at(100.3),
        at(101, look),
        at(101.5, None, album / "01.flac"),
        at(102),
        at(103, look),
    )

    assert seen == [None, health.Audit(at=rig.start + 100, missed=0)]
    assert rig.status.watch_missed == 0


def test_a_folder_no_event_reaches_after_the_audits_scan_is_still_missed_and_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch)
    album = audited_album(tmp_path)
    other = audited_album(tmp_path, "Other/Album")
    rig.scans = [rig.found(album, other)]

    # Only the other album is heard after the scan; the first one no event ever reaches.
    rig.play(at(0), at(100), at(100.3, None, other / "01.flac"), *ticks(101, 105))

    assert rig.status.watch_missed == 1
    assert rig.status.last_audit == health.Audit(at=rig.start + 100, missed=1)
    assert rig.entries() == [str(album), str(other)]


def test_a_folder_found_again_is_not_said_again_once_an_event_reached_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = AuditRig(tmp_path, monkeypatch, interval=10.0)
    album = audited_album(tmp_path)
    rig.scans = [rig.found(album), rig.found(album)]

    # Missed by the audit at 10, then heard at 15 by a change that left the folder's mtime alone.
    rig.play(at(0), at(10), *ticks(11, 14), at(15, None, album / "01.flac"), at(20), *ticks(21, 25))

    assert rig.status.watch_missed == 1
    assert rig.status.last_audit == health.Audit(at=rig.start + 20, missed=0)


def test_the_audit_waits_for_the_events_its_scan_held_back_on_a_real_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = lib_of(tmp_path)
    opts = replace(options(tmp_path, settle=0.5), audit_interval=0.5)
    stop = threading.Event()
    status = watch.Status(started_at=time.time(), mode="inotify", covered_until=time.time())
    scanning = threading.Event()
    copied = threading.Event()
    real = arrivals.changed_dirs

    def slow(root: bytes, since: float, *args: object, **kwargs: object) -> arrivals.Scan:
        # The first scan is as slow as the soak's: an album lands in the library while it runs.
        if not scanning.is_set():
            scanning.set()
            copied.wait(10)
        return real(root, since, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(arrivals, "changed_dirs", slow)
    thread = threading.Thread(
        target=watch.run,
        kwargs={
            "options": opts,
            "events": watch.inotify_batches(b(lib), stop, lambda line: None),
            "clock": time.monotonic,
            "stop": stop,
            "say": lambda line: None,
            "warn": lambda line: None,
            "status": status,
        },
    )
    thread.start()
    try:
        assert scanning.wait(10)
        album = copy_track(lib, "Artist/Album", "01.flac").parent
        copy_track(lib, "Artist/Album", "02.flac")
        copied.set()
        deadline = time.monotonic() + 10
        while status.last_audit is None and time.monotonic() < deadline:
            time.sleep(0.05)
        first = status.last_audit
        deadline = time.monotonic() + 10
        while not queued(opts) and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        stop.set()
        thread.join(timeout=10)

    assert first is not None
    assert first.missed == 0
    assert status.watch_missed == 0
    assert [event.artist_path for event in queued(opts)] == [str(album)]

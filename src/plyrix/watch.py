"""The arrival watcher: it queues folders of new audio once they settle.

It hears changes under music_root, waits until a folder has been quiet for the settle time, and
puts one Lidarr-shaped event in the spool, which a drain turns into lyric files. It never writes in
the library and never opens the state database. It is the only module that imports watchfiles
and the only one that imports subprocess: it starts one `plyrix drain` child at a time, which does
the work, and judges from the spool and the child's counts whether to start another.
"""

import os
import signal
import subprocess  # noqa: TID251, S404 -- the watcher's one child is the only spawn plyrix makes
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import NamedTuple, Protocol

import watchfiles

from plyrix import arrivals, guard, health, lidarr, mounts, report, settle, spool
from plyrix.domain import show

# A tick at least this often, in milliseconds, so the settle rule is checked on a quiet tree.
_TICK_MS = 500
# A grouping window, in milliseconds; watchfiles' own default of 1600 is far too slow.
_DEBOUNCE_MS = 200
_STEP_MS = 50
# A watch that died says so at most this often.
_RESTART_NOTICE_SECONDS = 60.0
# A restart walks the whole library to add its watches, so a watch that keeps dying waits this
# long before the first restart, doubling up to the longest; a batch with changes in it resets it,
# and so does a watch that has run this long since its first tick. A quiet tick right after a
# restart proves nothing: the watch that keeps dying would never back off.
_RESTART_FIRST_SECONDS = 1.0
_RESTART_LONGEST_SECONDS = 60.0
_RESTART_STABLE_SECONDS = 30.0
# How long to wait between looks for a music_root that has gone.
_ROOT_POLL_SECONDS = 2.0
# CONTEXT [Backoff]: a drain that can't progress (LRCLIB down, the daily run holding the lock)
# must not be restarted in a tight loop, so each stalled drain doubles the wait, up to the longest.
# A new album must never wait behind a backoff for more than the first wait, so a new entry name
# resets it; comparing queue sizes would mistake an arrival for a stall. An album whose file keeps
# changing must not be relaunched every watch_settle seconds for ever, so after this many
# waiting-only drains in a row the relaunch steps up the same schedule.
_FIRST_WAIT = 30.0
_LONGEST_WAIT = 300.0
_WAITING_RUNS_BEFORE_STEP = 3
# How long a stopping child gets to end before it is killed. Safe, as intents are recorded before
# writes and recover() finishes or rolls back on the next run.
_STOP_WAIT_SECONDS = 10.0
# How long a child gets to die after SIGKILL. One in uninterruptible I/O (a hung network mount) may
# not die even then, and the watcher must go on without it.
_KILL_WAIT_SECONDS = 5.0
# Each tick reads the child's pipes this long, so a full pipe can never stall it.
_READ_SECONDS = 0.05
# CONTEXT [Health]: the heartbeat is rewritten about every 30 seconds, so the 2 minutes plyrix
# health calls stale are four missed writes. A health file that can't be written says so at most
# this often.
_HEARTBEAT_SECONDS = 30.0
_HEALTH_WARN_SECONDS = 60.0
# CONTEXT [Catch-up]: the catch-up scan reaches back this far before covered_until, for clock
# skew between the watcher and a remote writer. It reaches back at least watch_max_wait too, as a
# folder still settling when the watcher stopped can have last changed that long before it.
_SKEW_SECONDS = 600.0
# CONTEXT [Mounts]: the poll scan reaches back past the last scan's start by this much, or two
# intervals if longer, because NFS attribute caching can hold a folder's new mtime back for a
# while (RESEARCH A6), and a change held back that long is still seen by a later scan.
_POLL_MARGIN_SECONDS = 120.0
# A drain's own lyric files move a folder's time, so the watcher remembers each folder it queued
# while the poll scan is on, and skips a later change that only adds sidecars. A day outlasts any
# drain, and the daily run covers whatever is forgotten.
_QUEUED_MEMORY_SECONDS = 86400.0
# CONTEXT [Storm rule]: a settled folder no file was added to, removed from or renamed in is queued
# only if the folder or one of its audio files has an mtime at or after its first event in the
# window, less this margin. Filesystems that keep mtimes to 1 or 2 seconds (ext3, FAT, exFAT) round
# a write's time down, and the kernel's coarse clock lags time.time() by milliseconds; a file
# changed less than 5 seconds before an attribute change is queued, which is harmless.
_CHANGE_SKEW_SECONDS = 5.0
# watchfiles hands a batch over within its debounce of the events in it, but keeps collecting while
# the loop works and hands everything over on the next call. After the loop spent more than this
# between receiving a batch and asking for the next (a folder scan, a long subtree walk), the next
# batch's events may date from any moment since the previous batch, so its folders are judged from
# then. A second keeps a 2-second mtime plus watchfiles' 250 ms of batching inside the 5-second
# margin, and judging from the earlier time errs toward queuing (at worst a no-op drain).
_BUSY_SECONDS = 1.0
# CONTEXT [Storm]: the breaker closes after this many seconds with no events. RESEARCH A8 [ASSUMED]:
# the 200 folders and 10 minutes are CONTEXT's, this quiet time is not.
_STORM_QUIET_SECONDS = 60.0
# CONTEXT [Plex retry]: Plex scans a new album about 10 seconds after it lands (spike 002), so a
# drain that wrote lyrics before that left the album unlisted. The watcher then asks for the
# refresh again at these times after that drain, and every _RETRY_EVERY seconds up to _RETRY_UNTIL.
_RETRY_FIRST = (20.0, 60.0, 300.0)
_RETRY_EVERY = 300.0
_RETRY_UNTIL = 3600.0
# The counts of a drain's stdout that say an album's lyrics did not reach Plex.
_PLEX_LEFT = ("not_in_plex", "left_by_limit", "refresh_failed")
# CONTEXT [Catch-up]: the audit reaches back this far before the previous audit's start, for the
# same clock skew the catch-up scan allows for, so a folder changed just before that start is
# looked at twice rather than missed. A folder an event reached is in a heard set, so twice is safe.
_AUDIT_MARGIN_SECONDS = 60.0
# The audit's scan holds the loop while watchfiles keeps collecting, and what it collected is handed
# over only on the loop's next call, so a folder that changed during the scan is found before its
# event is heard. The audit queues what it found at once, but says which of it the watch missed
# only on the first batch this long after its scan ended, so an event the notify thread had not yet
# read when the scan ended is heard first. On the soak of 2026-12-21 an hourly audit began 5
# seconds into a 31-second copy of 25 albums and held the loop about 110 seconds; without this it
# counted 22 folders the watch had heard.
_AUDIT_GRACE_SECONDS = 2.0
# The modes in which the folder scan runs beside inotify.
_SCANNING_MODES = ("poll", "degraded")
# CONTEXT [Mounts]: the one line said when the watch can't hold the library, at start or later.
_LIMIT_LINE = (
    "plyrix: the inotify watch limit (fs.inotify.max_user_watches) is too low for this library, "
    "so the watcher only scans its folders, every watch_poll_interval "
    "(PLYRIX_WATCH_POLL_INTERVAL) seconds; raise the limit and restart it to use file events"
)
_STORM_LINE = (
    "plyrix: more than 200 folders changed within 10 minutes (a bulk chown or chmod?), so the "
    "watcher stops queuing them one by one; once changes stop it scans folder times for what "
    "really arrived"
)
_OVERRAN_LINE = (
    "plyrix: a child of the watcher ran past watch_drain_timeout (PLYRIX_WATCH_DRAIN_TIMEOUT) "
    "and was stopped; its albums stay queued"
)
_FIRST_START = (
    "plyrix: this is the first watch here, so nothing added before now is queued; "
    "run plyrix run once if it has not run since that music arrived"
)


@dataclass(frozen=True)
class Options:
    """What the loop needs: the real path of music_root, where to queue, and the timing."""

    root: bytes
    spool_dir: Path
    settle: float
    max_wait: float
    verbose: bool
    config_file: Path | None = None
    excludes: tuple[str, ...] = ()
    health_path: Path | None = None
    watch_mode: str = "auto"
    poll_interval: float = 60.0
    audit_interval: float = 3600.0
    drain_timeout: float = 3600.0


def drain_command(options: Options, *, refresh_only: bool = False) -> list[str]:
    """Return the child's argv: this interpreter, so no PATH lookup, and no shell.

    -P keeps the working directory off sys.path, which -m puts first, so a plyrix.py or plyrix/
    folder beside where the watcher was started is never run in place of the installed package.
    The Plex retry is this same drain with a hidden flag, so `plyrix drain` stays the only program
    the watcher starts (CLAUDE.md process model, CONTEXT [Plex retry]).
    """
    command = [sys.executable, "-P", "-m", "plyrix", "drain", "--quiet"]
    if refresh_only:
        command.append("--refresh-only")
    if options.config_file is not None:
        command += ["--config", os.fspath(options.config_file)]
    return command


def retry_slots(start: float) -> tuple[float, ...]:
    """Return when the Plex refresh is retried after a drain that ended at start.

    20 seconds, 1 minute and 5 minutes after it, then every 5 minutes up to an hour: 14 times.
    """
    later = []
    at = _RETRY_FIRST[-1] + _RETRY_EVERY
    while at <= _RETRY_UNTIL:
        later.append(at)
        at += _RETRY_EVERY
    return tuple(start + offset for offset in (*_RETRY_FIRST, *later))


class Event(NamedTuple):
    """One change heard under music_root: its path, and its kind (added, modified or deleted).

    watchfiles reports a created file or folder, and the far end of a rename, as added; a removed
    one, or the near end of a rename, as deleted; and attribute and content changes as modified.
    """

    path: bytes
    kind: str


_ADDED = "added"
_DELETED = "deleted"


class Ticker(Protocol):
    """Work that runs once per batch, after queueing, and when the loop ends."""

    def tick(self, now: float) -> None: ...

    def shutdown(self) -> None: ...


@dataclass
class Status:
    """What the watcher knows of itself, shared by the loop, the supervisor and the heartbeat.

    Times are wall-clock epoch seconds, as the reader of the health file is another process; the
    settle loop keeps its own monotonic clock.
    """

    started_at: float
    mode: str = "inotify"
    last_event: float | None = None
    last_drain: health.Drain | None = None
    last_retry: health.Retry | None = None
    watch_missed: int = 0
    # Everything that changed before this was seen by a watch or a completed scan.
    covered_until: float | None = None
    caught_up: bool = True
    # "open" while the storm breaker is dropping folders instead of queuing them.
    breaker: str = "closed"
    # The last complete audit of folder times, in inotify mode.
    last_audit: health.Audit | None = None
    # Where the pending scan starts from, or None when none is pending.
    scan_from: float | None = None
    wall: Callable[[], float] = field(default=time.time, repr=False, compare=False)

    def heard(self) -> None:
        """Note that a change was heard under music_root."""
        self.last_event = self.wall()

    def gap(self) -> None:
        """Note that the watch was deaf for a while, so a scan must reach back to covered_until.

        Coverage stays where it was: only a completed scan moves it, through cover.
        """
        if self.scan_from is None:
            self.scan_from = self.wall() if self.covered_until is None else self.covered_until
        self.caught_up = False

    def cover(self, since: float, scan_start: float) -> None:
        """Move covered_until to scan_start after a complete scan that began at since.

        Coverage stays one unbroken span: a scan that began after covered_until left a stretch
        nobody looked at, so it moves nothing.
        """
        if self.covered_until is None or since <= self.covered_until:
            self.covered_until = scan_start

    def drained(self, exit_code: int, counts: dict[str, int]) -> None:
        """Note the drain that just ended: its exit code and the counts it printed."""
        self.last_drain = health.Drain(
            at=self.wall(),
            exit=exit_code,
            drained=counts.get("drained", 0),
            written=counts.get("written", 0),
            waiting=counts.get("waiting", 0),
        )

    def retried(self, exit_code: int, not_in_plex: int) -> None:
        """Note the Plex retry that just ended: its exit code and the albums Plex still lacked."""
        self.last_retry = health.Retry(at=self.wall(), exit=exit_code, not_in_plex=not_in_plex)


class Heartbeat:
    """Rewrite the health file every 30 seconds, and once more, stopped, when the watcher ends.

    The first tick writes at once. The file holds times, counts and a mode, never a path. A write
    that fails warns at most once a minute and never stops the watcher: the reader then sees a
    stale file, which is the truth.
    """

    def __init__(
        self,
        path: Path,
        spool_dir: Path,
        status: Status,
        warn: Callable[[str], None],
    ) -> None:
        self._path = path
        self._spool_dir = spool_dir
        self._status = status
        self._warn = warn
        self._due: float | None = None
        self._last_warned: float | None = None
        self._now = 0.0

    def tick(self, now: float) -> None:
        self._now = now
        if self._due is None or now >= self._due:
            self._due = now + _HEARTBEAT_SECONDS
            self._write(stopped=False)

    def shutdown(self) -> None:
        self._write(stopped=True)

    def _write(self, *, stopped: bool) -> None:
        status = self._status
        wall = status.wall()
        oldest: float | None = None
        try:
            names = spool.entries(self._spool_dir)
        except OSError:
            names = []
        depth = len(names)
        stamps = [stamp for stamp in map(spool.queued_at, names) if stamp is not None]
        if stamps:
            oldest = max(0.0, wall - min(stamps))
        snapshot = health.Snapshot(
            heartbeat=wall,
            started_at=status.started_at,
            mode=status.mode,
            stopped=stopped,
            last_event=status.last_event,
            queue_depth=depth,
            oldest_entry_age=oldest,
            last_drain=status.last_drain,
            last_retry=status.last_retry,
            watch_missed=status.watch_missed,
            covered_until=status.covered_until,
            caught_up=status.caught_up,
            breaker=status.breaker,
            last_audit=status.last_audit,
        )
        try:
            report.write(self._path, health.payload(snapshot), parents=True)
        except OSError:
            if self._last_warned is None or self._now - self._last_warned >= _HEALTH_WARN_SECONDS:
                self._last_warned = self._now
                self._warn(
                    "plyrix: the watcher's health file beside state_db (PLYRIX_STATE_DB) can't "
                    "be written, so plyrix health will call the watcher stale"
                )


def inotify_batches(
    root: bytes,
    stop: threading.Event,
    warn: Callable[[str], None],
    *,
    watch_fn: Callable[..., Iterable[Iterable[tuple[object, str]]]] = watchfiles.watch,
    clock: Callable[[], float] = time.monotonic,
    on_gap: Callable[[], None] | None = None,
    on_degraded: Callable[[], None] | None = None,
) -> Iterator[list[Event]]:
    """Yield each batch of changes under root, sorted by path, and an empty list on a quiet tick.

    watch_filter is None because the default one drops events under folders such as .git, and
    plyrix's own allow-list is the only filter. The watch is started again, after a growing wait,
    when it dies: for a file name that is not UTF-8, which watchfiles raises as a plain
    RuntimeError, for any other watcher error, and for a root that was deleted or is not there
    yet. A message names a setting, never a file.

    on_gap is called each time the watch stops hearing, before the wait to start it again: what
    changed meanwhile is never reported, so the caller must scan for it.

    The watch is not retried for ever. An error naming the watch limit calls on_degraded and ends
    the generator at once, and so do two other OSErrors with no batch between them: the caller
    then scans instead, and the watcher says so once.
    """
    last_notice: float | None = None
    delay = _RESTART_FIRST_SECONDS
    failures = 0

    def degrade() -> None:
        gap()
        if on_degraded is not None:
            on_degraded()

    def gap() -> None:
        if on_gap is not None:
            on_gap()

    def notice(message: str) -> None:
        nonlocal last_notice
        now = clock()
        if last_notice is None or now - last_notice >= _RESTART_NOTICE_SECONDS:
            last_notice = now
            warn(message)

    while not stop.is_set():
        up_since: float | None = None
        try:
            for changes in watch_fn(
                os.fsdecode(root),
                watch_filter=None,
                # A folder this uid can't read is one the walker skips too, so it must not stop
                # the watch from starting.
                ignore_permission_denied=True,
                debounce=_DEBOUNCE_MS,
                step=_STEP_MS,
                rust_timeout=_TICK_MS,
                yield_on_timeout=True,
                stop_event=stop,
            ):
                batch = sorted(Event(os.fsencode(path), _kind_of(kind)) for kind, path in changes)
                now = clock()
                if up_since is None:
                    up_since = now
                if batch or now - up_since >= _RESTART_STABLE_SECONDS:
                    delay = _RESTART_FIRST_SECONDS
                    failures = 0
                yield batch
                if any(_root_deleted(root, event) for event in batch):
                    # The watch of a deleted root stays silent for good, even once it is back.
                    gap()
                    yield from _wait_for_root(root, stop, warn)
                    break
        except RuntimeError as error:
            if _is_limit(error):
                degrade()
                return
            # watchfiles raises the same type for every error in its watcher thread, and puts the
            # file name in the message of the one it raises for a name that isn't UTF-8.
            gap()
            if "Unable to decode path" in str(error):
                notice(
                    "plyrix: a file name that is not UTF-8 stopped the watch for a moment; "
                    "restarting, and the watcher scans what changed meanwhile"
                )
            else:
                notice("plyrix: the watch stopped on an error; restarting")
            yield from _pause(stop, delay)
            delay = min(delay * 2, _RESTART_LONGEST_SECONDS)
        except FileNotFoundError:
            # A subfolder deleted while the watches are added raises this too, with the root there.
            gap()
            if os.path.isdir(root):
                yield from _pause(stop, delay)
                delay = min(delay * 2, _RESTART_LONGEST_SECONDS)
            else:
                yield from _wait_for_root(root, stop, warn)
        except OSError as error:
            if _is_limit(error):
                degrade()
                return
            # A folder that can't be watched, or another resource limit. Once more, then scan.
            failures += 1
            if failures >= 2:
                degrade()
                return
            gap()
            notice(
                "plyrix: the watch could not be started (a folder's permissions or a system "
                "limit); retrying"
            )
            yield from _pause(stop, delay)
            delay = min(delay * 2, _RESTART_LONGEST_SECONDS)


def _is_limit(error: Exception) -> bool:
    """Say whether a watch error is the inotify watch limit, which a retry can't fix."""
    return "watch limit" in str(error).lower()


def idle_batches(stop: threading.Event) -> Iterator[list[Event]]:
    """Yield an empty batch every tick until stop: the loop's clock when no watch is running."""
    while not stop.is_set():
        stop.wait(_TICK_MS / 1000)
        if stop.is_set():
            return
        yield []


def _kind_of(kind: object) -> str:
    """Return the name of a watchfiles change: added, modified or deleted."""
    return kind.name if isinstance(kind, watchfiles.Change) else "modified"


def _root_deleted(root: bytes, event: Event) -> bool:
    return event.kind == _DELETED and event.path.rstrip(b"/") == root.rstrip(b"/")


class _Waiting(list[Event]):
    """The empty batch of a tick while the watch is down.

    The loop still ticks its heartbeat and supervisor on it, but runs no catch-up scan or audit:
    a scan now would end before the watch is back, and what changed after it would be missed.
    """


def _pause(stop: threading.Event, seconds: float) -> Iterator[list[Event]]:
    """Wait up to seconds, or until stop, yielding a waiting batch every tick.

    The loop that reads the batches ticks the heartbeat and the supervisor, so a restart wait or
    a wait for a missing root must not block it: a drain child still has to be collected and its
    ceiling enforced, and the health file must keep saying why nothing is happening.
    """
    left = seconds
    while left > 0 and not stop.is_set():
        step = min(left, _TICK_MS / 1000)
        stop.wait(step)
        left -= step
        yield _Waiting()


def _wait_for_root(
    root: bytes, stop: threading.Event, warn: Callable[[str], None]
) -> Iterator[list[Event]]:
    warn("plyrix: music_root (PLYRIX_MUSIC_ROOT) is gone; waiting for it to come back")
    while not stop.is_set() and not os.path.isdir(root):
        yield from _pause(stop, _ROOT_POLL_SECONDS)


def run(
    options: Options,
    *,
    events: Iterable[Sequence[Event]],
    clock: Callable[[], float],
    stop: threading.Event,
    say: Callable[[str], None],
    warn: Callable[[str], None],
    tickers: Sequence[Ticker] = (),
    status: Status | None = None,
) -> None:
    """Queue each folder that has had no change for the settle time, until stop is set.

    Each ticker is ticked after every batch and shut down, in order, when the loop ends.

    CONTEXT [Storm rule]: a folder that settles is queued only if something in it really changed.
    A file or folder added, removed or renamed in it, or a folder a scan found, always counts. A
    folder reached only by modified events counts when its own mtime or a direct audio file's is at
    or after the first event it had in this settle window, less _CHANGE_SKEW_SECONDS, so a
    chmod, chown or touch -a over any number of albums queues none of them.
    """
    settler = settle.Settler(options.settle, options.max_wait)
    breaker = settle.Breaker(quiet=_STORM_QUIET_SECONDS)
    said = False
    # Folders to run whole, with no track list: a tree past the arrivals cap.
    trees: set[bytes] = set()
    poll = _Poll()
    wall = time.time if status is None else status.wall
    audit = _Audit(options.audit_interval, wall() if status is None else status.started_at)
    announced = False
    # Per folder in a settle window: the wall time its first event is judged from, and whether an
    # added or deleted event, or a scan, already says it changed.
    floors: dict[bytes, float] = {}
    really: set[bytes] = set()
    received: float | None = None
    asked: float | None = None
    try:
        for batch in events:
            now = clock()
            heard_at = wall()
            floor = heard_at
            if received is not None and asked is not None and asked - received > _BUSY_SECONDS:
                floor = received
            received = heard_at
            if batch and status is not None:
                status.heard()
            if options.verbose and not announced:
                announced = True
                say("plyrix: watching music_root (PLYRIX_MUSIC_ROOT)")
            polling = status is not None and status.mode in _SCANNING_MODES
            down = isinstance(batch, _Waiting)
            if breaker.is_open:
                # A storm: events are not walked, and only the quiet time matters.
                if batch:
                    breaker.activity(now)
            else:
                for event in batch:
                    audit.hear_path(event.path)
                    for arrival in arrivals.classify(options.root, event.path, options.excludes):
                        audit.hear(arrival)
                        settler.changed(arrival.folder, now)
                        floors.setdefault(arrival.folder, floor)
                        if event.kind in (_ADDED, _DELETED):
                            really.add(arrival.folder)
                        if arrival.tree:
                            trees.add(arrival.folder)
                if (
                    status is not None
                    and status.scan_from is not None
                    and not stop.is_set()
                    and not down
                ):
                    for arrival in _catch_up(options, status, stop, clock, tickers):
                        audit.hear(arrival)
                        settler.changed(arrival.folder, clock())
                        floors.setdefault(arrival.folder, floor)
                        really.add(arrival.folder)
                        if arrival.tree:
                            trees.add(arrival.folder)
                if status is not None and polling and poll.due(now, options.poll_interval):
                    for arrival in _poll_scan(options, status, poll, stop, clock, tickers, now):
                        audit.hear(arrival)
                        settler.changed(arrival.folder, now)
                        floors.setdefault(arrival.folder, floor)
                        really.add(arrival.folder)
                        if arrival.tree:
                            trees.add(arrival.folder)
                # After this batch's events and scans are heard, and only on a live watch: a
                # watch that went down drops what it held, and the catch-up hears that instead.
                if status is not None and not down and audit.ready(now):
                    _judge(status, audit)
                if (
                    status is not None
                    and status.mode == "inotify"
                    and not stop.is_set()
                    and not down
                    and audit.due(now)
                ):
                    for arrival in _audit(options, status, audit, stop, clock, tickers, now):
                        settler.changed(arrival.folder, clock())
                        floors.setdefault(arrival.folder, floor)
                        really.add(arrival.folder)
                        if arrival.tree:
                            trees.add(arrival.folder)
            due = settler.due(now)
            # The breaker counts every settled folder before the storm rule stats any of them.
            if breaker.settled(len(due), now):
                for folder in due:
                    poll.settled(folder)
                    floors.pop(folder, None)
                    really.discard(folder)
                    trees.discard(folder)
                due = []
                if not said:
                    said = True
                    warn(_STORM_LINE)
                if status is not None:
                    status.breaker = "open"
            for folder in due:
                poll.settled(folder)
                first = floors.pop(folder, None)
                counts = folder in really
                really.discard(folder)
                if not counts and first is not None:
                    counts = arrivals.changed_since(
                        options.root, folder, first - _CHANGE_SKEW_SECONDS, options.excludes
                    )
                if not counts:
                    trees.discard(folder)
                    continue
                try:
                    if folder in trees:
                        trees.discard(folder)
                        _queue_tree(options, folder, say)
                    elif _queue(options, folder, say) and polling and status is not None:
                        poll.remember(folder, status.wall())
                except (spool.SpoolError, OSError):
                    warn(
                        "plyrix: lidarr_spool (PLYRIX_LIDARR_SPOOL) can't be written, so an "
                        "album was not queued; the next daily run will cover it"
                    )
            began = breaker.recovered(now)
            if began is not None:
                said = False
                if status is not None:
                    status.breaker = "closed"
                for arrival in _storm_scan(options, status, began, now, wall, stop, clock, tickers):
                    audit.hear(arrival)
                    settler.changed(arrival.folder, clock())
                    floors.setdefault(arrival.folder, wall())
                    really.add(arrival.folder)
                    if arrival.tree:
                        trees.add(arrival.folder)
            for ticker in tickers:
                ticker.tick(now)
            asked = wall()
            if stop.is_set():
                break
    finally:
        _shut_down(tickers)


class _Heard:
    """The folders events or scans reached in one audit period, and the trees they covered whole."""

    def __init__(self) -> None:
        self.folders: set[bytes] = set()
        self.trees: set[bytes] = set()

    def __contains__(self, folder: bytes) -> bool:
        return folder in self.folders or any(
            folder.startswith(tree.rstrip(b"/") + b"/") for tree in self.trees
        )


@dataclass(frozen=True)
class _Held:
    """A complete audit not yet judged: its wall-clock start, when to judge it on the loop clock,
    the folders it found that no event had reached when its scan ended, and those of them it found
    again from the audit before."""

    at: float
    after: float
    new: tuple[bytes, ...]
    again: tuple[bytes, ...]


class _Audit:
    """The hourly audit's memory: when it is next due, and two periods of folders it has heard.

    RESEARCH Pitfall 2: watchfiles drops an inotify queue overflow silently, so the audit scans
    folder times and counts a found folder no event reached. A drain's own lyric files move a
    folder's time too, so every event path and its parent folder count as heard, not only audio
    arrivals, and so do the folders the other scans queued. Two periods are kept, as the scan
    reaches back past the last audit's start. The scan's reach overlaps the last one's, so a
    folder found twice with the mtime it had the first time is not counted twice. A found folder
    is judged only once the events held back during the scan are heard (_AUDIT_GRACE_SECONDS), and
    the next audit waits for that.
    """

    def __init__(self, interval: float, started: float) -> None:
        self.interval = interval
        # The wall-clock start of the last complete audit, or the watch's own start.
        self.since = started
        self.next_at: float | None = None
        self.this = _Heard()
        self.last = _Heard()
        # Each folder the last audit found, with the mtime it was found with.
        self.accounted: dict[bytes, float] = {}
        # Those of them that no event reached.
        self.unheard: set[bytes] = set()
        # The last complete audit, until it is judged.
        self.pending: _Held | None = None

    def due(self, now: float) -> bool:
        if self.next_at is None:
            self.next_at = now + self.interval
        return self.pending is None and now >= self.next_at

    def ready(self, now: float) -> bool:
        """Say whether the last audit can be judged: the batches after its scan are heard."""
        return self.pending is not None and now >= self.pending.after

    def hear_path(self, path: bytes) -> None:
        self.this.folders.add(path)
        self.this.folders.add(os.path.dirname(path))

    def hear(self, arrival: arrivals.Arrival) -> None:
        self.this.folders.add(arrival.folder)
        if arrival.tree:
            self.this.trees.add(arrival.folder)

    def heard(self, folder: bytes) -> bool:
        return folder in self.this or folder in self.last

    def hold(self, scan: arrivals.Scan, at: float, after: float) -> list[bytes]:
        """Hold the scan's folders no event has reached yet for judging, and return the new ones.

        A folder found again with the mtime it had before is not new: it is queued and counted
        already, but the audit still reports it while no event has reached it, as the watch has
        not started hearing yet.
        """
        aligned = len(scan.mtimes) == len(scan.folders)
        found: dict[bytes, float] = {}
        new: list[bytes] = []
        again: list[bytes] = []
        for index, folder in enumerate(scan.folders):
            if aligned:
                mtime = scan.mtimes[index]
                found[folder] = mtime
                if self.accounted.get(folder) == mtime:
                    if folder in self.unheard and not self.heard(folder):
                        again.append(folder)
                    continue
            if not self.heard(folder):
                new.append(folder)
        self.accounted = found
        self.pending = _Held(at, after, tuple(new), tuple(again))
        return new

    def judge(self) -> tuple[health.Audit, int] | None:
        """Return the held audit with the folders no event has reached even now, and how many of
        them are new; None when no audit is held."""
        pending, self.pending = self.pending, None
        if pending is None:
            return None
        new = [folder for folder in pending.new if not self.heard(folder)]
        again = [folder for folder in pending.again if not self.heard(folder)]
        self.unheard = {*new, *again}
        return health.Audit(at=pending.at, missed=len(new) + len(again)), len(new)

    def rotate(self, started: float) -> None:
        self.since = started
        self.last = self.this
        self.this = _Heard()


def _audit(
    options: Options,
    status: Status,
    audit: _Audit,
    stop: threading.Event,
    clock: Callable[[], float],
    tickers: Sequence[Ticker],
    now: float,
) -> list[arrivals.Arrival]:
    """Audit folder times, and queue the changed folders no event has reached yet.

    A complete audit moves coverage to its start through Status.cover, starts a new period, and
    is held until _judge counts it: the events raised during its scan are heard first. One cut
    short by stop records nothing and leaves everything as it was. The folders it finds skip the
    storm rule: it found them by their folder times.
    """
    audit.next_at = now + audit.interval
    start = status.wall()
    since = audit.since - _AUDIT_MARGIN_SECONDS

    def progress() -> None:
        for ticker in tickers:
            ticker.tick(clock())

    scan = arrivals.changed_dirs(
        options.root, since, options.excludes, stop=stop.is_set, progress=progress
    )
    if not scan.complete:
        return []
    unheard = audit.hold(scan, start, clock() + _AUDIT_GRACE_SECONDS)
    status.cover(since, start)
    audit.rotate(start)
    return arrivals.capped(options.root, unheard)


def _judge(status: Status, audit: _Audit) -> None:
    """Record the held audit: the folders it found that no event has reached even now (new ones,
    plus those found again that the watch still has not heard), counting the new ones as missed."""
    judged = audit.judge()
    if judged is None:
        return
    status.last_audit, new = judged
    status.watch_missed += new


def _storm_scan(
    options: Options,
    status: Status | None,
    began: float,
    now: float,
    wall: Callable[[], float],
    stop: threading.Event,
    clock: Callable[[], float],
    tickers: Sequence[Ticker],
) -> list[arrivals.Arrival]:
    """Scan folder times from the storm's start, once the storm is over, and return what to settle.

    chown and chmod move ctime, not folder mtime, so only folders that gained or lost entries are
    found; more than 200 of them become one tree arrival. As with the catch-up scan, coverage moves
    only when the scan walked the whole tree.
    """
    scan_start = wall()
    since = scan_start - (now - began) - max(_SKEW_SECONDS, options.max_wait)

    def progress() -> None:
        for ticker in tickers:
            ticker.tick(clock())

    scan = arrivals.changed_dirs(
        options.root, since, options.excludes, stop=stop.is_set, progress=progress
    )
    if not scan.complete:
        return []
    if status is not None:
        status.cover(since, scan_start)
    return arrivals.capped(options.root, scan.folders)


def _catch_up(
    options: Options,
    status: Status,
    stop: threading.Event,
    clock: Callable[[], float],
    tickers: Sequence[Ticker],
) -> list[arrivals.Arrival]:
    """Scan for folders that changed while the watch was down, once the watch is up.

    Returns the folders to settle. Coverage moves, and the watcher counts as caught up, only when
    the scan walked the whole tree: a stop leaves both as they were, so nothing is lost.
    """
    if status.scan_from is None:
        return []
    since = status.scan_from - max(_SKEW_SECONDS, options.max_wait)
    scan_start = status.wall()

    def progress() -> None:
        for ticker in tickers:
            ticker.tick(clock())

    scan = arrivals.changed_dirs(
        options.root, since, options.excludes, stop=stop.is_set, progress=progress
    )
    if not scan.complete:
        return []
    status.cover(since, scan_start)
    status.scan_from = None
    status.caught_up = True
    return arrivals.capped(options.root, scan.folders)


@dataclass(frozen=True)
class _Queued:
    """What the watcher saw of a folder when it queued it, and when."""

    mtime: float
    listing: arrivals.Listing
    at: float


class _Poll:
    """The poll scan's memory: when it last ran and the folders the watcher queued.

    A scan's window overlaps the last one's, so a folder found twice must not be queued twice
    (RESEARCH Pitfall 3): a folder whose mtime is the one it was queued or fed to the settler
    with is skipped. A folder whose mtime moved only because plyrix's own drain wrote lyric files
    beside its audio is skipped too, as that drain would find nothing to do.
    """

    def __init__(self) -> None:
        # The loop-clock time of the last scan, and the wall-clock start of the last complete one.
        self.last_at: float | None = None
        self.last_start: float | None = None
        self.queued: dict[bytes, _Queued] = {}
        # Folders fed to the settler and not yet queued, with the mtime they were fed with.
        self.fed: dict[bytes, float] = {}

    def due(self, now: float, interval: float) -> bool:
        return self.last_at is None or now - self.last_at >= interval

    def settled(self, folder: bytes) -> None:
        self.fed.pop(folder, None)

    def remember(self, folder: bytes, wall: float) -> None:
        """Note the folder as queued now: stat it first and list it second, so a name added in
        between is in the listing. A folder that can't be stat-ed or listed is not remembered."""
        try:
            mtime = os.lstat(folder).st_mtime
        except OSError:
            return
        now = arrivals.listing(folder)
        if now is not None:
            self.queued[folder] = _Queued(mtime, now, wall)

    def forget(self, wall: float) -> None:
        """Drop the folders queued more than a day ago."""
        old = [f for f, known in self.queued.items() if wall - known.at > _QUEUED_MEMORY_SECONDS]
        for folder in old:
            del self.queued[folder]

    def fresh(self, scan: arrivals.Scan) -> list[bytes]:
        """Return the scan's folders that are not already queued or waiting with that mtime."""
        found: list[bytes] = []
        aligned = len(scan.mtimes) == len(scan.folders)
        for index, folder in enumerate(scan.folders):
            if aligned:
                mtime = scan.mtimes[index]
                known = self.queued.get(folder)
                if known is not None and self._unchanged(folder, known, mtime):
                    continue
                if self.fed.get(folder) == mtime:
                    continue
                self.fed[folder] = mtime
            found.append(folder)
        return found

    def _unchanged(self, folder: bytes, known: _Queued, mtime: float) -> bool:
        """Say whether a found folder is as queued, or changed only by plyrix's lyric files.

        In the second case the new mtime and names are remembered, with the queue time kept.
        """
        if known.mtime == mtime:
            return True
        now = arrivals.listing(folder)
        if now is None or not arrivals.only_sidecars_added(known.listing, now):
            return False
        self.queued[folder] = _Queued(mtime, now, known.at)
        return True


def _poll_scan(
    options: Options,
    status: Status,
    poll: _Poll,
    stop: threading.Event,
    clock: Callable[[], float],
    tickers: Sequence[Ticker],
    now: float,
) -> list[arrivals.Arrival]:
    """Scan folder times and return the folders to settle.

    The scan reaches back past the last complete scan's start by the larger of the margin and two
    intervals. Coverage moves, through Status.cover, only when the scan walked the whole tree.
    """
    poll.last_at = now
    start = status.wall()
    poll.forget(start)
    previous = status.started_at if poll.last_start is None else poll.last_start
    since = previous - max(_POLL_MARGIN_SECONDS, 2 * options.poll_interval)

    def progress() -> None:
        for ticker in tickers:
            ticker.tick(clock())

    scan = arrivals.changed_dirs(
        options.root, since, options.excludes, stop=stop.is_set, progress=progress
    )
    found = poll.fresh(scan)
    if scan.complete:
        poll.last_start = start
        status.cover(since, start)
    return arrivals.capped(options.root, found)


def _shut_down(tickers: Sequence[Ticker]) -> None:
    """Shut each ticker down in order, and the rest even when one raises."""
    if not tickers:
        return
    try:
        tickers[0].shutdown()
    finally:
        _shut_down(tickers[1:])


def _queue(options: Options, folder: bytes, say: Callable[[str], None]) -> bool:
    """Queue the folder and return True, unless it holds no audio any more."""
    if not arrivals.holds_audio(options.root, folder, options.excludes):
        return False
    _put(options, folder, say)
    return True


def _queue_tree(options: Options, folder: bytes, say: Callable[[str], None]) -> None:
    # A tree past the cap is the one folder queued without looking for audio first (CONTEXT
    # [Grouping]): a whole-folder run of one with no audio finds nothing and writes nothing.
    _put(options, folder, say)


def _put(options: Options, folder: bytes, say: Callable[[str], None]) -> None:
    """Queue the folder with no track list: the drain runs the folder whatever the list holds.

    A list would only repeat the folder, and one for thousands of tracks would pass the spool's
    size limit and be quarantined unread.
    """
    spool.put(options.spool_dir, lidarr.arrival_event(os.fsdecode(folder)))
    if options.verbose:
        say(f"queued {show(os.path.relpath(folder, options.root))}")


_DRAIN = "drain"
_RETRY = "retry"


class Child(Protocol):
    """What the supervisor needs of a drain child; subprocess.Popen[bytes] satisfies it."""

    def poll(self) -> int | None: ...

    def communicate(self, *, timeout: float | None = None) -> tuple[bytes, bytes]: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


class Supervisor:
    """Start one drain child at a time while the spool holds entries, and judge each by progress.

    It never touches a spool entry and never opens the state database. Progress is an entry that
    was queued at launch and is gone now, as the exit code can't say a drain was locked out.

    CONTEXT [Plex retry]: a drain that wrote lyric files and left albums out of Plex opens a window
    of retry_slots. Between drains, once a slot has passed, the supervisor starts the same drain
    with the refresh-only flag ("retry" below), then skips every slot already passed, so a long
    drain never causes a burst. A retry that exits 0 with every count at 0 closes the window; one
    that printed none (busy ledger) or exited non-zero (Plex down prints zeros too) leaves it open.
    """

    def __init__(
        self,
        launch: Callable[[str], Child],
        spool_dir: Path,
        settle: float,
        say: Callable[[str], None],
        warn: Callable[[str], None],
        *,
        status: Status | None = None,
        drain_timeout: float = 3600.0,
    ) -> None:
        self._launch = launch
        self._drain_timeout = drain_timeout
        self._started = 0.0
        self._spool_dir = spool_dir
        self._settle = settle
        self._say = say
        self._warn = warn
        self._status = status
        self._child: Child | None = None
        self._kind = _DRAIN
        # The retry window: its slots, and the index of the next one not yet used. None when closed.
        self._slots: tuple[float, ...] | None = None
        self._slot = 0
        # The failure lines a retry already forwarded in this window.
        self._retry_said: set[str] = set()
        self._launched: frozenset[str] = frozenset()
        self._known: frozenset[str] = frozenset()
        self._next_launch = 0.0
        # The wait to apply after the next stalled drain.
        self._wait = _FIRST_WAIT
        # Waiting-only drains since the last drain that removed an entry or the last new entry,
        # and the gap the next one steps up to.
        self._waiting_streak = 0
        self._waiting_step = _FIRST_WAIT

    def tick(self, now: float) -> None:
        if self._child is not None:
            self._collect(self._child, now)
        if self._child is not None and now - self._started >= self._drain_timeout:
            self._overran(now)
        if self._child is None:
            names = self._names()
            if names - self._known:
                self._arrival(now)
                self._known |= names
            if names and now >= self._next_launch:
                self._start(now, names)
            elif self._retry_due(now):
                self._start_retry(now)

    def shutdown(self) -> None:
        child, self._child = self._child, None
        if child is not None:
            _stop_child(child)

    def _overran(self, now: float) -> None:
        """Stop the child that ran past the ceiling, and back off as for a stalled drain.

        The watcher never touches a spool entry, so the child's albums stay queued, and a retry
        child stopped here leaves the retry window open.
        """
        child, self._child = self._child, None
        if child is None:
            return
        _stop_child(child)
        self._warn(_OVERRAN_LINE)
        self._next_launch = now + self._wait
        self._wait = min(self._wait * 2, _LONGEST_WAIT)

    def _arrival(self, now: float) -> None:
        """A new entry is drained within the first wait, whatever backoff was running."""
        self._next_launch = min(self._next_launch, now + _FIRST_WAIT)
        self._reset()

    def _reset(self) -> None:
        self._wait = _FIRST_WAIT
        self._waiting_streak = 0
        self._waiting_step = _FIRST_WAIT

    def _names(self) -> frozenset[str]:
        try:
            return frozenset(path.name for path in spool.entries(self._spool_dir))
        except OSError:
            return frozenset()

    def _start(self, now: float, names: frozenset[str]) -> None:
        try:
            self._child = self._launch(_DRAIN)
        except OSError:
            self._warn("plyrix: the drain could not be started; trying again in 30 seconds")
            self._next_launch = now + _FIRST_WAIT
            return
        self._kind = _DRAIN
        self._started = now
        self._launched = names

    def _retry_due(self, now: float) -> bool:
        return self._slots is not None and now >= self._slots[self._slot]

    def _start_retry(self, now: float) -> None:
        """Start one retry, and skip every slot that has passed: a missed slot runs once."""
        slots = self._slots or ()
        while self._slot < len(slots) and slots[self._slot] <= now:
            self._slot += 1
        if self._slot >= len(slots):
            self._slots = None
        try:
            self._child = self._launch(_RETRY)
        except OSError:
            self._say_once("plyrix: the Plex refresh retry could not be started")
            return
        self._kind = _RETRY
        self._started = now

    def _say_once(self, line: str) -> None:
        if line not in self._retry_said:
            self._retry_said.add(line)
            self._warn(line)

    def _open_window(self, now: float) -> None:
        self._slots = retry_slots(now)
        self._slot = 0
        self._retry_said = set()

    def _collect_retry(self, child: Child, out: bytes, err: bytes) -> None:
        exit_code = child.poll()
        code = -1 if exit_code is None else exit_code
        counts = _counts(out)
        if self._status is not None:
            self._status.retried(code, counts.get("not_in_plex", 0))
        if code not in (0, 75):
            for line in err.decode(errors="replace").splitlines():
                if line.strip():
                    self._say_once(line)
        # Plex down prints the same zero counts, then exits 1: only an exit 0 says Plex answered.
        if code == 0 and all(counts.get(name) == 0 for name in _PLEX_LEFT):
            self._slots = None

    def _collect(self, child: Child, now: float) -> None:
        try:
            out, err = child.communicate(timeout=_READ_SECONDS)
        except subprocess.TimeoutExpired:
            return
        self._child = None
        if self._kind == _RETRY:
            self._collect_retry(child, out, err)
            return
        for line in err.decode(errors="replace").splitlines():
            if line.strip():
                self._warn(line)
        counts = _counts(out)
        if self._status is not None:
            exit_code = child.poll()
            self._status.drained(-1 if exit_code is None else exit_code, counts)
        if counts.get("written", 0) >= 1 and any(counts.get(name, 0) >= 1 for name in _PLEX_LEFT):
            self._open_window(now)
        if counts.get("drained", 0) >= 1 or counts.get("written", 0) >= 1:
            self._say(
                f"plyrix: albums drained: {counts.get('drained', 0)}, "
                f"lyric files written: {counts.get('written', 0)}"
            )
        names = self._names()
        gone = self._launched - names
        arrived = names - self._launched
        self._known = names
        if gone:
            self._reset()
            self._next_launch = now
        elif counts.get("waiting", 0) >= 1:
            self._after_waiting(now, arrived)
        elif arrived:
            self._reset()
            self._next_launch = now + _FIRST_WAIT
        else:
            self._next_launch = now + self._wait
            self._wait = min(self._wait * 2, _LONGEST_WAIT)

    def _after_waiting(self, now: float, arrived: frozenset[str]) -> None:
        """Pace a drain that only left albums waiting for young files.

        It counts as progress for the stall wait. The entry stays queued, and the next launch
        comes once a young file has had time to age.
        """
        if arrived:
            self._reset()
            self._next_launch = now + min(self._settle, _FIRST_WAIT)
            return
        self._wait = _FIRST_WAIT
        self._waiting_streak += 1
        gap = self._settle
        if self._waiting_streak >= _WAITING_RUNS_BEFORE_STEP:
            gap = max(self._settle, self._waiting_step)
            self._waiting_step = min(self._waiting_step * 2, _LONGEST_WAIT)
        self._next_launch = now + gap


def _stop_child(child: Child) -> None:
    """Terminate the child, kill it if it outlasts the wait, and give up on it after a second wait.

    Neither wait is unbounded: a child that survives SIGKILL is left behind, and the caller drops
    the handle whatever happens here.
    """
    child.terminate()
    try:
        child.wait(timeout=_STOP_WAIT_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    child.kill()
    try:
        child.wait(timeout=_KILL_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        pass


_COUNT_NAMES = ("drained", "waiting", "written", *_PLEX_LEFT)


def _counts(stdout: bytes) -> dict[str, int]:
    """Return the name=value lines of the drain's stdout, and nothing else."""
    found: dict[str, int] = {}
    for line in stdout.decode(errors="replace").splitlines():
        name, separator, value = line.partition("=")
        if separator and name in _COUNT_NAMES and value.isdigit():
            found[name] = int(value)
    return found


def resume(options: Options, status: Status, say: Callable[[str], None]) -> None:
    """Read the last health file and set where the catch-up scan starts, or say it is a first start.

    A file with a covered_until gives the scan its start. A missing, unreadable or untrusted file,
    or one with no covered_until, is a first start: nothing older is scanned or queued, as that
    would be the whole library, and the line says what to run instead.
    """
    previous: health.Snapshot | None = None
    if options.health_path is not None:
        try:
            previous = health.parse(spool.read_capped(options.health_path, health.MAX_BYTES))
        except (OSError, spool.SpoolError):
            previous = None
    if previous is not None and previous.covered_until is not None:
        status.covered_until = previous.covered_until
        status.scan_from = previous.covered_until
        status.caught_up = False
        return
    say(_FIRST_START)
    status.covered_until = status.wall()


class Start(NamedTuple):
    """How the watcher starts: its mode, a line for stdout, and a problem for stderr."""

    mode: str
    line: str | None
    problem: str | None


def start_mode(
    options: Options,
    *,
    mountinfo: str,
    limit: int | None = None,
    count: Callable[[bytes], int] = mounts.count_folders,
) -> Start:
    """Return the mode to start in, and the lines that say why when it is not the one asked for.

    Only auto looks at the filesystem under music_root: a mode set by hand is never changed, so
    inotify never scans, except that every mode degrades to scan only when the folders pass nine
    tenths of the inotify limit. A filesystem that can't be identified stays inotify, and a limit
    that can't be read means no folders are counted.
    """
    found = mounts.mount_of(options.root, mountinfo)
    fstype = None if found is None else found[1]
    mode = mounts.resolve_mode(options.watch_mode, fstype)
    if limit is not None and mounts.must_degrade(count(options.root), limit):
        return Start("degraded", None, _LIMIT_LINE)
    if options.watch_mode == "auto" and mode == "poll":
        return Start(
            mode,
            f"plyrix: music_root (PLYRIX_MUSIC_ROOT) is on {fstype}, where file events may not "
            "arrive, so the watcher also scans its folders every watch_poll_interval "
            "(PLYRIX_WATCH_POLL_INTERVAL) seconds",
            None,
        )
    return Start(mode, None, None)


def serve(options: Options, say: Callable[[str], None], warn: Callable[[str], None]) -> None:
    """Watch until SIGTERM, SIGINT or SIGHUP, draining what arrives with one child at a time."""
    stop = threading.Event()

    def on_signal(signum: int, frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, on_signal)

    def launch(kind: str) -> Child:
        # A fixed argv with no shell and no user-controlled part but the --config path. A new
        # session keeps a terminal's Ctrl-C from reaching the child, so only the supervisor
        # stops it.
        with guard.spawning():
            return subprocess.Popen(  # noqa: S603
                drain_command(options, refresh_only=kind == _RETRY),
                env={**os.environ, "PLYRIX_VERBOSE": "0"},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )

    start = start_mode(options, mountinfo=mounts.read_mountinfo(), limit=mounts.inotify_limit())
    if start.line is not None:
        say(start.line)
    if start.problem is not None:
        warn(start.problem)
    status = Status(started_at=time.time(), mode=start.mode)
    resume(options, status, say)
    supervisor = Supervisor(
        launch,
        options.spool_dir,
        options.settle,
        say,
        warn,
        status=status,
        drain_timeout=options.drain_timeout,
    )
    # The supervisor goes first, so the child is stopped before the last health write.
    tickers: list[Ticker] = [supervisor]
    if options.health_path is not None:
        tickers.append(Heartbeat(options.health_path, options.spool_dir, status, warn))

    def degrade() -> None:
        status.mode = "degraded"
        warn(_LIMIT_LINE)

    # The idle batches follow the watch, so the loop keeps ticking, scanning, queuing and draining
    # after a watch that gave up. Degraded from the start, there is no watch at all.
    events: Iterable[list[Event]] = idle_batches(stop)
    if start.mode != "degraded":
        events = chain(
            inotify_batches(options.root, stop, warn, on_gap=status.gap, on_degraded=degrade),
            events,
        )
    run(
        options,
        events=events,
        clock=time.monotonic,
        stop=stop,
        say=say,
        warn=warn,
        tickers=tickers,
        status=status,
    )

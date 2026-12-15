"""Ledger-checked removal of sidecars plyrix wrote, and the read-only check of who owns a name.

Every unlink goes through `plyrix.sidecars`. The ownership check here only reads. `reject` is the
one place a user's word undoes a match: it records the id and removes what plyrix wrote from it.
"""

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NamedTuple

from plyrix import sidecars, walker
from plyrix.domain import AUDIO_SUFFIXES, REPLACEABLE_ORIGINS, Kind, SidecarState, Track
from plyrix.state import db


class SidecarView(NamedTuple):
    """Who a sidecar's name belongs to, and the origin of the ledger row that says so."""

    state: SidecarState
    origin: str | None


def sidecar_track(directory: bytes, name: bytes, kind: Kind) -> Track | None:
    """Return a track naming a ledger row's sidecar, or None when the name isn't of that kind."""
    stem = name.removesuffix(kind.value)
    return None if not stem or stem == name else Track(directory, name, stem)


def sidecar_state(conn: db.Connection, track: Track, kind: Kind) -> SidecarView:
    """Say who a sidecar's name belongs to, with no write to the file or the ledger.

    The file is always hashed, as the size-and-mtime shortcut a run takes would need a ledger write
    to keep. Raises OSError when a file there can't be read now.
    """
    owned = db.owned_row(conn, os.path.join(track.dir, track.stem + kind.value))
    digest = sidecars.read_sha256(track, kind)
    if digest is None:
        return SidecarView(SidecarState.ABSENT, None)
    if not digest:
        return SidecarView(SidecarState.NOT_A_FILE, None)
    if owned is None:
        return SidecarView(SidecarState.FOREIGN, None)
    if owned.sha256 != digest:
        return SidecarView(SidecarState.EDITED, owned.origin)
    return SidecarView(SidecarState.OWNED, owned.origin)


@dataclass
class Reaped:
    """The sidecars one folder's cleanup removed, left because they changed, or failed to remove."""

    removed: list[bytes] = field(default_factory=list)
    left_edited: list[bytes] = field(default_factory=list)
    failed: list[bytes] = field(default_factory=list)


@dataclass
class Rejected:
    """What rejecting one track did, or in a dry run would do."""

    ids: frozenset[int] = frozenset()
    removed: list[bytes] = field(default_factory=list)
    left_edited: list[bytes] = field(default_factory=list)
    left_not_written: list[bytes] = field(default_factory=list)
    failed: list[bytes] = field(default_factory=list)


@dataclass
class Removed:
    """What removing the sidecars under a path did, or in a dry run would do."""

    removed: list[bytes] = field(default_factory=list)
    left_edited: list[bytes] = field(default_factory=list)
    left_not_written: list[bytes] = field(default_factory=list)
    failed: list[bytes] = field(default_factory=list)


def reap_orphans(conn: db.Connection, root: bytes, directory: bytes, dry_run: bool) -> Reaped:
    """Remove the sidecars plyrix wrote directly in a folder under names no audio file has.

    Rows drive the work, so a file plyrix has no row for is never seen. Presence is judged from a
    raw listing of the folder, as an audio file the walk skips still has its sidecar.

    Nothing is read or removed unless music_root passes the check the drain uses, so a library
    unmounted before or during a run loses nothing. A folder that can't be listed or holds no audio
    is left alone, as an unmount or a half-finished move looks the same. In a dry run the files are
    only hashed, and no row changes.
    """
    reaped = Reaped()
    written = [
        found
        for found in db.owned_under(conn, directory, direct=True)
        if found[2].origin in REPLACEABLE_ORIGINS
    ]
    if not written:
        return reaped
    stems = _audio_stems(directory)
    orphans = []
    for path, kind, owned in written:
        track = sidecar_track(directory, os.path.basename(path), kind)
        if track is not None and track.stem not in stems:
            orphans.append((path, kind, owned, track))
    if not stems or not orphans or not walker.holds_anything(root):
        return reaped
    for path, kind, owned, track in orphans:
        if dry_run:
            _would_remove(reaped, path, track, kind, owned.sha256)
            continue
        match sidecars.remove_checked(track, kind, owned.sha256):
            case sidecars.Removal.REMOVED:
                reaped.removed.append(path)
                db.delete_row(conn, path)
            case sidecars.Removal.GONE:
                db.delete_row(conn, path)
            case sidecars.Removal.CHANGED:
                reaped.left_edited.append(path)
                db.delete_row(conn, path)
            case sidecars.Removal.FAILED:
                reaped.failed.append(path)
    return reaped


def _would_remove(
    reaped: Reaped | Rejected, path: bytes, track: Track, kind: Kind, expected: str
) -> None:
    """Say what a removal would do, hashing the file and changing nothing."""
    try:
        digest = sidecars.read_sha256(track, kind)
    except OSError:
        reaped.failed.append(path)
        return
    if digest == expected:
        reaped.removed.append(path)
    elif digest is not None:
        reaped.left_edited.append(path)


def _audio_stems(directory: bytes) -> set[bytes]:
    """Return the stem of every audio file in a folder, whatever it is, or none when unlistable."""
    try:
        with os.scandir(directory) as listing:
            return {
                stem
                for stem, suffix in (os.path.splitext(entry.name) for entry in listing)
                if suffix.lower() in AUDIO_SUFFIXES
            }
    except OSError:
        return set()


@dataclass
class Cleanup:
    """Upkeep for one walked folder: sweep old temps, then remove sidecars with no audio file."""

    conn: db.Connection
    root: bytes
    dry_run: bool
    tally: Callable[[str, bytes], None]

    def __call__(self, directory: bytes) -> None:
        if not self.dry_run:
            sidecars.sweep_temps(directory, time.time())
        reaped = reap_orphans(self.conn, self.root, directory, self.dry_run)
        for path in reaped.removed:
            self.tally("removed_orphan", path)
        for path in reaped.left_edited:
            self.tally("orphan_left_edited", path)
        for path in reaped.failed:
            self.tally("write_failed", path)


def reject(conn: db.Connection, audio: bytes, dry_run: bool) -> Rejected:
    """Record the LRCLIB ids a track's lyrics came from as rejected, and remove those lyric files.

    A track the ledger holds no id for is left alone and comes back with no ids. The rejection is
    recorded first, so a reject that stops partway is finished by running it again. Only a file
    plyrix wrote from a rejected id and that still has the hash plyrix gave it is removed, a file
    that changed or that plyrix only adopted is left and named, and the track's own row is
    forgotten, so the next run looks it up again, unless a removal failed.
    """
    ids = db.sidecar_ids(conn, audio)
    result = Rejected(ids)
    if not ids:
        return result
    if not dry_run:
        for rejected_id in sorted(ids):
            db.add_rejection(conn, audio, rejected_id)
    directory, name = os.path.split(audio)
    stem = os.path.splitext(name)[0]
    for kind in (Kind.LRC, Kind.TXT):
        path = os.path.join(directory, stem + kind.value)
        row = db.sidecar_row(conn, path)
        track = sidecar_track(directory, stem + kind.value, kind)
        if row is None or track is None:
            continue
        owned, lrclib_id = row
        if owned.origin not in REPLACEABLE_ORIGINS or lrclib_id not in ids:
            result.left_not_written.append(path)
        elif dry_run:
            _would_remove(result, path, track, kind, owned.sha256)
        else:
            _remove_rejected(conn, result, path, track, kind, owned.sha256)
    if not dry_run:
        db.queue_refresh(conn, result.removed)
        if not result.failed:
            db.delete_track(conn, audio)
    return result


def _remove_rejected(
    conn: db.Connection, result: Rejected, path: bytes, track: Track, kind: Kind, expected: str
) -> None:
    """Remove one rejected file if it still has the hash plyrix gave it, and forget its row."""
    match sidecars.remove_checked(track, kind, expected):
        case sidecars.Removal.REMOVED:
            result.removed.append(path)
            db.delete_row(conn, path)
        case sidecars.Removal.GONE:
            db.delete_row(conn, path)
        case sidecars.Removal.CHANGED:
            result.left_edited.append(path)
        case sidecars.Removal.FAILED:
            result.failed.append(path)


def remove_under(conn: db.Connection, path: bytes, dry_run: bool) -> Removed:
    """Remove the sidecars plyrix wrote at or under a path, and nothing else.

    The path is a folder (every row under it, at any depth), an audio file (its `.lrc` and `.txt`)
    or one lyric file. Rows drive the work, so a file plyrix has no row for is never seen. A file
    is removed only when its origin is `written` and its bytes still hash as plyrix recorded them
    just before the unlink; a changed one is left with its row, and a proved or timed one is left,
    named as not written by plyrix. The `tracks` rows are kept, so the next run writes the files
    again unless the folder is in excludes. Each removed path is queued for the next Plex refresh.
    """
    result = Removed()
    for found, kind, owned in _rows_for(conn, path):
        track = sidecar_track(os.path.dirname(found), os.path.basename(found), kind)
        if track is None:
            continue
        if owned.origin not in REPLACEABLE_ORIGINS:
            result.left_not_written.append(found)
        elif dry_run:
            _would_remove_owned(result, found, track, kind, owned.sha256)
        else:
            _remove_owned(conn, result, found, track, kind, owned.sha256)
    return result


def _rows_for(conn: db.Connection, path: bytes) -> list[tuple[bytes, Kind, db.OwnedRow]]:
    """Return the published sidecar rows a path stands for, in path order."""
    stem, suffix = os.path.splitext(path)
    if suffix.lower() not in AUDIO_SUFFIXES or os.path.isdir(path):
        return db.owned_under(conn, path)
    rows = []
    for kind in (Kind.LRC, Kind.TXT):
        named = stem + kind.value
        owned = db.owned_row(conn, named)
        if owned is not None:
            rows.append((named, kind, owned))
    return rows


def _would_remove_owned(
    result: Removed, path: bytes, track: Track, kind: Kind, expected: str
) -> None:
    """Say what removing one file would do, hashing it and changing nothing."""
    try:
        digest = sidecars.read_sha256(track, kind)
    except OSError:
        result.failed.append(path)
        return
    if digest is None or digest == expected:
        result.removed.append(path)
    else:
        result.left_edited.append(path)


def _remove_owned(
    conn: db.Connection, result: Removed, path: bytes, track: Track, kind: Kind, expected: str
) -> None:
    """Remove one file if it still has the hash plyrix gave it, forget its row and queue Plex."""
    match sidecars.remove_checked(track, kind, expected):
        case sidecars.Removal.REMOVED | sidecars.Removal.GONE:
            result.removed.append(path)
            db.delete_row(conn, path)
            db.queue_refresh(conn, [path])
        case sidecars.Removal.CHANGED:
            result.left_edited.append(path)
        case sidecars.Removal.FAILED:
            result.failed.append(path)

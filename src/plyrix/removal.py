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


class NotReady(Exception):
    """music_root is missing or empty, as an unmounted library looks, so nothing may be removed."""


def check_ready(root: bytes) -> None:
    """Raise NotReady unless music_root passes the check the drain and rename cleanup use."""
    if not walker.holds_anything(root):
        raise NotReady


@dataclass
class Removals:
    """What a removal did, or in a dry run would do, file by file.

    `missing` is a file whose row stays because its folder can't be shown to be there with audio in
    it, as an unmount looks the same as a removal.
    """

    removed: list[bytes] = field(default_factory=list)
    left_edited: list[bytes] = field(default_factory=list)
    left_not_written: list[bytes] = field(default_factory=list)
    missing: list[bytes] = field(default_factory=list)
    failed: list[bytes] = field(default_factory=list)


@dataclass
class Rejected(Removals):
    """What rejecting one track did, or in a dry run would do."""

    ids: frozenset[int] = frozenset()


@dataclass
class _Remover:
    """The one rule every removal follows, whether rename cleanup, reject or remove asked for it.

    - A row whose origin is not `written` is left, named as not written by plyrix.
    - A file that still hashes as plyrix wrote it is removed and its row deleted.
    - A file that changed is left, and its row deleted: it is no longer plyrix's.
    - A file that is gone has its row deleted only when its folder still lists an audio file;
      otherwise the row stays and the file is named as missing.
    - A file that can't be read or unlinked, or still held plyrix's bytes but moved while it was
      checked (a chmod, say), is left with its row, for the next attempt.

    In a dry run the file is only hashed and no row changes. tell_plex queues each removed file's
    album for the next Plex refresh, before its row goes, so a kill between the two loses nothing.
    """

    conn: db.Connection
    dry_run: bool
    tell_plex: bool

    def take(self, result: Removals, path: bytes, kind: Kind, owned: db.OwnedRow) -> None:
        track = sidecar_track(os.path.dirname(path), os.path.basename(path), kind)
        if track is None:
            return
        if owned.origin not in REPLACEABLE_ORIGINS:
            result.left_not_written.append(path)
            return
        if self.dry_run:
            removal = _would_remove(track, kind, owned.sha256)
        else:
            removal = sidecars.remove_checked(track, kind, owned.sha256)
        forget = True
        match removal:
            case sidecars.Removal.REMOVED:
                result.removed.append(path)
                if self.tell_plex and not self.dry_run:
                    db.queue_refresh(self.conn, [path])
            case sidecars.Removal.CHANGED:
                result.left_edited.append(path)
            case sidecars.Removal.GONE:
                if not _audio_stems(track.dir):
                    result.missing.append(path)
                    forget = False
            case sidecars.Removal.FAILED:
                result.failed.append(path)
                forget = False
        if forget and not self.dry_run:
            db.delete_row(self.conn, path)


def reap_orphans(conn: db.Connection, root: bytes, directory: bytes, dry_run: bool) -> Removals:
    """Remove the sidecars plyrix wrote directly in a folder under names no audio file has.

    Rows drive the work, so a file plyrix has no row for is never seen. Presence is judged from a
    raw listing of the folder, as an audio file the walk skips still has its sidecar.

    Nothing is read or removed unless music_root passes the check the drain uses, so a library
    unmounted before or during a run loses nothing. A folder that can't be listed or holds no audio
    is left alone, as an unmount or a half-finished move looks the same. Each file then follows the
    rule every removal does (_Remover).
    """
    reaped = Removals()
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
            orphans.append((path, kind, owned))
    if not stems or not orphans:
        return reaped
    try:
        check_ready(root)
    except NotReady:
        return reaped
    remover = _Remover(conn, dry_run, tell_plex=False)
    for path, kind, owned in orphans:
        remover.take(reaped, path, kind, owned)
    return reaped


def _would_remove(track: Track, kind: Kind, expected: str) -> sidecars.Removal:
    """Say what a removal would find, hashing the file and changing nothing."""
    try:
        digest = sidecars.read_sha256(track, kind)
    except OSError:
        return sidecars.Removal.FAILED
    if digest is None:
        return sidecars.Removal.GONE
    return sidecars.Removal.REMOVED if digest == expected else sidecars.Removal.CHANGED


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


def reject(conn: db.Connection, root: bytes, audio: bytes, dry_run: bool) -> Rejected:
    """Record the LRCLIB ids a track's lyrics came from as rejected, and remove those lyric files.

    A track the ledger holds no id for is left alone and comes back with no ids. The rejection is
    recorded first, so a reject that stops partway is finished by running it again. Each lyric file
    plyrix wrote from a rejected id follows the rule every removal does (_Remover), a file from
    another id or that plyrix only adopted is left and named, and the track's own row is
    forgotten, so the next run looks it up again, unless a removal failed. Raises NotReady, having
    changed nothing, when music_root is not ready.
    """
    check_ready(root)
    ids = db.sidecar_ids(conn, audio)
    result = Rejected(ids=ids)
    if not ids:
        return result
    if not dry_run:
        for rejected_id in sorted(ids):
            db.add_rejection(conn, audio, rejected_id)
    remover = _Remover(conn, dry_run, tell_plex=True)
    stem = os.path.splitext(audio)[0]
    for kind in (Kind.LRC, Kind.TXT):
        path = stem + kind.value
        row = db.sidecar_row(conn, path)
        if row is None:
            continue
        owned, lrclib_id = row
        if lrclib_id not in ids:
            result.left_not_written.append(path)
        else:
            remover.take(result, path, kind, owned)
    if not dry_run and not result.failed:
        db.delete_track(conn, audio)
    return result


def remove_under(conn: db.Connection, root: bytes, path: bytes, dry_run: bool) -> Removals:
    """Remove the sidecars plyrix wrote at or under a path, and nothing else.

    The path is a folder (every row under it, at any depth), an audio file (its `.lrc` and `.txt`)
    or one lyric file. Rows drive the work, so a file plyrix has no row for is never seen. Each
    file follows the rule every removal does (_Remover). The `tracks` rows are kept, so the next
    run writes the files again unless the folder is in excludes. Each removed path is queued for
    the next Plex refresh. Raises NotReady, having changed nothing, when music_root is not ready.
    """
    check_ready(root)
    result = Removals()
    remover = _Remover(conn, dry_run, tell_plex=True)
    for found, kind, owned in _rows_for(conn, path):
        remover.take(result, found, kind, owned)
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

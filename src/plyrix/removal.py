"""Ledger-checked removal of sidecars plyrix wrote, and the read-only check of who owns a name.

Every unlink goes through `plyrix.sidecars`. The ownership check here only reads.
"""

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NamedTuple

from plyrix import sidecars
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


def reap_orphans(conn: db.Connection, root: bytes, directory: bytes, dry_run: bool) -> Reaped:
    """Remove the sidecars plyrix wrote directly in a folder under names no audio file has.

    Rows drive the work, so a file plyrix has no row for is never seen. Presence is judged from a
    raw listing of the folder, as an audio file the walk skips still has its sidecar.
    """
    reaped = Reaped()
    if dry_run:
        return reaped
    written = [
        found
        for found in db.owned_under(conn, directory, direct=True)
        if found[2].origin in REPLACEABLE_ORIGINS
    ]
    if not written:
        return reaped
    stems = _audio_stems(directory)
    for path, kind, owned in written:
        track = sidecar_track(directory, os.path.basename(path), kind)
        if track is None or track.stem in stems:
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

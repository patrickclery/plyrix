"""Ledger-checked removal of sidecars plyrix wrote, and the read-only check of who owns a name.

Every unlink goes through `plyrix.sidecars`. The ownership check here only reads.
"""

import os
from typing import NamedTuple

from plyrix import sidecars
from plyrix.domain import Kind, SidecarState, Track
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

"""The mount table: which filesystem a folder is on, and whether file events arrive there.

It only reads, and never writes anything. Mount points and filesystem types come from the
kernel's mount table as text, so the functions here take that text and a test can invent a mount.
"""

import os
import re
from fractions import Fraction
from pathlib import Path

MOUNTINFO = "/proc/self/mountinfo"
_WATCH_LIMIT = "/proc/sys/fs/inotify/max_user_watches"
# CONTEXT [Mounts], amended 2026-12-12: the limit is per user and shared with every other program
# that watches files, so the watcher leaves room and degrades to scanning once the library's
# folders pass nine tenths of it, and doctor warns from half. Fractions keep the boundary exact:
# no float rounding moves a count across it. The watcher and doctor read the same two constants,
# so they can never disagree.
DEGRADE_ABOVE = Fraction(9, 10)
WARN_FROM = Fraction(1, 2)
_OCTAL = re.compile(rb"\\([0-7]{3})")
# Filesystems where a change made by another machine, or by the layer under a union mount, may
# raise no inotify event on this one (RESEARCH Pattern 2). fuseblk is a local block device behind
# FUSE, such as NTFS, so it is not here; any other fuse type is, by the prefix test.
_NO_EVENTS = frozenset(
    {
        "nfs",
        "nfs4",
        "cifs",
        "smb3",
        "smbfs",
        "9p",
        "virtiofs",
        "ceph",
        "glusterfs",
        "afs",
        "lustre",
        "fuse",
    }
)


def read_mountinfo(path: str | os.PathLike[str] = MOUNTINFO) -> str:
    """Return the mount table's text, or nothing if it can't be read. Bytes survive as escapes."""
    try:
        return Path(path).read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return ""


def mount_of(path: bytes, mountinfo: str) -> tuple[bytes, str] | None:
    """Return the mount point a path is on and its filesystem type, or None if none matches.

    The path is resolved at its nearest existing ancestor, so a state database that doesn't exist
    yet is found where it will be. Device numbers aren't compared, as btrfs subvolumes report
    anonymous ones. A line this can't read is skipped.
    """
    real = _resolved(path)
    best: tuple[bytes, str] | None = None
    for line in mountinfo.splitlines():
        left, separator, right = line.partition(" - ")
        fields, types = left.split(), right.split()
        if not separator or len(fields) < 5 or not types:
            continue
        point = _OCTAL.sub(lambda m: bytes([int(m.group(1), 8)]), os.fsencode(fields[4]))
        # Mountinfo lists mounts in mount order, so of two stacked at one point the visible one is
        # the last (RESEARCH A4): a tie goes to the later line.
        if _inside(real, point) and (best is None or len(point) >= len(best[0])):
            best = (point, types[0])
    return best


def events_arrive(fstype: str) -> bool:
    """Say whether file events can be trusted to arrive on this filesystem type."""
    return fstype not in _NO_EVENTS and not fstype.startswith("fuse.")


def resolve_mode(setting: str, fstype: str | None) -> str:
    """Return the watch mode for a watch_mode setting on a filesystem of this type.

    Only auto looks at the type. A type that couldn't be identified stays inotify: the hourly audit
    catches what events miss.
    """
    if setting != "auto":
        return setting
    if fstype is None or events_arrive(fstype):
        return "inotify"
    return "poll"


def inotify_limit(path: str | os.PathLike[str] = _WATCH_LIMIT) -> int | None:
    """Return the most inotify watches this user may hold, or None if it can't be read."""
    try:
        return int(Path(path).read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None


def count_folders(root: bytes) -> int:
    """Return how many folders are under root, root included, following no symlink.

    Excludes do not apply: the watch covers the whole tree, so every folder takes a watch. A
    folder that can't be read counts itself but not what is inside it.
    """
    if not os.path.isdir(root):
        return 0
    count = 0
    pending = [root]
    while pending:
        folder = pending.pop()
        count += 1
        try:
            with os.scandir(folder) as entries:
                pending.extend(
                    entry.path for entry in entries if entry.is_dir(follow_symlinks=False)
                )
        except OSError:
            continue
    return count


def must_degrade(folders: int, limit: int) -> bool:
    """Say whether the watcher must scan, not watch: the folders pass DEGRADE_ABOVE of the limit."""
    return folders > limit * DEGRADE_ABOVE


def near_limit(folders: int, limit: int) -> bool:
    """Say whether doctor should warn: folders reach WARN_FROM of the limit."""
    return folders >= limit * WARN_FROM


def _resolved(path: bytes) -> bytes:
    """Return a path's real form, resolved at its nearest existing ancestor."""
    absolute = os.path.abspath(path)
    head, tail = absolute, b""
    while not os.path.exists(head):
        parent, name = os.path.split(head)
        if parent == head:
            break
        head, tail = parent, os.path.join(name, tail) if tail else name
    real = os.path.realpath(head)
    return os.path.join(real, tail) if tail else real


def _inside(path: bytes, root: bytes) -> bool:
    return root == b"/" or path == root or path.startswith(root.rstrip(b"/") + b"/")

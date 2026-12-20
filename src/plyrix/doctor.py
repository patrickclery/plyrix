"""Checks before a run: the library, the state database's disk, LRCLIB, Plex and LRCLIB's data.

Nothing here writes or starts a process. Writability is os.access, the disk comes from the
kernel's mount table, read as text, and free space from os.statvfs. Messages name settings and
never their values, so a line can be pasted into an issue.
"""

import enum
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from plyrix import config, health, lrclib, mounts, plex, spool

# The mount table code lives in mounts, so the watcher can read it without importing doctor;
# these names stay here for callers that already use them.
from plyrix.mounts import MOUNTINFO as MOUNTINFO
from plyrix.mounts import mount_of as mount_of
from plyrix.mounts import read_mountinfo as read_mountinfo

# Measured on one install on 2026-12-15, with the dump of 2026-12-12 (04-DISK-MEASURE.md): a first
# load peaked at 489.6 GB apparent, with the 78.8 GB download kept until LRCLIB was ready and its
# search index built, rounded up to the next 10 GB here. On ZFS with lz4 the same peak took
# 210.5 GB on disk. FULL_DOWNLOAD_BYTES is that download rounded down to a whole GB, and caps what
# a download already in dl counts for. These are the full dump's figures.
FULL_DOWNLOAD_BYTES = 78 * 10**9
FULL_FIRST_LOAD_BYTES = 490 * 10**9
FULL_FIRST_LOAD = (
    "about 490 GB for the full dump (the peak measured on one install on 2026-12-15, with the "
    "download kept until LRCLIB is ready; a compressing filesystem such as ZFS with lz4 used "
    "210.5 GB)"
)
# Room for the search index LRCLIB builds after an update. That load peaked 438,007,653 bytes
# above the exact need with a 2 GB allowance (the download, the decompressed database and 2 GB):
# the index took 2.4 GB while it was built, against 1.5 GB once finished. The gap rounded up to a
# whole GB raises the allowance to 3 GB, which covers that peak.
INDEX_ALLOWANCE_BYTES = 3 * 10**9
UPDATE_NEED = (
    "the download left, plus the decompressed database from its header, plus 3 GB for the "
    "search index (2.4 GB while it was built on one install, measured 2026-12-15)"
)
# Measured on one install on 2026-12-20, with the Classic dump of 2026-12-12
# (999.1-CLASSIC-MEASURE.md, 999.1-CONTEXT.md D-08): a first load peaked at 183,351,653,267 bytes
# apparent, 183.4 GB, with the 33,869,399,380-byte download kept until LRCLIB was ready, the
# 147,141,771,264-byte unpacked database and a search index that added 2,340,482,623 bytes. The
# sampler ran every 30 seconds, so the peak is the larger of its last sample and the reading taken
# when the search answered. It is rounded up to the next 10 GB here. On ZFS with lz4 and
# recordsize=16K the same peak took 111,939,030,528 bytes on disk. CLASSIC_DOWNLOAD_BYTES is the
# download rounded down to a whole GB. The index took less than the 3 GB allowance, so the allowance
# is Full's.
CLASSIC_DOWNLOAD_BYTES = 33 * 10**9
CLASSIC_FIRST_LOAD_BYTES = 190 * 10**9
CLASSIC_FIRST_LOAD = (
    "about 190 GB for the classic dump (the peak measured on one install on 2026-12-20, with the "
    "download kept until LRCLIB is ready; ZFS with lz4 and recordsize=16K used 111.9 GB)"
)
CLASSIC_INDEX_ALLOWANCE_BYTES = INDEX_ALLOWANCE_BYTES
CLASSIC_UPDATE_NEED = UPDATE_NEED
# LRCLIB has published two editions of each dump since 2026-12-12 (https://lrclib.net/db-dumps):
# Full, named lrclib-db-dump-STAMP.sqlite3.gz, and Classic, with `classic-` before the stamp. A
# Classic and a Full dump of one timestamp are two different dumps. The shell scripts' dump_name_re
# matches the same names, so a name can't reach outside dl.
DUMP_NAME = re.compile(
    r"lrclib-db-dump-(?P<variant>classic-)?(?P<stamp>[0-9]{8}T[0-9]{6}Z)\.sqlite3\.gz"
)
CLASSIC = "classic"
FULL = "full"
VARIANTS = (CLASSIC, FULL)


def variant_of(name: str) -> str:
    """Return the edition a dump's name is of, CLASSIC or FULL, or raise ValueError."""
    found = DUMP_NAME.fullmatch(name)
    if found is None:
        raise ValueError("not a dump's name")
    return CLASSIC if found["variant"] else FULL


@dataclass(frozen=True)
class Room:
    """What an edition's dump needs: its download cap, first-load room and update allowance."""

    download_bytes: int
    first_load_bytes: int
    first_load: str
    index_allowance_bytes: int
    update_need: str


ROOMS = {
    CLASSIC: Room(
        CLASSIC_DOWNLOAD_BYTES,
        CLASSIC_FIRST_LOAD_BYTES,
        CLASSIC_FIRST_LOAD,
        CLASSIC_INDEX_ALLOWANCE_BYTES,
        CLASSIC_UPDATE_NEED,
    ),
    FULL: Room(
        FULL_DOWNLOAD_BYTES,
        FULL_FIRST_LOAD_BYTES,
        FULL_FIRST_LOAD,
        INDEX_ALLOWANCE_BYTES,
        UPDATE_NEED,
    ),
}


_LOCAL = frozenset({"btrfs", "ext2", "ext3", "ext4", "xfs", "zfs", "f2fs", "bcachefs", "jfs"})
_SHARED = frozenset(
    {"nfs", "nfs4", "cifs", "smb3", "smbfs", "ceph", "glusterfs", "9p", "afs", "lustre"}
)
_SECTION = "plex_section (PLYRIX_PLEX_SECTION)"


class Level(enum.Enum):
    """How a check came out. Only FAIL changes the exit code."""

    OK = "ok"
    WARN = "warning"
    FAIL = "problem"


@dataclass(frozen=True)
class Check:
    """One line of doctor's output, and the exit code it asks for: 0 unless it failed."""

    name: str
    level: Level
    message: str
    exit_code: int = 0


def worst(checks: list[Check]) -> int:
    """Return the exit code the checks add up to, where 2 beats 1 and 1 beats 0."""
    return max((check.exit_code for check in checks), default=0)


def filesystem_check(name: str, path: bytes, mountinfo: str, what: str | None = None) -> Check:
    """Say whether a path is on a local disk, where SQLite's locking can be trusted.

    what names the path in the message, and is the setting called name by default.
    """
    setting = what or _setting(name)
    found = mount_of(path, mountinfo)
    if found is None:
        return Check(name, Level.WARN, f"the filesystem under {setting} couldn't be identified")
    fstype = found[1]
    if fstype == "tmpfs":
        return Check(name, Level.WARN, f"{setting} is on tmpfs, so it won't survive a reboot")
    if fstype == "overlay":
        return Check(
            name,
            Level.WARN,
            f"{setting} is on overlay, a container layer that is lost when the container is "
            "removed; mount a volume",
        )
    if fstype in _SHARED:
        return Check(
            name,
            Level.WARN,
            f"{setting} is on {fstype}, a network filesystem, where SQLite's locking can fail",
        )
    if fstype.startswith("fuse"):
        return Check(
            name,
            Level.WARN,
            f"{setting} is on {fstype}, a FUSE filesystem, so its locking can't be confirmed",
        )
    if fstype in _LOCAL:
        return Check(name, Level.OK, f"{setting} is on a local {fstype} filesystem")
    return Check(
        name, Level.WARN, f"{setting} is on {fstype}, which plyrix doesn't know to be local"
    )


def space_check(
    directory: Path,
    dump: str | None = None,
    size: int | None = None,
    unpacked: int | None = None,
    variant: str = CLASSIC,
) -> Check:
    """Say whether a dump load fits, less what of the dump named dump is already in dl.

    The edition decides the room: the dump's own, by its name, else variant, Classic by default
    (D-02, D-07). Only that dump counts, whole or partial, as an older one kept in dl doesn't make
    room for it. With no name, nothing counts. With size and unpacked, from the listing and the
    dump's header, the need is exact (D-05): what is left of the download, plus the decompressed
    database, plus the edition's index allowance. The old database stays where it is through a
    swap and its index is renamed, not copied, so neither needs new room. Without them, it is the
    first load's arithmetic.
    """
    room = ROOMS[variant_of(dump) if dump is not None else variant]
    stats = os.statvfs(directory)
    free = stats.f_bavail * stats.f_frsize
    if size is not None and unpacked is not None:
        downloaded = (
            min(_downloaded(directory / "dl", dump, room.download_bytes), size)
            if dump is not None
            else 0
        )
        need = max(size - downloaded, 0) + unpacked + room.index_allowance_bytes
        message = f"{_gb(free)} free; this update needs {_gb(need)}: {room.update_need}"
        if free < need:
            return Check("lrclib_data", Level.FAIL, f"not enough space: {message}", 1)
        return Check("lrclib_data", Level.OK, message)
    downloaded = _downloaded(directory / "dl", dump, room.download_bytes) if dump is not None else 0
    need = max(room.first_load_bytes - downloaded, 0)
    already = f", less {_gb(downloaded)} already downloaded" if downloaded else ""
    message = f"{_gb(free)} free; a first dump load needs {room.first_load}{already}"
    if free < need:
        return Check("lrclib_data", Level.FAIL, f"not enough space: {message}", 1)
    return Check("lrclib_data", Level.OK, message)


def lrclib_data_checks(
    directory: Path,
    mountinfo: str,
    dump: str | None = None,
    size: int | None = None,
    unpacked: int | None = None,
    variant: str = CLASSIC,
) -> list[Check]:
    """Check LRCLIB's data folder before a dump is downloaded into it, changing nothing.

    The edition decides the room asked for: the named dump's, else variant.

    Writability only warns, as a read-only view of the folder, such as a container's, can't speak
    for the user the setup script runs as, which checks it for itself.
    """
    if not os.path.isdir(directory):
        return [Check("lrclib_data", Level.FAIL, "the folder given to --lrclib-data is missing", 2)]
    if os.access(directory, os.W_OK):
        writable = Check(
            "lrclib_data", Level.OK, "the folder given to --lrclib-data exists and can be written"
        )
    else:
        writable = Check(
            "lrclib_data",
            Level.WARN,
            "the folder can't be written from here; the setup script checks it as its own user",
        )
    filesystem = filesystem_check("lrclib_data", os.fsencode(directory), mountinfo, "the folder")
    return [writable, filesystem, space_check(directory, dump, size, unpacked, variant)]


def music_root_check(root: Path) -> Check:
    """Say whether the music root is a folder this user can create sidecars in."""
    setting = _setting("music_root")
    if not os.path.isdir(root):
        return Check("music_root", Level.FAIL, f"{setting} is not a folder", 2)
    if not os.access(root, os.W_OK):
        return Check("music_root", Level.FAIL, f"{setting} can't be written by this user", 2)
    return Check("music_root", Level.OK, f"{setting} is a folder this user can write in")


def music_root_mount_check(root: bytes, mountinfo: str, watch_mode: str) -> Check:
    """Say whether file events arrive on music_root's filesystem, or plyrix watch must scan too."""
    setting = _setting("music_root")
    found = mounts.mount_of(root, mountinfo)
    if found is None:
        return Check(
            "music_root_mount",
            Level.WARN,
            f"the filesystem under {setting} couldn't be identified",
        )
    fstype = found[1]
    if mounts.events_arrive(fstype):
        return Check(
            "music_root_mount",
            Level.OK,
            f"{setting} is on {fstype}, where file events arrive",
        )
    start = f"{setting} is on {fstype}, where file events may not arrive"
    if watch_mode == "inotify":
        tail = (
            f"and {_setting('watch_mode')} is inotify, so changes made from another machine "
            "wait for the watcher's audit"
        )
    else:
        tail = (
            f"so plyrix watch also scans its folders every {_setting('watch_poll_interval')} "
            "seconds"
        )
    return Check("music_root_mount", Level.WARN, f"{start}, {tail}")


def inotify_limit_check(
    root: bytes,
    limit: int | None,
    count: Callable[[bytes], int] = mounts.count_folders,
) -> Check:
    """Say whether music_root's folders fit in the inotify watches this user may hold.

    It warns from half the limit, as the limit is shared with the user's other programs, and says
    the watcher only scans where the watcher itself degrades. Both points come from plyrix.mounts.
    """
    if limit is None:
        return Check(
            "inotify_limit",
            Level.WARN,
            "max_user_watches couldn't be read, so the folder count can't be checked against it",
        )
    setting = _setting("music_root")
    folders = count(root)
    if mounts.must_degrade(folders, limit):
        return Check(
            "inotify_limit",
            Level.WARN,
            f"{folders} folders under {setting} pass nine tenths of max_user_watches {limit}, "
            "so plyrix watch will only scan; raise fs.inotify.max_user_watches",
        )
    if mounts.near_limit(folders, limit):
        return Check(
            "inotify_limit",
            Level.WARN,
            f"{folders} folders under {setting} reach half of max_user_watches {limit}, which "
            "other programs of this user share; raise fs.inotify.max_user_watches",
        )
    return Check(
        "inotify_limit",
        Level.OK,
        f"{folders} folders under {setting} against max_user_watches {limit}",
    )


def spool_check(folder: Path) -> Check:
    """Say whether the queue folder can be written, or made. It creates nothing."""
    setting = _setting("lidarr_spool")
    if spool.can_create(folder):
        return Check("spool", Level.OK, f"{setting} can be written")
    return Check(
        "spool",
        Level.WARN,
        f"{setting} can't be written, so neither plyrix watch nor the Lidarr hook can queue "
        "an album",
    )


def heartbeat_check(path: Path, now: float) -> Check:
    """Say how old the watcher's heartbeat is, when a watcher has run. Never more than a warning."""
    state = _setting("state_db")
    try:
        data = spool.read_capped(path, health.MAX_BYTES)
    except FileNotFoundError:
        return Check("watch_heartbeat", Level.OK, f"no plyrix watch has run with this {state}")
    except (OSError, spool.SpoolError):
        return _unreadable_heartbeat(state)
    snapshot = health.parse(data)
    if snapshot is None:
        return _unreadable_heartbeat(state)
    if snapshot.stopped:
        return Check("watch_heartbeat", Level.OK, "plyrix watch stopped cleanly")
    age = max(0.0, now - snapshot.heartbeat)
    if age >= health.STALE_SECONDS:
        return Check(
            "watch_heartbeat",
            Level.WARN,
            f"plyrix watch's heartbeat is {int(age)} seconds old, so it is not running or is stuck",
        )
    return Check("watch_heartbeat", Level.OK, f"plyrix watch's heartbeat is {int(age)} seconds old")


def _unreadable_heartbeat(state: str) -> Check:
    return Check(
        "watch_heartbeat",
        Level.WARN,
        f"plyrix watch's health file beside {state} can't be read",
    )


def lrclib_check(result: lrclib.Preflight) -> Check:
    """Map LRCLIB's preflight to a line. Anything but READY would stop a run with exit 1."""
    setting = _setting("lrclib_url")
    if result is lrclib.Preflight.READY:
        return Check("lrclib", Level.OK, f"LRCLIB at {setting} is ready and holds tracks")
    why = {
        lrclib.Preflight.INDEX_NOT_READY: "is still building its search index",
        lrclib.Preflight.NO_TRACKS: "answers, but has an empty database",
        lrclib.Preflight.UNAVAILABLE: "is down or not reachable",
    }[result]
    return Check("lrclib", Level.FAIL, f"LRCLIB at {setting} {why}", 1)


def plex_checks(
    reply: plex.Reply | None, info: plex.SectionInfo | None, plex_music_root: Path
) -> list[Check]:
    """Map what Plex said about the section to lines. reply is None when Plex isn't configured.

    A server that answers a GET may still refuse the token on a refresh, so the token is never
    called good here. Plex is optional for a run, so a server that doesn't answer only warns.
    """
    if reply is None:
        return [Check("plex", Level.OK, f"Plex isn't configured ({_setting('plex_url')} unset)")]
    if reply is plex.Reply.REFUSED:
        return [
            Check("plex", Level.WARN, f"Plex refused the request; check {_setting('plex_token')}")
        ]
    if reply is plex.Reply.UNAVAILABLE:
        return [Check("plex", Level.WARN, f"Plex didn't answer at {_setting('plex_url')}")]
    if reply is plex.Reply.MISSING or info is None:
        return [Check("plex", Level.FAIL, f"{_SECTION} isn't a section on this Plex server", 2)]
    if info.type != "artist":
        return [Check("plex", Level.FAIL, f"{_SECTION} isn't a music library", 2)]
    answered = Check(
        "plex", Level.OK, f"server answered; token not checked; {_SECTION} is a music library"
    )
    root = os.path.normpath(os.fsencode(plex_music_root))
    setting = _setting("plex_music_root")
    for location in info.locations:
        folder = os.path.normpath(location)
        if _inside(root, folder) or _inside(folder, root):
            return [answered, Check("plex_music_root", Level.OK, f"{setting} matches a folder")]
    return [
        answered,
        Check(
            "plex_music_root",
            Level.WARN,
            f"{setting} matches none of the section's folders, so every folder would count "
            "not_in_plex",
        ),
    ]


def checks_for(settings: config.Settings) -> list[Check]:
    """Run every check after the config's, in order.

    The order is library, its mount, inotify limit, state database, queue folder, watcher heartbeat,
    LRCLIB, then Plex.
    """
    mountinfo = read_mountinfo()
    real_root = os.path.realpath(os.fsencode(settings.music_root))
    checks = [
        music_root_check(settings.music_root),
        music_root_mount_check(real_root, mountinfo, settings.watch_mode),
        inotify_limit_check(real_root, mounts.inotify_limit()),
        filesystem_check("state_db", os.fsencode(settings.state_db), mountinfo),
        spool_check(config.spool_folder(settings)),
        heartbeat_check(config.watch_health_file(settings), time.time()),
        lrclib_check(lrclib.preflight(lrclib.new_session(), str(settings.lrclib_url))),
    ]
    if settings.plex_url is None:
        return checks + plex_checks(None, None, settings.music_root)
    if settings.plex_section is None:
        return [*checks, Check("plex", Level.FAIL, f"missing required settings: {_SECTION}", 2)]
    token = settings.plex_token.get_secret_value() if settings.plex_token else None
    reply, info = plex.section(
        plex.new_session(token), str(settings.plex_url), settings.plex_section
    )
    root = settings.plex_music_root or settings.music_root
    return checks + plex_checks(reply, info, root)


def _inside(path: bytes, root: bytes) -> bool:
    return root == b"/" or path == root or path.startswith(root.rstrip(b"/") + b"/")


def _downloaded(folder: Path, dump: str, cap: int) -> int:
    """Return how much of a dump is in folder, whole or partial, up to the edition's cap."""
    sizes = [
        found.stat().st_size
        for found in (folder / dump, folder / f"{dump}.part")
        if found.is_file()
    ]
    return min(max(sizes, default=0), cap)


def _gb(size: int) -> str:
    return f"{size / 10**9:.1f} GB"


def _setting(field: str) -> str:
    return f"{field} (PLYRIX_{field.upper()})"

"""The mount table, the events table and the inotify limit. Every mount is invented."""

import os
from pathlib import Path

import pytest

from plyrix import mounts

# Two mounts stacked at one mount point: mountinfo lists them in mount order.
STACKED = (
    "22 1 0:21 / / rw - btrfs /dev/fixture1 rw\n"
    "30 22 0:30 / /srv/music rw - ext4 /dev/fixture2 rw\n"
    "31 22 0:31 / /srv/music rw - fuse.mergerfs mergerfs rw\n"
)


@pytest.mark.parametrize(
    "fstype",
    [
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
        "fuse.mergerfs",
        "fuse.shfs",
        "fuse.rclone",
        "fuse.sshfs",
    ],
)
def test_events_arrive_is_false_for_network_and_fuse_types(fstype: str) -> None:
    assert mounts.events_arrive(fstype) is False


@pytest.mark.parametrize("fstype", ["ext4", "xfs", "zfs", "btrfs", "tmpfs", "fuseblk", "overlay"])
def test_events_arrive_is_true_for_local_types(fstype: str) -> None:
    assert mounts.events_arrive(fstype) is True


@pytest.mark.parametrize(
    ("setting", "fstype", "mode"),
    [
        ("auto", "nfs4", "poll"),
        ("auto", "fuse.mergerfs", "poll"),
        ("auto", "ext4", "inotify"),
        ("auto", None, "inotify"),
        ("inotify", "nfs4", "inotify"),
        ("poll", "ext4", "poll"),
    ],
)
def test_resolve_mode(setting: str, fstype: str | None, mode: str) -> None:
    assert mounts.resolve_mode(setting, fstype) == mode


def test_mount_of_takes_the_last_of_two_stacked_mounts() -> None:
    assert mounts.mount_of(b"/srv/music/a", STACKED) == (b"/srv/music", "fuse.mergerfs")


def test_the_old_doctor_names_still_reach_the_mount_functions() -> None:
    from plyrix import doctor

    assert doctor.mount_of is mounts.mount_of
    assert doctor.read_mountinfo is mounts.read_mountinfo
    assert doctor.MOUNTINFO == mounts.MOUNTINFO


def test_a_mount_point_can_be_found_for_a_real_folder(tmp_path: Path) -> None:
    real = os.path.realpath(tmp_path)
    text = f"22 1 0:21 / {real} rw - nfs4 server:/export rw\n"
    assert mounts.mount_of(os.fsencode(tmp_path), text) == (os.fsencode(real), "nfs4")


@pytest.mark.parametrize(
    ("folders", "limit", "degrades"),
    [
        (899, 1000, False),
        (900, 1000, False),
        (901, 1000, True),
        (900, 1001, False),
        (901, 1001, True),
    ],
)
def test_the_watcher_degrades_only_above_nine_tenths_of_the_limit(
    folders: int, limit: int, degrades: bool
) -> None:
    assert mounts.must_degrade(folders, limit) is degrades


@pytest.mark.parametrize(
    ("folders", "limit", "warns"),
    [
        (499, 1000, False),
        (500, 1000, True),
        (501, 1000, True),
        (500, 1001, False),
        (501, 1001, True),
    ],
)
def test_doctor_warns_from_half_the_limit(folders: int, limit: int, warns: bool) -> None:
    assert mounts.near_limit(folders, limit) is warns


def test_inotify_limit_reads_the_number_or_gives_none(tmp_path: Path) -> None:
    good = tmp_path / "max_user_watches"
    good.write_text("524288\n")
    junk = tmp_path / "junk"
    junk.write_text("abc\n")
    assert mounts.inotify_limit(good) == 524288
    assert mounts.inotify_limit(tmp_path / "absent") is None
    assert mounts.inotify_limit(junk) is None


def test_count_folders_counts_every_folder_and_follows_no_symlink(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    (lib / "A" / "B").mkdir(parents=True)
    (lib / "A" / "C").mkdir()
    (lib / "D").mkdir()
    (lib / "A" / "song.flac").write_bytes(b"x")
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (lib / "link").symlink_to(outside)
    # The root, A, B, C and D: a file and a link to a folder are not folders here.
    assert mounts.count_folders(os.fsencode(lib)) == 5
    assert mounts.count_folders(os.fsencode(tmp_path / "absent")) == 0

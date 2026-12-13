"""Which folders a change queues, on temporary folders with no inotify."""

import os
import shutil
import time
from pathlib import Path

import pytest

from plyrix import arrivals, domain
from plyrix.arrivals import Arrival


def make(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")


def classify(root: Path, relative: str, excludes: tuple[str, ...] = ()) -> list[Arrival]:
    base = os.fsencode(root)
    return arrivals.classify(base, os.path.join(base, os.fsencode(relative)), excludes)


def folders(found: list[Arrival]) -> list[bytes]:
    return [arrival.folder for arrival in found]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (b"a.flac", True),
        (b"a.FLAC", True),
        (b"a.Mp3", True),
        (b"a.wav", False),
        (b"a.lrc", False),
        (b"a.txt", False),
        (b"a", False),
    ],
)
def test_the_suffix_test_is_the_walkers(name: bytes, expected: bool) -> None:
    assert arrivals.is_audio(name) is expected
    assert (os.path.splitext(name)[1].lower() in domain.AUDIO_SUFFIXES) is expected


def test_a_track_queues_its_folder(tmp_path: Path) -> None:
    make(tmp_path, "A/B/01.flac")

    assert classify(tmp_path, "A/B/01.flac") == [Arrival(os.fsencode(tmp_path / "A/B"), False)]


def test_a_disc_folder_track_queues_the_disc_folder(tmp_path: Path) -> None:
    make(tmp_path, "Artist/Album/CD1/01.flac")

    assert folders(classify(tmp_path, "Artist/Album/CD1/01.flac")) == [
        os.fsencode(tmp_path / "Artist/Album/CD1")
    ]


def test_an_album_folder_moved_in_queues_each_disc_apart(tmp_path: Path) -> None:
    make(tmp_path, "Artist/Album/Disc 1/01.flac", "Artist/Album/Disc 2/01.flac")

    found = classify(tmp_path, "Artist/Album")

    assert folders(found) == [
        os.fsencode(tmp_path / "Artist/Album/Disc 1"),
        os.fsencode(tmp_path / "Artist/Album/Disc 2"),
    ]
    assert not any(arrival.tree for arrival in found)


def test_a_flat_folder_queues_itself(tmp_path: Path) -> None:
    make(tmp_path, "Album/01.flac", "Album/02.mp3", "Album/cover.jpg")

    assert folders(classify(tmp_path, "Album")) == [os.fsencode(tmp_path / "Album")]


def test_root_level_audio_queues_the_root(tmp_path: Path) -> None:
    make(tmp_path, "01.flac")

    assert classify(tmp_path, "01.flac") == [Arrival(os.fsencode(tmp_path), False)]


@pytest.mark.parametrize(
    "relative",
    [
        ".Trash-1000/files/01.flac",
        ".stfolder/01.flac",
        ".AppleDouble/01.flac",
        ".git/01.flac",
        "A/._01.flac",
        "@eaDir/01.flac/SYNOFILE_THUMB_M.jpg",
        "#recycle/A/01.flac",
        "A/cover.jpg",
        "A/01.lrc",
        "A/.plyrix-0123abcd.part",
        "A/01.txt",
        "A/.01.flac",
        "A/@eaDir/01.flac",
    ],
)
def test_non_music_paths_give_nothing(tmp_path: Path, relative: str) -> None:
    make(tmp_path, relative)

    assert classify(tmp_path, relative) == []


@pytest.mark.parametrize(
    "album",
    ["...And Justice for All", "...Like Clockwork", ".5: The Gray Chapter", ".hidden"],
)
def test_an_album_whose_name_starts_with_a_dot_arrives(tmp_path: Path, album: str) -> None:
    make(tmp_path, f"Artist/{album}/01.flac")

    assert folders(classify(tmp_path, f"Artist/{album}/01.flac")) == [
        os.fsencode(tmp_path / "Artist" / album)
    ]
    assert folders(classify(tmp_path, "Artist")) == [os.fsencode(tmp_path / "Artist" / album)]


def test_a_nas_folder_inside_a_folder_is_not_looked_into(tmp_path: Path) -> None:
    make(tmp_path, "A/01.flac", "A/@eaDir/01.flac/SYNOFILE_THUMB_M.jpg", "A/.Trash/x.flac")
    make(tmp_path, "A/#recycle/y.flac")

    assert folders(classify(tmp_path, "A")) == [os.fsencode(tmp_path / "A")]


def test_a_folder_holding_only_thumbnails_gives_nothing(tmp_path: Path) -> None:
    make(tmp_path, "@eaDir/01.flac/SYNOFILE_THUMB_M.jpg", ".Trash/x.flac")

    assert classify(tmp_path, "@eaDir") == []
    assert classify(tmp_path, ".Trash") == []


def test_an_excluded_folder_is_never_classified(tmp_path: Path) -> None:
    make(tmp_path, "Podcasts/Show/01.mp3", "Music/Album/01.flac")

    assert classify(tmp_path, "Podcasts/Show/01.mp3", ("Podcasts",)) == []
    assert classify(tmp_path, "Podcasts/Show", ("Podcasts",)) == []
    assert folders(classify(tmp_path, "Music/Album/01.flac", ("Podcasts",))) == [
        os.fsencode(tmp_path / "Music/Album")
    ]


def test_an_excluded_folder_inside_a_looked_into_folder_is_left_out(tmp_path: Path) -> None:
    make(tmp_path, "Lib/Podcasts/Show/01.mp3", "Lib/Music/01.flac")

    assert folders(classify(tmp_path, "Lib", ("Lib/Podcasts",))) == [
        os.fsencode(tmp_path / "Lib/Music")
    ]


def test_more_than_200_audio_folders_give_one_tree_arrival(tmp_path: Path) -> None:
    make(tmp_path, *(f"Big/Artist/{n:03d}/01.flac" for n in range(201)))

    found = classify(tmp_path, "Big")

    assert found == [Arrival(os.fsencode(tmp_path / "Big"), True)]


def test_200_audio_folders_give_200_ordinary_arrivals(tmp_path: Path) -> None:
    make(tmp_path, *(f"Big/Artist/{n:03d}/01.flac" for n in range(200)))

    found = classify(tmp_path, "Big")

    assert len(found) == 200
    assert not any(arrival.tree for arrival in found)


def test_a_symlinked_folder_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    make(outside, "Album/01.flac")
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "link").symlink_to(outside, target_is_directory=True)
    make(lib, "Real/01.flac")

    assert classify(lib, "link") == []
    assert folders(arrivals.classify(os.fsencode(lib), os.fsencode(lib / "Real"))) == [
        os.fsencode(lib / "Real")
    ]


def test_a_symlinked_folder_inside_a_looked_into_folder_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    make(outside, "Album/01.flac")
    lib = tmp_path / "lib"
    make(lib, "A/01.flac")
    (lib / "A" / "link").symlink_to(outside, target_is_directory=True)

    assert folders(classify(lib, "A")) == [os.fsencode(lib / "A")]


def test_a_vanished_path_gives_nothing(tmp_path: Path) -> None:
    assert classify(tmp_path, "Gone") == []
    assert classify(tmp_path, "Gone/Deeper") == []


def test_a_path_outside_the_root_gives_nothing(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    make(tmp_path, "lib2/01.flac", "lib/x.flac")

    assert arrivals.classify(os.fsencode(lib), os.fsencode(tmp_path / "lib2/01.flac")) == []


def age(path: Path, seconds: float) -> None:
    """Set the times of path and all it holds to a moment seconds ago, folders last."""
    stamp = time.time() - seconds
    for folder, _, names in os.walk(path, topdown=False):
        for name in names:
            os.utime(os.path.join(folder, name), (stamp, stamp), follow_symlinks=False)
        os.utime(folder, (stamp, stamp))


def scan(root: Path, since: float, excludes: tuple[str, ...] = ()) -> arrivals.Scan:
    return arrivals.changed_dirs(os.fsencode(root), since, excludes)


def after() -> float:
    """Take the moment the scan counts from, then wait out the kernel's coarse clock."""
    since = time.time()
    time.sleep(0.1)
    return since


def test_changed_dirs_finds_a_folder_at_or_after_since_and_not_before(tmp_path: Path) -> None:
    make(tmp_path, "Artist/At/01.flac", "Artist/Before/01.flac")
    since = float(int(time.time()) - 1000)
    os.utime(tmp_path / "Artist/At", (since, since))
    os.utime(tmp_path / "Artist/Before", (since - 1, since - 1))
    os.utime(tmp_path / "Artist", (since - 5000, since - 5000))
    os.utime(tmp_path, (since - 5000, since - 5000))

    found = scan(tmp_path, since)

    assert found.complete
    assert found.folders == (os.fsencode(tmp_path / "Artist/At"),)


def test_changed_dirs_finds_an_album_moved_in_with_its_old_mtime(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    lib = tmp_path / "lib"
    make(stage, "Album/Disc 1/01.flac", "Album/Disc 2/01.flac")
    make(lib, "Artist/Other/01.flac")
    age(stage, 1000)
    age(lib, 1000)
    since = after()

    os.rename(stage / "Album", lib / "Artist" / "Album")

    found = scan(lib, since)
    assert found.complete
    assert found.folders == (
        os.fsencode(lib / "Artist/Album/Disc 1"),
        os.fsencode(lib / "Artist/Album/Disc 2"),
    )


def test_a_bulk_chmod_finds_nothing(tmp_path: Path) -> None:
    for number in range(3):
        make(tmp_path, f"Artist/Album {number}/01.flac", f"Artist/Album {number}/02.flac")
    age(tmp_path, 1000)
    since = after()

    for folder, names, files in os.walk(tmp_path):
        for name in files:
            os.chmod(os.path.join(folder, name), 0o640)
        for name in names:
            os.chmod(os.path.join(folder, name), 0o750)
    os.chmod(tmp_path / "Artist", 0o750)

    found = scan(tmp_path, since)
    assert found.complete
    assert found.folders == ()


def test_changed_dirs_finds_an_album_copied_with_preserved_times_into_an_existing_artist(
    tmp_path: Path,
) -> None:
    stage = tmp_path / "stage"
    lib = tmp_path / "lib"
    make(stage, "Album/01.flac", "Album/02.flac")
    make(lib, "Artist/Existing/01.flac")
    age(stage, 1000)
    age(lib, 1000)
    since = after()

    shutil.copytree(stage / "Album", lib / "Artist" / "Album", copy_function=shutil.copy2)

    found = scan(lib, since)
    assert found.complete
    assert found.folders == (os.fsencode(lib / "Artist/Album"),)


def test_changed_dirs_misses_tracks_copied_with_preserved_times_into_an_existing_album(
    tmp_path: Path,
) -> None:
    stage = tmp_path / "stage"
    lib = tmp_path / "lib"
    make(stage, "Album/02.flac", "Album/03.flac")
    make(lib, "Artist/Album/01.flac")
    age(stage, 1000)
    age(lib, 1000)
    since = after()

    album = lib / "Artist" / "Album"
    for track in sorted((stage / "Album").iterdir()):
        shutil.copy2(track, album / track.name)
    old = time.time() - 1000
    os.utime(album, (old, old))

    found = scan(lib, since)
    assert found.complete
    assert found.folders == ()


def test_changed_dirs_skips_hidden_and_excluded_folders_and_excluded_audio(
    tmp_path: Path,
) -> None:
    make(
        tmp_path,
        "Artist/Good/01.flac",
        "@eaDir/Thumbs/01.flac",
        ".Trash-1000/Gone/01.flac",
        "Skipped/Album/01.flac",
        "Artist/OnlyExcluded/01.skip.flac",
    )
    since = time.time() - 100

    found = scan(tmp_path, since, ("Skipped", "*.skip.flac"))

    assert found.complete
    assert found.folders == (os.fsencode(tmp_path / "Artist/Good"),)


def test_classify_and_holds_audio_skip_an_excluded_audio_file(tmp_path: Path) -> None:
    make(tmp_path, "Artist/Album/01.skip.flac", "Artist/Other/01.flac")
    root = os.fsencode(tmp_path)
    album = os.fsencode(tmp_path / "Artist/Album")

    assert folders(classify(tmp_path, "Artist/Album")) == [album]
    assert arrivals.holds_audio(root, album)
    assert classify(tmp_path, "Artist/Album", ("*.skip.flac",)) == []
    assert not arrivals.holds_audio(root, album, ("*.skip.flac",))
    assert folders(classify(tmp_path, "Artist", ("*.skip.flac",))) == [
        os.fsencode(tmp_path / "Artist/Other")
    ]


def test_changed_dirs_does_not_follow_a_symlinked_folder(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    make(outside, "Album/01.flac")
    lib = tmp_path / "lib"
    make(lib, "Real/01.flac")
    (lib / "link").symlink_to(outside, target_is_directory=True)
    (lib / "Real" / "inner").symlink_to(outside / "Album", target_is_directory=True)

    found = scan(lib, time.time() - 100)

    assert found.complete
    assert found.folders == (os.fsencode(lib / "Real"),)


def test_changed_dirs_stops_when_asked_and_says_it_is_incomplete(tmp_path: Path) -> None:
    make(tmp_path, "A/01.flac")

    found = arrivals.changed_dirs(os.fsencode(tmp_path), 0.0, stop=lambda: True)

    assert not found.complete


def test_changed_dirs_stops_at_a_step_once_asked(tmp_path: Path) -> None:
    for number in range(450):
        (tmp_path / f"d{number:03d}").mkdir()

    calls: list[int] = []

    found = arrivals.changed_dirs(
        os.fsencode(tmp_path),
        0.0,
        stop=lambda: bool(calls),
        progress=lambda: calls.append(1),
    )

    assert not found.complete
    assert calls == [1]


def test_changed_dirs_reports_progress_every_200_directories(tmp_path: Path) -> None:
    for number in range(450):
        (tmp_path / f"d{number:03d}").mkdir()
    calls: list[int] = []

    found = arrivals.changed_dirs(
        os.fsencode(tmp_path), 0.0, progress=lambda: calls.append(len(calls))
    )

    assert found.complete
    assert len(calls) == 2


def test_more_than_200_found_folders_become_one_tree_arrival(tmp_path: Path) -> None:
    root = os.fsencode(tmp_path)
    many = [os.fsencode(tmp_path / f"a{number:03d}") for number in range(201)]

    assert arrivals.capped(root, many) == [Arrival(root, True)]
    assert arrivals.capped(root, many[:200]) == [Arrival(folder, False) for folder in many[:200]]
    assert arrivals.capped(root, []) == []


def listed(folder: Path) -> arrivals.Listing:
    found = arrivals.listing(os.fsencode(folder))
    assert found is not None
    return found


def test_listing_leaves_out_hidden_files_and_keeps_hidden_folders(tmp_path: Path) -> None:
    make(tmp_path, "01.flac", ".plyrix-0123abcd.part", ".DS_Store", "01.lrc")
    (tmp_path / "...And Justice for All").mkdir()

    found = listed(tmp_path)

    assert found.names == frozenset({b"01.flac", b"01.lrc", b"...And Justice for All"})
    assert found.audio_ctime == os.lstat(tmp_path / "01.flac").st_ctime


def test_listing_of_a_folder_that_cannot_be_listed_is_none(tmp_path: Path) -> None:
    assert arrivals.listing(os.fsencode(tmp_path / "gone")) is None


def test_listing_audio_ctime_is_zero_with_no_audio_and_ignores_a_symlink(tmp_path: Path) -> None:
    make(tmp_path, "cover.jpg")
    (tmp_path / "link.flac").symlink_to(tmp_path / "cover.jpg")

    assert listed(tmp_path).audio_ctime == 0.0


@pytest.mark.parametrize(("audio", "sidecar"), [("a.flac", "a.lrc"), ("b.MP3", "b.txt")])
def test_only_sidecars_added_is_true_for_lrc_and_txt_beside_audio_already_there(
    tmp_path: Path, audio: str, sidecar: str
) -> None:
    make(tmp_path, audio)
    before = listed(tmp_path)

    make(tmp_path, sidecar)

    assert arrivals.only_sidecars_added(before, listed(tmp_path))


def test_only_sidecars_added_is_true_for_both_sidecars_of_one_track_at_once(
    tmp_path: Path,
) -> None:
    make(tmp_path, "a.flac")
    before = listed(tmp_path)

    make(tmp_path, "a.lrc", "a.txt")

    assert arrivals.only_sidecars_added(before, listed(tmp_path))


def _new_audio(folder: Path) -> None:
    make(folder, "b.flac")


def _a_cover(folder: Path) -> None:
    make(folder, "cover.jpg")


def _an_orphan_sidecar(folder: Path) -> None:
    make(folder, "orphan.lrc")


def _a_name_gone(folder: Path) -> None:
    os.unlink(folder / "gone.jpg")
    make(folder, "a.lrc")


def _nothing_new(folder: Path) -> None:
    return None


def _a_sub_folder(folder: Path) -> None:
    (folder / "Disc 2").mkdir()


def _an_audio_file_touched(folder: Path) -> None:
    time.sleep(0.05)
    make(folder, "a.lrc")
    os.utime(folder / "a.flac")


@pytest.mark.parametrize(
    "change",
    [
        _new_audio,
        _a_cover,
        _an_orphan_sidecar,
        _a_name_gone,
        _nothing_new,
        _a_sub_folder,
        _an_audio_file_touched,
    ],
)
def test_only_sidecars_added_is_false_for_any_other_change(tmp_path: Path, change: object) -> None:
    make(tmp_path, "a.flac", "gone.jpg")
    before = listed(tmp_path)
    time.sleep(0.05)

    assert callable(change)
    change(tmp_path)

    assert not arrivals.only_sidecars_added(before, listed(tmp_path))


def test_a_sidecar_with_an_odd_suffix_case_is_not_one_of_plyrix_s(tmp_path: Path) -> None:
    make(tmp_path, "a.flac")
    before = listed(tmp_path)

    make(tmp_path, "a.LRC")

    assert not arrivals.only_sidecars_added(before, listed(tmp_path))


def test_changed_dirs_reports_each_found_folder_s_mtime(tmp_path: Path) -> None:
    make(tmp_path, "A/01.flac", "B/01.flac")
    since = after()
    make(tmp_path, "C/01.flac")

    found = scan(tmp_path, since)

    assert found.folders == (os.fsencode(tmp_path / "C"),)
    assert found.mtimes == (os.lstat(tmp_path / "C").st_mtime,)


def stamp(path: Path, when: float) -> None:
    os.utime(path, (when, when))


def test_changed_since_sees_a_new_folder_or_audio_mtime_and_nothing_else(tmp_path: Path) -> None:
    make(tmp_path, "A/B/01.flac", "A/B/01.lrc", "A/B/cover.jpg")
    folder = tmp_path / "A" / "B"
    root, found = os.fsencode(tmp_path), os.fsencode(folder)
    since = 1000.0
    for name in ("01.flac", "01.lrc", "cover.jpg"):
        stamp(folder / name, since - 100)
    stamp(folder, since - 100)
    assert arrivals.changed_since(root, found, since) is False

    # Only a lyric file or a cover newer than since: not a change to the music.
    stamp(folder / "01.lrc", since + 100)
    stamp(folder / "cover.jpg", since + 100)
    stamp(folder, since - 100)
    assert arrivals.changed_since(root, found, since) is False

    stamp(folder / "01.flac", since)
    assert arrivals.changed_since(root, found, since) is True

    stamp(folder / "01.flac", since - 100)
    stamp(folder, since)
    assert arrivals.changed_since(root, found, since) is True


def test_changed_since_ignores_excluded_and_hidden_audio(tmp_path: Path) -> None:
    make(tmp_path, "A/B/01.flac", "A/B/.hidden.flac", "A/B/skip.flac")
    folder = tmp_path / "A" / "B"
    root, found = os.fsencode(tmp_path), os.fsencode(folder)
    since = 1000.0
    for path in (folder, *folder.iterdir()):
        stamp(path, since - 100)
    stamp(folder / ".hidden.flac", since + 100)
    stamp(folder / "skip.flac", since + 100)
    assert arrivals.changed_since(root, found, since, ("A/B/skip.flac",)) is False
    assert arrivals.changed_since(root, found, since) is True


def test_changed_since_counts_a_folder_it_cannot_read_and_follows_no_symlink(
    tmp_path: Path,
) -> None:
    root = os.fsencode(tmp_path)
    assert arrivals.changed_since(root, os.fsencode(tmp_path / "gone"), 1000.0) is True
    make(tmp_path, "elsewhere/01.flac", "A/B/note.txt")
    stamp(tmp_path / "elsewhere" / "01.flac", 5000.0)
    folder = tmp_path / "A" / "B"
    (folder / "01.flac").symlink_to(tmp_path / "elsewhere" / "01.flac")
    stamp(folder / "note.txt", 500.0)
    stamp(folder, 500.0)
    assert arrivals.changed_since(root, os.fsencode(folder), 1000.0) is False

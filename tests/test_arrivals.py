"""Which folders a change queues, on temporary folders with no inotify."""

import os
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

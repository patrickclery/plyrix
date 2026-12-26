"""Image gate: the locally built plyrix:local image, checked from outside.

Skipped unless PLYRIX_DOCKER_GATE=1. It runs in ci.yml's image job and in release.yml's
image-check, and by hand after a local build. PLYRIX_GATE_IMAGE picks the image (default
plyrix:local), and DOCKER_DEFAULT_PLATFORM selects the platform for a foreign-architecture image.
The gate checks the result: plyrix runs, as uid 1000, with its tools on PATH, cron mode refuses a
schedule of more than one line, and the image holds no dump, no lyrics and none of the working
tree's private files.
"""

import fcntl
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from lrclib_fixture import gz_bytes, make_db, running_dump_server
from plyrix import __version__

IMAGE = os.environ.get("PLYRIX_GATE_IMAGE", "plyrix:local")

pytestmark = [
    pytest.mark.docker_image,
    pytest.mark.skipif(
        os.environ.get("PLYRIX_DOCKER_GATE") != "1",
        reason="set PLYRIX_DOCKER_GATE=1 after building plyrix:local",
    ),
]


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    if shutil.which("docker") is None:
        pytest.fail("PLYRIX_DOCKER_GATE=1 but docker is not on PATH")
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=False, timeout=600
    )


def test_help_runs() -> None:
    proc = docker("run", "--rm", IMAGE, "--help")

    assert proc.returncode == 0, proc.stderr
    assert "plyrix" in proc.stdout


def test_the_image_runs_as_1000() -> None:
    uid = docker("run", "--rm", "--entrypoint", "id", IMAGE, "-u")
    user = docker("image", "inspect", "--format", "{{.Config.User}}", IMAGE)

    assert uid.returncode == 0, uid.stderr
    assert uid.stdout.strip() == "1000"
    assert user.returncode == 0, user.stderr
    assert user.stdout.strip() == "1000:1000"


def test_its_tools_are_on_path() -> None:
    tools = ("tini", "supercronic", "ionice", "plyrix", "curl", "bash", "gzip", "flock")
    script = " && ".join(f"command -v {tool}" for tool in tools)
    proc = docker("run", "--rm", "--entrypoint", "sh", IMAGE, "-c", script)

    assert proc.returncode == 0, proc.stderr
    assert len(proc.stdout.splitlines()) == len(tools)


def test_cron_mode_refuses_a_schedule_of_more_than_one_line() -> None:
    proc = docker("run", "--rm", "-e", "CRON_SCHEDULE=@weekly\n* * * * * id", IMAGE)

    assert proc.returncode == 2, proc.stderr
    assert "CRON_SCHEDULE" in proc.stderr


def test_the_image_holds_no_dump_lyrics_or_private_file() -> None:
    proc = docker(
        "run", "--rm", "--entrypoint", "find", IMAGE, "/", "-xdev",
        "(",
        "-name", "*.sqlite3*", "-o", "-name", "lrclib-db-dump*", "-o", "-name", "*.lrc",
        "-o", "-name", "PROJECT-BRIEF.md", "-o", "-name", "CLAUDE.local.md",
        "-o", "(", "-type", "d", "(", "-name", ".planning", "-o", "-name", ".claude", ")", ")",
        ")", "-print",
    )  # fmt: skip

    # find exits 1 when it can't read a folder as uid 1000; the listing is what counts.
    assert proc.returncode in (0, 1), proc.stderr
    assert proc.stdout == ""


SETUP = "/opt/plyrix-setup/lrclib-setup.sh"


def run_setup(
    data: Path, state: Path, listing_url: str, base_url: str
) -> subprocess.CompletedProcess[str]:
    """Run the image's own dump setup as the test's uid, with only a data and a state folder."""
    return docker(
        "run", "--rm", "--network", "host",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--entrypoint", "/usr/bin/tini",
        "-e", "LRCLIB_DATA=/data", "-e", "LRCLIB_CONTAINER=1",
        "-e", f"LRCLIB_DUMP_LISTING={listing_url}", "-e", f"LRCLIB_DUMP_BASE={base_url}",
        "-e", "PLYRIX_MUSIC_ROOT=/music", "-e", "PLYRIX_LRCLIB_URL=http://127.0.0.1:9/api",
        "-v", f"{data}:/data", "-v", f"{state}:/state",
        IMAGE, "--", SETUP,
    )  # fmt: skip


def files_under(folder: Path) -> dict[str, bytes]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def test_the_image_loads_a_dump_with_its_own_setup_then_skips(tmp_path: Path) -> None:
    # The setup with no argument and no variant loads the Classic edition.
    name = "lrclib-db-dump-classic-20261030T182259Z.sqlite3.gz"
    served = make_db(tmp_path / "served.sqlite3", 4)
    data = tmp_path / "data"
    state = tmp_path / "state"
    data.mkdir()
    state.mkdir()
    with running_dump_server() as server:
        server.offer(name, gz_bytes(served))

        first = run_setup(data, state, server.listing_url, server.base_url)

        assert first.returncode == 0, first.stderr
        assert (data / "db.sqlite3").read_bytes() == served.read_bytes()
        assert f"lrclib-setup: {name} is loaded" in first.stdout
        assert f"lrclib-setup: plyrix recorded {name} as LRCLIB's live dump" in first.stdout
        assert server.agents
        assert set(server.agents) == {
            f"plyrix/{__version__} (https://github.com/patrickclery/plyrix)"
        }

        requests = list(server.requests)
        before = files_under(data)

        second = run_setup(data, state, server.listing_url, server.base_url)

        assert second.returncode == 0, second.stderr
        assert second.stdout.splitlines() == [
            "lrclib-setup: LRCLIB_DATA already holds a database, so nothing is loaded;"
            " for newer dumps, see Keeping LRCLIB current in plyrix's README"
        ]
        assert server.requests == requests
        assert files_under(data) == before


def test_the_setup_is_in_the_image_owned_by_root() -> None:
    script = SETUP
    library = "/opt/plyrix-setup/lib/lrclib-dump.sh"
    check = (
        f"stat -c '%u:%g %a' {script} {library} && ! test -w {script} && ! test -w {library}"
        f' && ! test -w /opt/plyrix-setup/lib && test "$(id -u)" = 1000'
    )
    proc = docker("run", "--rm", "--entrypoint", "sh", IMAGE, "-c", check)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["0:0 755", "0:0 644"]


def test_the_setup_in_the_image_exits_75_when_the_lock_is_held(tmp_path: Path) -> None:
    name = "lrclib-db-dump-20261030T182259Z.sqlite3.gz"
    served = make_db(tmp_path / "served.sqlite3", 4)
    data = tmp_path / "data"
    state = tmp_path / "state"
    data.mkdir()
    state.mkdir()
    lock = data / ".plyrix-update.lock"
    with running_dump_server() as server, lock.open("a") as held:
        server.offer(name, gz_bytes(served))
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

        proc = run_setup(data, state, server.listing_url, server.base_url)

        assert proc.returncode == 75, proc.stderr
        assert "another update of LRCLIB_DATA is running" in proc.stderr
        assert server.requests == []
    assert sorted(files_under(data)) == [lock.name]
    assert files_under(state) == {}

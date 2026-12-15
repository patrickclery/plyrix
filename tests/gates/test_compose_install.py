"""Compose install gate: the one-file install, run from a checkout through its build override.

Docker tests are skipped unless PLYRIX_COMPOSE_GATE names a scratch folder, and never run in hosted
CI; the static tests run everywhere. The gate uses the compose project plyrix-gate-install (set
through COMPOSE_PROJECT_NAME, never plyrix), LRCLIB loopback port 13302, and a dumps container of
its own published on the docker bridge address at port 13303, because a host firewall can drop a
container's requests to a server on the host. It never touches another container, and serves only
an invented dump.
"""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from lrclib_fixture import gz_bytes, insert_tracks, listed, listing, make_db

pytestmark = pytest.mark.compose_install

CHECKOUT = Path(__file__).resolve().parents[2]
PROJECT = "plyrix-gate-install"
LRCLIB_PORT = 13302
DUMPS_PORT = 13303
DUMPS_NAME = "plyrix-gate-install-dumps"
FLAG = "PLYRIX_COMPOSE_GATE"
# Another measurement's project, which may be running while this gate is.
OTHER_PROJECTS = {"plyrix-measure"}
# Docker's own names for a container started without --name: adjective_surname.
GENERATED_NAME = re.compile(r"^[a-z]+_[a-z]+$")
# Every name compose.yaml reads, so the gate can keep the host's values of them out of its runs.
COMPOSE_VARIABLES = frozenset(
    re.findall(r"\$\{([A-Za-z0-9_]+)", (CHECKOUT / "compose.yaml").read_text(encoding="utf-8"))
)
DUMP_NAME = "lrclib-db-dump-20261030T182259Z.sqlite3.gz"
BUILD_TIMEOUT = 1800
RUN_TIMEOUT = 900

needs_gate = pytest.mark.skipif(
    not os.environ.get(FLAG), reason=f"set {FLAG} to a scratch folder for the throwaway project"
)


def docker(*args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    if shutil.which("docker") is None:
        pytest.fail(f"{FLAG} is set but docker is not on PATH")
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=False, timeout=timeout
    )


def containers() -> dict[str, tuple[str, str, str]]:
    """Return each container's name with its ID, state and compose project."""
    proc = docker(
        "ps", "-a", "--no-trunc",
        "--format", '{{.Names}}\t{{.ID}}\t{{.State}}\t{{.Label "com.docker.compose.project"}}',
    )  # fmt: skip
    assert proc.returncode == 0, "docker ps failed"
    listed_containers = {}
    for line in proc.stdout.splitlines():
        name, ident, state, project = line.split("\t")
        listed_containers[name] = (ident, state, project)
    return listed_containers


def bridge_address() -> str:
    """Return the docker bridge's gateway, where the dumps container is published."""
    proc = docker("network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
    address = proc.stdout.strip()
    if proc.returncode != 0 or not address:
        pytest.fail("the docker bridge network has no gateway address to publish the dumps on")
    return address


def gate_env(base: Mapping[str, str]) -> dict[str, str]:
    """Return base without the variables compose reads or sets, and with the gate's project."""
    kept = {
        name: value
        for name, value in base.items()
        if name not in COMPOSE_VARIABLES and not name.startswith("COMPOSE_")
    }
    return kept | {"COMPOSE_PROJECT_NAME": PROJECT}


def serve_dump(folder: Path) -> tuple[str, bytes]:
    """Write an invented dump and its listing into folder, and return the name and database."""
    with tempfile.TemporaryDirectory(prefix="served-") as build:
        database = make_db(Path(build) / "db.sqlite3", 4)
        insert_tracks(database, [("Fixture Artist", "Fixture Title")])
        payload = gz_bytes(database)
        raw = database.read_bytes()
    (folder / DUMP_NAME).write_bytes(payload)
    (folder / "listing").write_bytes(listing(listed(DUMP_NAME, len(payload))))
    return DUMP_NAME, raw


def wait_for(check: Callable[[], bool], timeout: float = 60) -> bool:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if check():
            return True
        time.sleep(0.5)
    return False


def listing_answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as answer:  # noqa: S310
            return bool(answer.status == 200)
    except (urllib.error.URLError, OSError):
        return False


def start_dumps(image: str, folder: Path) -> tuple[str, str]:
    """Serve folder from the dumps container, and return the listing URL and the base URL."""
    address = bridge_address()
    started = docker(
        "run", "-d", "--pull", "never", "--name", DUMPS_NAME,
        "--user", f"{os.getuid()}:{os.getgid()}",
        "-p", f"{address}:{DUMPS_PORT}:8000",
        "-v", f"{folder}:/srv:ro",
        "--entrypoint", "python",
        image, "-m", "http.server", "8000", "--directory", "/srv",
    )  # fmt: skip
    assert started.returncode == 0, started.stderr
    base = f"http://{address}:{DUMPS_PORT}"
    assert wait_for(lambda: listing_answers(f"{base}/listing")), (
        "the dumps container never answered"
    )
    return f"{base}/listing", base


def dumps_requests() -> int:
    """Return how many requests the dumps container has logged."""
    proc = docker("logs", DUMPS_NAME)
    assert proc.returncode == 0, proc.stderr
    return len(re.findall(r'"(?:GET|HEAD) /', proc.stdout + proc.stderr))


@dataclass
class Run:
    """One gate run's folder, and how to bring its compose project down."""

    path: Path
    compose: list[str] = field(default_factory=list)

    def env_file(self, **values: str) -> Path:
        """Write the run's gate.env and return it."""
        target = self.path / "gate.env"
        target.write_text(
            "".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8"
        )
        return target


def sha256_of_files(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def outside_the_project(
    listed_containers: Mapping[str, tuple[str, str, str]],
) -> dict[str, tuple[str, str, str]]:
    return {
        name: entry
        for name, entry in listed_containers.items()
        if name != DUMPS_NAME
        and entry[2] != PROJECT
        and entry[2] not in OTHER_PROJECTS
        and not GENERATED_NAME.fullmatch(name)
    }


@pytest.fixture
def run_folder() -> Iterator[Run]:
    """A fresh run folder, with a teardown that always runs and checks nothing else changed."""
    scratch = Path(os.environ[FLAG]).resolve()
    if not scratch.is_dir():
        pytest.fail(f"{FLAG} is not a folder")
    before = containers()
    if DUMPS_NAME in before:
        pytest.fail(f"a container named {DUMPS_NAME} already exists")
    run = Run(Path(tempfile.mkdtemp(prefix="run-", dir=scratch)))
    try:
        yield run
    finally:
        docker("rm", "-f", DUMPS_NAME)
        if run.compose:
            subprocess.run(
                [*run.compose, "down", "-v", "--remove-orphans"],
                env=gate_env(os.environ),
                capture_output=True,
                check=False,
                timeout=300,
            )
        try:
            shutil.rmtree(run.path)
        except OSError:
            # Files another uid owns, removed through the image that made them.
            docker(
                "run", "--rm", "--pull", "never", "--user", "0", "--entrypoint", "sh",
                "-v", f"{run.path}:/run-folder", "plyrix:local",
                "-c", "rm -rf /run-folder/* /run-folder/.[!.]*",
            )  # fmt: skip
            shutil.rmtree(run.path, ignore_errors=True)
        after = containers()
        assert DUMPS_NAME not in after
        assert not run.path.exists()
        assert outside_the_project(after) == outside_the_project(before), (
            "a container outside the gate's project changed"
        )


@needs_gate
def test_a_checkout_loads_a_dump_through_the_setup_service_then_skips(run_folder: Run) -> None:
    path = run_folder.path
    for name in ("music", "lrclib", "state", "served"):
        (path / name).mkdir()
    ids = f"{os.getuid()}:{os.getgid()}"
    run_folder.compose = [
        "docker", "compose",
        "-f", str(CHECKOUT / "compose.yaml"),
        "-f", str(CHECKOUT / "compose.build.yaml"),
        "--env-file", str(path / "gate.env"),
    ]  # fmt: skip
    env = gate_env(os.environ)

    # The first env file has no dump host yet; the build needs only the three paths.
    run_folder.env_file(
        MUSIC_ROOT=str(path / "music"),
        LRCLIB_DATA=str(path / "lrclib"),
        STATE_DIR=str(path / "state"),
        LRCLIB_USER=ids,
        CONTAINER_USER=ids,
    )
    built = subprocess.run(
        [*run_folder.compose, "build", "lrclib-setup"],
        env=env, capture_output=True, text=True, check=False, timeout=BUILD_TIMEOUT,
    )  # fmt: skip
    assert built.returncode == 0, built.stderr[-2000:]

    name, database = serve_dump(path / "served")
    listing_url, base_url = start_dumps("plyrix:local", path / "served")
    run_folder.env_file(
        MUSIC_ROOT=str(path / "music"),
        LRCLIB_DATA=str(path / "lrclib"),
        STATE_DIR=str(path / "state"),
        LRCLIB_USER=ids,
        CONTAINER_USER=ids,
        LRCLIB_DUMP_LISTING=listing_url,
        LRCLIB_DUMP_BASE=base_url,
    )
    setup = [*run_folder.compose, "run", "--rm", "-T", "lrclib-setup"]

    first = subprocess.run(
        setup, env=env, capture_output=True, text=True, check=False, timeout=RUN_TIMEOUT
    )

    assert first.returncode == 0, first.stdout + first.stderr
    assert f"lrclib-setup: loading {name}" in first.stdout
    assert f"lrclib-setup: {name} is loaded" in first.stdout
    assert f"lrclib-setup: plyrix recorded {name} as LRCLIB's live dump" in first.stdout
    assert (path / "lrclib" / "db.sqlite3").read_bytes() == database

    requests = dumps_requests()
    before = sha256_of_files(path / "lrclib")

    second = subprocess.run(
        setup, env=env, capture_output=True, text=True, check=False, timeout=RUN_TIMEOUT
    )

    assert second.returncode == 0, second.stdout + second.stderr
    assert (
        second.stdout.strip()
        .splitlines()[-1]
        .startswith("lrclib-setup: LRCLIB_DATA already holds a database")
    )
    assert dumps_requests() == requests
    assert sha256_of_files(path / "lrclib") == before


def test_the_gate_uses_its_own_project_port_and_folders() -> None:
    text = Path(__file__).read_text(encoding="utf-8")

    assert PROJECT == "plyrix-gate-install" and PROJECT != "plyrix"
    assert (LRCLIB_PORT, DUMPS_PORT) == (13302, 13303)
    assert FLAG == "PLYRIX_COMPOSE_GATE"
    assert "/" + "tank" not in text
    assert {"MUSIC_ROOT", "LRCLIB_DATA", "STATE_DIR", "LRCLIB_DUMP_LISTING"} <= COMPOSE_VARIABLES
    assert gate_env(
        {"COMPOSE_FILE": "x.yaml", "COMPOSE_PROFILES": "tools", "MUSIC_ROOT": "/m", "PATH": "/bin"}
    ) == {"PATH": "/bin", "COMPOSE_PROJECT_NAME": "plyrix-gate-install"}

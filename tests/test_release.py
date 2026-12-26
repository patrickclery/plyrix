"""Hold the tag-driven release to D-17, D-18 and D-19, and prove publish-check's release mode.

The workflow rules read release.yml. The release-mode proofs run on a clone of this repo, so the
full gate runs on real files; `origin` in the clone is a local path, so nothing touches a network.
"""

import json
import os
import re
import shutil
import subprocess
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]  # PyYAML ships no stubs

import plyrix
from test_repo_scan import base_env
from test_workflows import ancestors, is_publishing

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / ".github" / "workflows" / "release.yml"
RELEASING = ROOT / "RELEASING.md"
COMPOSE = ROOT / "compose.yaml"
ORDER = ["verify", "dist", "image-check", "pypi", "image-publish", "github-release"]
CHECKS = ("verify", "dist", "image-check")
PUBLISH = ("pypi", "image-publish", "github-release")
# The clone holds this repo's tests, which hold test_repo_scan's planted term, so its deny-list
# plants a term built here, which appears in no file as one word.
CLONE_TERM = "zz" + "releasegate" + "term"
CLONE_DENY_LIST = f"""\
[extend]
useDefault = true

[[rules]]
id = "planted"
description = "planted placeholder term"
regex = "{CLONE_TERM}"
keywords = ["{CLONE_TERM}"]
"""
IMAGE = "ghcr.io/patrickclery/plyrix"
# The one release tag shape: the trigger's filter pattern, and the same shape as a regex.
TAG_TRIGGER = "v[0-9]+.[0-9]+.[0-9]+"
TAG_SHAPE = r"^v[0-9]+\.[0-9]+\.[0-9]+$"
NESTED = "PLYRIX_RELEASE_GATE_PROOF"


def release() -> dict[Any, Any]:
    data = yaml.safe_load(RELEASE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def jobs() -> dict[str, dict[str, Any]]:
    result = release()["jobs"]
    assert isinstance(result, dict)
    return result


def step_uses(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [s for s in job["steps"] if str(s.get("uses", "")).startswith(f"{action}@")]


def runs(job: dict[str, Any]) -> list[str]:
    return [" ".join(str(s["run"]).split()) for s in job["steps"] if "run" in s]


def pyproject_version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = data["project"]["version"]
    assert isinstance(version, str)
    return version


def test_release_runs_only_on_a_version_tag_push_or_by_hand() -> None:
    data = release()
    on = data.get("on", data.get(True))
    assert on == {"push": {"tags": [TAG_TRIGGER]}, "workflow_dispatch": None}
    assert data["permissions"] == {}
    assert data["concurrency"]["cancel-in-progress"] is False


def test_no_publish_job_can_start_before_the_checks() -> None:
    found = jobs()
    assert list(found) == ORDER
    assert "needs" not in found["verify"]
    for name in PUBLISH:
        assert set(CHECKS) <= ancestors(found, name), name
    for name in CHECKS:
        job = found[name]
        assert not is_publishing(job), name
        assert "packages" not in (job.get("permissions") or {}), name
        assert job.get("environment") is None, name
        assert not step_uses(job, "docker/login-action"), name
        for build in step_uses(job, "docker/build-push-action"):
            assert build["with"]["push"] is False, name
    assert "github.event_name == 'push'" in found["pypi"]["if"]
    assert found["image-publish"]["needs"] in ("pypi", ["pypi"])
    for name in PUBLISH:
        condition = str(found[name].get("if", ""))
        for override in ("always()", "failure()", "cancelled()"):
            assert override not in condition, name


def test_image_check_smoke_tests_and_scans_both_architectures() -> None:
    job = jobs()["image-check"]
    builds = step_uses(job, "docker/build-push-action")
    assert [b["with"]["platforms"] for b in builds] == ["linux/amd64", "linux/arm64"]
    assert [b["with"]["tags"] for b in builds] == ["plyrix:local", "plyrix:arm64"]
    scans = step_uses(job, "anchore/scan-action")
    assert [s["with"]["image"] for s in scans] == ["plyrix:local", "plyrix:arm64"]
    for scan in scans:
        assert scan["with"]["fail-build"] is True
        assert scan["with"]["severity-cutoff"] == "high"
        assert scan["with"]["only-fixed"] is True
    # The gate skips every test unless PLYRIX_DOCKER_GATE is 1, and a skipped run exits 0, so
    # each architecture's step is pinned whole: dropping the switch or a step fails here.
    gate = "uv run pytest tests/gates/test_image.py -m docker_image"
    gates = [s for s in job["steps"] if "tests/gates/test_image.py" in str(s.get("run", ""))]
    assert [s["name"] for s in gates] == ["Image gate on amd64", "Smoke test on arm64 under QEMU"]
    amd64, arm64 = gates
    # With no PLYRIX_GATE_IMAGE the gate reads plyrix:local, the amd64 build.
    assert amd64["env"] == {"PLYRIX_DOCKER_GATE": "1"}
    assert " ".join(amd64["run"].split()) == gate
    assert arm64["env"] == {
        "PLYRIX_DOCKER_GATE": "1",
        "PLYRIX_GATE_IMAGE": "plyrix:arm64",
        "DOCKER_DEFAULT_PLATFORM": "linux/arm64",
    }
    lines = [" ".join(line.split()) for line in arm64["run"].splitlines()]
    assert lines[0] == "set -euo pipefail"
    assert lines[-1] == gate
    assert any("docker image inspect" in line and line.endswith("= arm64") for line in lines)
    for step in [*gates, *scans]:
        assert "if" not in step, step
        assert "continue-on-error" not in step, step
    assert "if" not in job
    assert "continue-on-error" not in job
    assert "env" not in job


def test_each_job_holds_only_the_permission_it_needs() -> None:
    found = jobs()
    granted = {
        name: {k for k, v in (job.get("permissions") or {}).items() if v == "write"}
        for name, job in found.items()
    }
    assert granted == {
        "verify": set(),
        "dist": set(),
        "image-check": set(),
        "pypi": {"id-token"},
        "image-publish": {"packages"},
        "github-release": {"contents"},
    }
    assert found["pypi"]["environment"]["name"] == "pypi"
    for name, job in found.items():
        assert job.get("environment") is None or name == "pypi"


def test_no_release_job_uses_a_cache() -> None:
    for name, job in jobs().items():
        for step in step_uses(job, "astral-sh/setup-uv"):
            assert step["with"]["enable-cache"] is False, name
        for step in step_uses(job, "docker/build-push-action"):
            assert "cache-from" not in step["with"], name


def test_verify_checks_the_tag_and_runs_the_suite_on_3_14() -> None:
    job = jobs()["verify"]
    text = " ".join(runs(job))
    assert "git cat-file -t" in text
    assert "uv version --short" in text
    check = next(s for s in job["steps"] if s.get("name") == "Check the tag")
    assert check["if"] == "github.ref_type == 'tag'"
    assert "continue-on-error" not in check
    commands = runs(job)
    for command in ["uv lock --check", "uv sync --locked", "uv run pytest"]:
        assert command in commands
    assert step_uses(job, "astral-sh/setup-uv")[0]["with"]["python-version"] == "3.14"


def test_dist_builds_and_checks_and_pypi_publishes_by_trusted_publishing() -> None:
    found = jobs()
    commands = runs(found["dist"])
    assert "uv build" in commands
    assert "uvx twine==7.0.0 check --strict dist/*" in commands
    assert step_uses(found["dist"], "actions/upload-artifact")
    assert step_uses(found["pypi"], "actions/download-artifact")
    publish = step_uses(found["pypi"], "pypa/gh-action-pypi-publish")
    assert len(publish) == 1
    options = publish[0]["with"]
    assert options["attestations"] is True
    assert not {"password", "user", "repository-url"} & set(options)


def test_the_image_is_multi_arch_attested_and_tagged_by_the_script() -> None:
    job = jobs()["image-publish"]
    assert step_uses(job, "docker/setup-qemu-action")
    assert step_uses(job, "docker/setup-buildx-action")
    login = step_uses(job, "docker/login-action")
    assert len(login) == 1 and login[0]["with"]["registry"] == "ghcr.io"
    assert "GITHUB_TOKEN" in login[0]["with"]["password"]
    build = step_uses(job, "docker/build-push-action")
    assert len(build) == 1
    options = build[0]["with"]
    assert options["platforms"] == "linux/amd64,linux/arm64"
    assert options["push"] is True
    assert options["provenance"] == "mode=max"
    assert options["sbom"] is True
    tags_step = [s for s in job["steps"] if s.get("id") == "tags"]
    assert len(tags_step) == 1
    assert tags_step[0]["env"] == {"TAG": "${{ github.ref_name }}"}
    assert 'scripts/image-tags.sh "$TAG"' in tags_step[0]["run"]
    assert step_uses(job, "anchore/scan-action")


TAG_SCRIPT = ROOT / "scripts" / "image-tags.sh"


# `uv version --short` prints a pre-release as `0.1.0rc1`, so that is the spelling a tag would
# need to pass verify's version comparison; it and the post and four-part forms are refused too.
NOT_RELEASE_TAGS = [
    "release-1",
    "v1.2",
    "v0.1.0rc1",
    "v0.1.0-rc.1",
    "v0.1.0.post1",
    "v1.2.3.4",
    "0.1.0",
    "v0.1.0\n",
    "",
]


def image_tags(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    # Run as the workflow runs it, with no interpreter in front, so a lost executable bit fails.
    return subprocess.run(
        [str(TAG_SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        stdin=None if stdin is not None else subprocess.DEVNULL,
    )


def test_the_tag_script_is_executable_in_the_index() -> None:
    # The workflow checks out the index's mode, not this working tree's.
    entry = subprocess.run(
        ["git", "ls-files", "--stage", "--", "scripts/image-tags.sh"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert entry.split()[0] == "100755", entry
    assert os.access(TAG_SCRIPT, os.X_OK)


def test_verify_refuses_a_tag_the_tag_script_refuses_before_anything_publishes() -> None:
    found = jobs()
    check = next(s for s in found["verify"]["steps"] if s.get("name") == "Check the tag")
    assert check["env"] == {"TAG": "${{ github.ref_name }}"}
    lines = [" ".join(line.split()) for line in str(check["run"]).splitlines()]
    assert lines[0] == "set -euo pipefail"
    assert 'scripts/image-tags.sh "$TAG" >/dev/null' in lines
    # The same call image-publish makes after PyPI, so the two cannot disagree about a tag.
    publish = next(s for s in found["image-publish"]["steps"] if s.get("id") == "tags")
    assert 'scripts/image-tags.sh "$TAG"' in publish["run"]
    for name in PUBLISH:
        assert "verify" in ancestors(found, name), name


def test_the_trigger_the_tag_script_and_publish_check_accept_one_tag_shape() -> None:
    assert TAG_TRIGGER.replace(".", "\\.") == TAG_SHAPE.strip("^$")
    gate = (ROOT / "scripts" / "publish-check.sh").read_text(encoding="utf-8")
    assert f'[[ "$tag" =~ {TAG_SHAPE} ]] || fail' in gate
    for tag in ["v0.1.0", "v2.10.3", *NOT_RELEASE_TAGS]:
        accepted = image_tags(tag).returncode == 0
        assert accepted == (re.fullmatch(TAG_SHAPE.strip("^$"), tag) is not None), tag


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v0.1.0", ["0.1.0", "0.1", "latest"]),
        ("v2.10.3", ["2.10.3", "2.10", "latest"]),
    ],
)
def test_image_tags_follow_the_tag_policy(tag: str, expected: list[str]) -> None:
    result = image_tags(tag)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"{IMAGE}:{name}" for name in expected]


@pytest.mark.parametrize("tag", NOT_RELEASE_TAGS)
def test_image_tags_refuse_anything_that_is_not_a_release_tag(tag: str) -> None:
    result = image_tags(tag)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "is not a vX.Y.Z release tag" in result.stderr


def test_image_tags_need_an_argument() -> None:
    result = image_tags()
    assert result.returncode != 0
    assert result.stdout == ""
    assert "usage" in result.stderr


@pytest.mark.parametrize(
    ("tag", "existing", "expected"),
    [
        ("v0.1.0", ["v0.1.0"], ["0.1.0", "0.1", "latest"]),
        ("v0.1.1", ["v0.1.0", "v0.1.1", "v0.2.0"], ["0.1.1", "0.1"]),
        ("v0.1.1", ["v0.1.1", "v0.1.2", "v0.2.0"], ["0.1.1"]),
        ("v0.2.0", ["v0.1.9", "v0.2.0"], ["0.2.0", "0.2", "latest"]),
        # Numeric order, not text order: 0.10.0 is above 0.9.0.
        ("v0.10.0", ["v0.9.0", "v0.10.0"], ["0.10.0", "0.10", "latest"]),
        ("v0.1.0", [], ["0.1.0", "0.1", "latest"]),
        # None of these is a release tag, so none of them can outrank one.
        (
            "v0.1.0",
            ["v0.1.0", "v1.0.0-rc.1", "nightly", "v9", "v2.0.0.1"],
            ["0.1.0", "0.1", "latest"],
        ),
    ],
)
def test_the_moving_tags_follow_the_highest_version(
    tag: str, existing: list[str], expected: list[str]
) -> None:
    result = image_tags(tag, "-", stdin="".join(f"{name}\n" for name in existing))
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"{IMAGE}:{name}" for name in expected]


def test_one_argument_still_gives_all_three_names() -> None:
    result = image_tags("v0.1.1")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"{IMAGE}:{n}" for n in ("0.1.1", "0.1", "latest")]


@pytest.mark.parametrize("second", ["v0.1.0", "--", "", "- "])
def test_a_second_argument_other_than_a_dash_is_refused(second: str) -> None:
    result = image_tags("v0.1.0", second, stdin="v0.1.0\n")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "usage" in result.stderr


def test_the_tag_script_still_refuses_a_bad_tag_when_it_reads_the_list() -> None:
    result = image_tags("v0.1.0-rc.1", "-", stdin="v0.1.0\n")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "is not a vX.Y.Z release tag" in result.stderr


def test_the_publish_job_reads_every_tag() -> None:
    job = jobs()["image-publish"]
    checkout = step_uses(job, "actions/checkout")
    assert len(checkout) == 1
    # A default checkout holds one tag, so the policy would see no other version.
    assert checkout[0]["with"]["fetch-depth"] == 0
    step = next(s for s in job["steps"] if s.get("id") == "tags")
    lines = [" ".join(line.split()) for line in str(step["run"]).splitlines()]
    assert lines[0] == "set -euo pipefail"
    assert any('git tag --list | scripts/image-tags.sh "$TAG" -' in line for line in lines)


def test_the_publish_job_runs_one_at_a_time_across_tags() -> None:
    job = jobs()["image-publish"]
    assert job["concurrency"] == {
        "group": "release-image-publish",
        "queue": "max",
        "cancel-in-progress": False,
    }
    assert "${{" not in job["concurrency"]["group"]


def test_latest_comes_only_from_the_tag_script_and_only_on_a_stable_tag() -> None:
    # `latest` is published, on stable vX.Y.Z releases only. The workflow never spells a moving
    # tag itself: the one build that pushes takes its tags from the tag script's output.
    found = jobs()
    assert ":latest" not in RELEASE.read_text(encoding="utf-8")
    for name, job in found.items():
        assert not step_uses(job, "docker/metadata-action"), name
    pushing = [
        (name, step)
        for name, job in found.items()
        for step in step_uses(job, "docker/build-push-action")
        if step["with"]["push"] is not False
    ]
    assert [name for name, _ in pushing] == ["image-publish"]
    # 06-01 changed this on purpose: the one pushing build takes only the exact version, and the
    # other names move afterwards, from the same digest, in the step that checks it.
    assert pushing[0][1]["with"]["tags"] == "${{ steps.tags.outputs.image }}"
    script = TAG_SCRIPT.read_text(encoding="utf-8")
    assert script.count("latest") == 1
    for tag in ["v0.1.0", "v2.10.3"]:
        assert image_tags(tag).stdout.splitlines()[-1] == f"{IMAGE}:latest"
    for tag in NOT_RELEASE_TAGS:
        assert "latest" not in image_tags(tag).stdout, tag


# image-publish: the exact version first, checked as published, then the other names (D-13, D-35)

PUBLISH_IMAGE = "ghcr.io/patrickclery/plyrix"
INDEX_DIGEST = "sha256:" + "a" * 64
AMD64_DIGEST = "sha256:" + "1" * 64
ARM64_DIGEST = "sha256:" + "2" * 64
ATTESTATION_DIGEST = "sha256:" + "3" * 64
STUB_DOCKER = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$STUB_LOG"
if [[ "$1 $2 $3" == "buildx imagetools inspect" ]]; then
  if [[ "$4" == *@* ]]; then
    cat "$STUB_INDEX"
  else
    printf '{"digest": "%s"}\\n' "$STUB_NAME_DIGEST"
  fi
  exit 0
fi
if [[ "$1 $2 $3" == "buildx imagetools create" ]]; then
  exit 0
fi
echo "stub docker: unexpected call: $*" >&2
exit 99
"""


def publish_steps() -> list[dict[str, Any]]:
    steps = jobs()["image-publish"]["steps"]
    assert isinstance(steps, list)
    return steps


def publish_step(name: str) -> dict[str, Any]:
    found = [s for s in publish_steps() if s.get("name") == name]
    assert len(found) == 1, name
    return found[0]


def manifest_index(*entries: tuple[str, str, str]) -> str:
    """An image index as `imagetools inspect` prints it: (os, architecture, digest) per entry."""
    return json.dumps(
        {
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "digest": INDEX_DIGEST,
            "size": 1,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": digest,
                    "size": 1,
                    "platform": {"os": os_name, "architecture": arch},
                }
                for os_name, arch, digest in entries
            ],
        }
    )


class StepRun:
    """Run one workflow step's own `run` text under bash, with a stub docker first on PATH."""

    def __init__(self, tmp_path: Path, step: dict[str, Any], values: dict[str, str]) -> None:
        self.tmp = tmp_path
        self.output = tmp_path / "github-output"
        self.output.write_text("", encoding="utf-8")
        self.log = tmp_path / "docker.log"
        self.log.write_text("", encoding="utf-8")
        bindir = tmp_path / "bin"
        bindir.mkdir()
        docker = bindir / "docker"
        docker.write_text(STUB_DOCKER, encoding="utf-8")
        docker.chmod(0o755)
        # An expression in `env` is the one place the workflow takes a value from another step;
        # the test supplies that value under the same name.
        assert set(step["env"]) == set(values) | {
            k for k, v in step["env"].items() if "${{" not in str(v)
        }
        env = {k: str(v) for k, v in step["env"].items() if "${{" not in str(v)}
        self.env = {
            **os.environ,
            **env,
            **values,
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(self.output),
            "STUB_LOG": str(self.log),
        }
        self.run_text = str(step["run"])

    def go(self, index: str = "", name_digest: str = "") -> subprocess.CompletedProcess[str]:
        index_file = self.tmp / "index.json"
        index_file.write_text(index, encoding="utf-8")
        self.env["STUB_INDEX"] = str(index_file)
        self.env["STUB_NAME_DIGEST"] = name_digest
        return subprocess.run(
            ["bash", "-c", self.run_text],
            env=self.env,
            cwd=self.tmp,
            capture_output=True,
            text=True,
            check=False,
        )

    def outputs(self) -> str:
        return self.output.read_text(encoding="utf-8")

    def docker_calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()


def test_the_first_push_is_the_exact_version_only() -> None:
    job = jobs()["image-publish"]
    build = step_uses(job, "docker/build-push-action")
    assert len(build) == 1
    assert build[0]["id"] == "build"
    assert build[0]["with"]["tags"] == "${{ steps.tags.outputs.image }}"
    assert "steps.tags.outputs.tags" not in RELEASE.read_text(encoding="utf-8")


def test_the_tags_step_gives_the_exact_version_first_and_the_rest_as_moving(
    tmp_path: Path,
) -> None:
    step = next(s for s in publish_steps() if s.get("id") == "tags")
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(TAG_SCRIPT, repo / "scripts" / "image-tags.sh")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, check=True)
    for name in ("v0.1.0", "v0.1.1", "v0.2.0"):
        subprocess.run([*git, "tag", name], cwd=repo, check=True)

    def outputs_for(tag: str) -> str:
        output = tmp_path / f"out-{tag}"
        output.write_text("", encoding="utf-8")
        result = subprocess.run(
            ["bash", "-c", str(step["run"])],
            cwd=repo,
            env={**os.environ, "TAG": tag, "GITHUB_OUTPUT": str(output)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return output.read_text(encoding="utf-8")

    assert outputs_for("v0.2.0").splitlines() == [
        "version=0.2.0",
        f"image={PUBLISH_IMAGE}:0.2.0",
        "moving<<MOVING",
        f"{PUBLISH_IMAGE}:0.2",
        f"{PUBLISH_IMAGE}:latest",
        "MOVING",
    ]
    assert outputs_for("v0.1.0").splitlines() == [
        "version=0.1.0",
        f"image={PUBLISH_IMAGE}:0.1.0",
        "moving<<MOVING",
        "MOVING",
    ]


def test_the_digest_step_picks_one_image_per_architecture(tmp_path: Path) -> None:
    step = publish_step("Per-architecture digests")
    assert step["id"] == "digests"
    run = StepRun(tmp_path, step, {"DIGEST": INDEX_DIGEST})
    index = manifest_index(
        ("linux", "amd64", AMD64_DIGEST),
        ("linux", "arm64", ARM64_DIGEST),
        ("unknown", "unknown", ATTESTATION_DIGEST),
        ("unknown", "unknown", "sha256:" + "4" * 64),
    )
    result = run.go(index=index)
    assert result.returncode == 0, result.stderr
    assert run.outputs().splitlines() == [f"amd64={AMD64_DIGEST}", f"arm64={ARM64_DIGEST}"]
    assert run.docker_calls() == [
        f"buildx imagetools inspect {PUBLISH_IMAGE}@{INDEX_DIGEST} --format {{{{json .Manifest}}}}"
    ]


@pytest.mark.parametrize(
    "entries",
    [
        [("linux", "amd64", AMD64_DIGEST), ("unknown", "unknown", ATTESTATION_DIGEST)],
        [("linux", "amd64", AMD64_DIGEST), ("linux", "amd64", "sha256:" + "5" * 64)]
        + [("linux", "arm64", ARM64_DIGEST)],
        [("linux", "arm64", ARM64_DIGEST)],
        [],
    ],
    ids=["no-arm64", "two-amd64", "no-amd64", "empty"],
)
def test_the_digest_step_fails_without_both_architectures(
    tmp_path: Path, entries: list[tuple[str, str, str]]
) -> None:
    run = StepRun(tmp_path, publish_step("Per-architecture digests"), {"DIGEST": INDEX_DIGEST})
    result = run.go(index=manifest_index(*entries))
    assert result.returncode != 0
    assert run.outputs() == ""


def test_the_published_digests_are_gated_and_scanned_before_the_names_move() -> None:
    job = jobs()["image-publish"]
    steps = publish_steps()

    def position(predicate: Any) -> list[int]:
        return [i for i, step in enumerate(steps) if predicate(step)]

    builds = position(lambda s: str(s.get("uses", "")).startswith("docker/build-push-action@"))
    digests = position(lambda s: s.get("id") == "digests")
    gates = position(lambda s: "tests/gates/test_image.py" in str(s.get("run", "")))
    scans = position(lambda s: str(s.get("uses", "")).startswith("anchore/scan-action@"))
    moves = position(lambda s: s.get("name") == "Move the other tags")
    assert len(builds) == len(digests) == len(moves) == 1
    assert len(gates) == len(scans) == 2
    assert builds[0] < digests[0] < min(gates) < max(gates) < min(scans) < max(scans) < moves[0]
    assert moves[0] == len(steps) - 1

    gate = "uv run pytest tests/gates/test_image.py -m docker_image"
    amd64, arm64 = (steps[i] for i in gates)
    assert " ".join(str(amd64["run"]).split()) == gate
    assert " ".join(str(arm64["run"]).split()) == gate
    assert amd64["env"] == {
        "PLYRIX_DOCKER_GATE": "1",
        "PLYRIX_GATE_IMAGE": f"{PUBLISH_IMAGE}@${{{{ steps.digests.outputs.amd64 }}}}",
    }
    assert arm64["env"] == {
        "PLYRIX_DOCKER_GATE": "1",
        "PLYRIX_GATE_IMAGE": f"{PUBLISH_IMAGE}@${{{{ steps.digests.outputs.arm64 }}}}",
        "DOCKER_DEFAULT_PLATFORM": "linux/arm64",
    }
    first, second = (steps[i] for i in scans)
    assert first["with"]["image"] == f"{PUBLISH_IMAGE}@${{{{ steps.digests.outputs.amd64 }}}}"
    assert second["with"]["image"] == f"{PUBLISH_IMAGE}@${{{{ steps.digests.outputs.arm64 }}}}"
    for step in [amd64, arm64, first, second]:
        assert "if" not in step, step
        assert "continue-on-error" not in step, step
    for scan in (first, second):
        assert scan["with"]["fail-build"] is True
        assert scan["with"]["severity-cutoff"] == "high"
        assert scan["with"]["only-fixed"] is True
    for setup in step_uses(job, "astral-sh/setup-uv"):
        assert setup["with"]["enable-cache"] is False
    assert "uv sync --locked" in runs(job)
    assert "if" not in job
    assert "continue-on-error" not in job


def test_the_move_step_tags_the_same_digest(tmp_path: Path) -> None:
    step = publish_step("Move the other tags")
    names = [f"{PUBLISH_IMAGE}:0.2", f"{PUBLISH_IMAGE}:latest"]
    values = {"DIGEST": INDEX_DIGEST, "MOVING": "\n".join(names) + "\n"}
    run = StepRun(tmp_path, step, values)
    result = run.go(name_digest=INDEX_DIGEST)
    assert result.returncode == 0, result.stderr
    expected: list[str] = []
    for name in names:
        expected.append(f"buildx imagetools create --tag {name} {PUBLISH_IMAGE}@{INDEX_DIGEST}")
        expected.append(f"buildx imagetools inspect {name} --format {{{{json .Manifest}}}}")
    assert run.docker_calls() == expected


def test_the_move_step_fails_when_a_name_points_at_another_digest(tmp_path: Path) -> None:
    values = {"DIGEST": INDEX_DIGEST, "MOVING": f"{PUBLISH_IMAGE}:0.2\n"}
    run = StepRun(tmp_path, publish_step("Move the other tags"), values)
    result = run.go(name_digest="sha256:" + "9" * 64)
    assert result.returncode != 0


@pytest.mark.parametrize("moving", ["", "\n", "\n\n"])
def test_the_move_step_with_no_names_makes_no_docker_call(tmp_path: Path, moving: str) -> None:
    run = StepRun(
        tmp_path, publish_step("Move the other tags"), {"DIGEST": INDEX_DIGEST, "MOVING": moving}
    )
    result = run.go()
    assert result.returncode == 0, result.stderr
    assert run.docker_calls() == []


def test_nothing_publishes_lrclib_npm_or_cargo() -> None:
    text = RELEASE.read_text(encoding="utf-8").lower()
    assert "lrclib" not in text
    assert "npm publish" not in text
    assert "cargo publish" not in text
    assert "release-please" not in text


def test_the_github_release_uses_the_tag_message_as_notes() -> None:
    job = jobs()["github-release"]
    commands = runs(job)
    # 06-01 (D-05, D-23): the notes come from the tag, and the Release is created as a draft.
    assert 'gh release create "$TAG" dist/* --draft --verify-tag --notes-from-tag' in commands
    step = next(s for s in job["steps"] if "gh release create" in str(s.get("run", "")))
    assert step["name"] == "Draft the GitHub Release"
    assert set(step["env"]) >= {"TAG", "GH_TOKEN"}


def test_the_github_release_job_has_the_tag_to_read_its_notes_from() -> None:
    # v0.1.0's run failed here: without a clone, gh has no tag to read the notes from.
    steps = jobs()["github-release"]["steps"]
    uses = [str(s.get("uses", "")).split("@")[0] for s in steps]
    assert uses.index("actions/checkout") < uses.index("actions/download-artifact")
    assert steps[uses.index("actions/checkout")]["with"]["fetch-depth"] == 0


def test_the_github_release_is_left_as_a_draft() -> None:
    # A draft is seen only by people with write access; publishing it is the maintainer's own last
    # step (RELEASING.md), after the image is public and the checks without a login passed.
    found = jobs()
    creating = [
        (name, command)
        for name, job in found.items()
        for command in runs(job)
        if "gh release create" in command
    ]
    assert [name for name, _ in creating] == ["github-release"]
    assert " --draft " in creating[0][1]
    text = " ".join(RELEASE.read_text(encoding="utf-8").split())
    for forbidden in ["gh release edit", "--draft=false", "draft: false", "action-gh-release"]:
        assert forbidden not in text, forbidden


def test_the_versions_agree() -> None:
    assert plyrix.__version__ == pyproject_version()
    lines = [
        line
        for line in COMPOSE.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    tags = [m.group(1) for line in lines for m in re.finditer(rf"{re.escape(IMAGE)}:(\S+)", line)]
    assert tags == [pyproject_version()]


def test_releasing_documents_the_hand_procedure() -> None:
    text = " ".join(RELEASING.read_text(encoding="utf-8").split())
    for phrase in [
        "uv version --bump",
        "uv lock",
        "chore(release): vX.Y.Z",
        "scripts/publish-check.sh --release vX.Y.Z",
        "src/plyrix/__init__.py",
        "compose.yaml",
        "the Quickstart's two raw URLs in README",
        "v0.1.0",
        "release-please",
        "pypi",
    ]:
        assert phrase in text, phrase
    assert "RELEASING.md" in (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")


def test_releasing_states_the_image_tag_policy_and_dry_run() -> None:
    text = " ".join(RELEASING.read_text(encoding="utf-8").split())
    assert "never `latest`" not in text
    assert "`latest` goes on stable tags only" in text
    assert "Only a stable `vX.Y.Z` tag is released by this workflow" in text
    assert "pre-release tag gets" not in text
    assert "gh workflow run release.yml --ref main" in text
    assert "imagetools inspect" in text


def releasing_text() -> str:
    return " ".join(RELEASING.read_text(encoding="utf-8").split())


def test_releasing_covers_a_first_release() -> None:
    text = releasing_text()
    assert "pending trusted publisher" in text
    for value in [
        "project `plyrix`",
        "owner `patrickclery`",
        "repository `plyrix`",
        "workflow `release.yml`",
        "environment `pypi`",
    ]:
        assert value in text, value
    # A missing package and a private one both answer an anonymous pull with 403, so the package's
    # visibility is read with the signed-in API first.
    assert "gh api users/patrickclery/packages/container/plyrix --jq .visibility" in text
    assert "both answer 403" in text
    assert "DOCKER_CONFIG" in text
    assert "docker pull --platform linux/amd64 ghcr.io/patrickclery/plyrix:X.Y.Z" in text
    assert "docker pull --platform linux/arm64 ghcr.io/patrickclery/plyrix:X.Y.Z" in text
    assert "git worktree add --detach ../plyrix-release COMMIT" in text
    assert "tag of one release at a time" in text
    assert "image publishes queue one at a time" in text.lower()
    assert "still counts as an existing version" in text


def test_releasing_publishes_the_draft_by_hand_last() -> None:
    text = releasing_text()
    assert text.count("--draft=false") == 1
    publish = text.index("--draft=false")
    assert text.index("--jq .visibility") < publish
    assert text.index("docker pull --platform linux/arm64") < publish
    assert text.index("DOCKER_CONFIG") < publish
    assert "as the last step" in text
    assert "leaves a draft GitHub Release" in text
    assert "--latest=false" in text


def test_releasing_says_how_to_fix_a_failed_release() -> None:
    assert "\n## If a release fails\n" in RELEASING.read_text(encoding="utf-8")
    text = releasing_text()
    assert "next patch" in text
    assert "A version is never reused" in text
    assert "a pushed tag is never moved or deleted" in text
    assert "gh release delete vX.Y.Z" in text


def test_releasing_says_the_candidate_is_a_commit() -> None:
    text = releasing_text()
    assert "The release candidate is a commit on `main`, never a tag" in text
    assert "No rc tag is made or pushed" in text
    assert "anchore/grype:v0.122.1" not in text
    assert "anchore/grype:v0.118.0" in text
    assert "-c /grype.yaml" in text


# publish-check.sh --release, on a clone of this repo


def uv_env(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}}


class Clone:
    def __init__(self, path: Path, env: dict[str, str]) -> None:
        self.path = path
        self.env = env

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            args, cwd=self.path, env=self.env, capture_output=True, text=True, check=False
        )

    def git(self, *args: str) -> str:
        result = self.run("git", *args)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def release(self, tag: str) -> subprocess.CompletedProcess[str]:
        return self.run("scripts/publish-check.sh", "--release", tag)


def working_files() -> list[str]:
    """Tracked files and new unignored ones, as the working tree holds them now."""
    listing = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    names = [os.fsdecode(name) for name in listing.split(b"\0") if name]
    return [name for name in names if (ROOT / name).is_file()]


def clone_for_release_proofs(source: Path, path: Path, bare: Path, env: dict[str, str]) -> None:
    """Clone source with no tag and an `origin` that holds none.

    A release is checked in a checkout that already holds the release tag, and a plain clone would
    copy that tag and point `origin` at the checkout, so every proof that makes the same tag
    would fail with "already exists" or "already on origin" (found by the 06-05 rehearsal).
    """
    subprocess.run(
        ["git", "clone", "-q", "--no-hardlinks", "--no-tags", str(source), str(path)],
        env=env,
        check=True,
    )
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(path), "remote", "set-url", "origin", str(bare)], env=env, check=True
    )


@pytest.fixture(scope="module")
def clone(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Clone]:
    if shutil.which("gitleaks") is None:
        reason = "gitleaks is not on PATH, so the release gate cannot be proved here"
        if os.environ.get("CI") or os.environ.get("PLYRIX_REQUIRE_GITLEAKS"):
            pytest.fail(reason)
        pytest.skip(reason)
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    # publish-check's full gate runs this file among its fast tests, inside the clone's own gate.
    if os.environ.get(NESTED):
        pytest.skip("already inside a release-gate proof")
    base = tmp_path_factory.mktemp("release")
    deny_list = base / "deny-list.toml"
    deny_list.write_text(CLONE_DENY_LIST, encoding="utf-8")
    path = base / "clone"
    env = uv_env({**base_env(), "PLYRIX_DENY_LIST": str(deny_list), NESTED: "1"})
    clone_for_release_proofs(ROOT, path, base / "origin.git", env)
    repo = Clone(path, env)
    # The working tree as it is now, so the proofs run on what is about to be committed.
    for name in working_files():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    repo.git("add", "-A")
    if repo.run("git", "diff", "--cached", "--quiet").returncode != 0:
        repo.git("commit", "-q", "--no-verify", "-m", "overlay the release files")
    yield repo


def test_a_release_checkouts_tag_reaches_neither_the_clone_nor_its_origin(
    tmp_path: Path,
) -> None:
    env = base_env()
    source = tmp_path / "source"
    subprocess.run(["git", "init", "-q", str(source)], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(source), "commit", "-q", "--allow-empty", "-m", "first"],
        env=env,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(source), "tag", "-a", "v0.1.0", "-m", "notes"], env=env, check=True
    )
    clone_for_release_proofs(source, tmp_path / "clone", tmp_path / "origin.git", env)

    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(tmp_path / "clone"), *args],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    assert git("tag", "-l") == ""
    assert git("ls-remote", "--tags", "origin") == ""
    assert git("remote", "get-url", "origin") == str(tmp_path / "origin.git")


@pytest.fixture
def tags(clone: Clone) -> Iterator[None]:
    yield
    for tag in clone.git("tag", "-l").split():
        clone.git("tag", "-d", tag)


def test_release_mode_refuses_a_lightweight_tag(clone: Clone, tags: None) -> None:
    version = pyproject_version()
    clone.git("tag", f"v{version}")
    result = clone.release(f"v{version}")
    assert result.returncode == 1
    assert "not an annotated tag" in result.stderr


def test_release_mode_refuses_a_tag_not_at_head(clone: Clone, tags: None) -> None:
    version = pyproject_version()
    clone.git("tag", "-a", f"v{version}", "-m", "clean notes", "HEAD")
    clone.git("commit", "--allow-empty", "-q", "-m", "after the tag")
    result = clone.release(f"v{version}")
    assert result.returncode == 1
    assert "does not point at HEAD" in result.stderr


def test_release_mode_refuses_a_version_that_differs(clone: Clone, tags: None) -> None:
    clone.git("tag", "-a", "v9.9.9", "-m", "clean notes")
    result = clone.release("v9.9.9")
    assert result.returncode == 1
    assert "pyproject.toml" in result.stderr


def test_release_mode_refuses_notes_that_break_the_public_text_rules(
    clone: Clone, tags: None
) -> None:
    version = pyproject_version()
    clone.git("tag", "-a", f"v{version}", "-m", "Matches 42.4% more tracks.")
    result = clone.release(f"v{version}")
    assert result.returncode == 1
    assert "release notes" in result.stderr
    assert "42.4%" in result.stdout


def test_release_mode_refuses_a_malformed_tag(clone: Clone, tags: None) -> None:
    clone.git("tag", "-a", "release-1", "-m", "clean notes")
    result = clone.release("release-1")
    assert result.returncode == 1
    assert "vX.Y.Z" in result.stderr


def test_release_mode_refuses_a_tag_already_on_origin(
    clone: Clone, tags: None, tmp_path: Path
) -> None:
    version = pyproject_version()
    clone.git("tag", "-a", f"v{version}", "-m", "clean notes")
    bare = tmp_path / "origin.git"
    clone.git("init", "-q", "--bare", str(bare))
    clone.git(
        "-C",
        str(bare),
        "fetch",
        "-q",
        str(clone.path),
        f"refs/tags/v{version}:refs/tags/v{version}",
    )
    original = clone.git("remote", "get-url", "origin")
    clone.git("remote", "set-url", "origin", str(bare))
    try:
        result = clone.release(f"v{version}")
    finally:
        clone.git("remote", "set-url", "origin", original)
    assert result.returncode == 1
    assert "already on origin" in result.stderr


def test_release_mode_refuses_without_an_origin(clone: Clone, tags: None) -> None:
    version = pyproject_version()
    clone.git("tag", "-a", f"v{version}", "-m", "clean notes")
    original = clone.git("remote", "get-url", "origin")
    clone.git("remote", "remove", "origin")
    try:
        result = clone.release(f"v{version}")
    finally:
        clone.git("remote", "add", "origin", original)
    assert result.returncode == 1
    assert "no origin remote" in result.stderr


def test_release_mode_passes_a_correct_annotated_tag(clone: Clone, tags: None) -> None:
    version = pyproject_version()
    clone.git("tag", "-a", f"v{version}", "-m", "clean notes")
    result = clone.release(f"v{version}")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "publish-check: release tag ok" in result.stdout
    assert "publish-check: versions agree ok" in result.stdout
    assert "publish-check: lock ok" in result.stdout
    assert f"publish-check: {clone.git('rev-parse', 'HEAD')} ok" in result.stdout


def test_the_clone_is_left_without_a_venv_in_the_tree(clone: Clone) -> None:
    assert os.path.isdir(clone.path / ".git")
    assert clone.git("status", "--porcelain") == ""


def test_compose_runs_the_release_image_and_builds_only_lrclib(tmp_path: Path) -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is not on PATH")
    env = {
        **os.environ,
        "LRCLIB_DATA": str(tmp_path / "lrclib"),
        "MUSIC_ROOT": str(tmp_path / "music"),
        "STATE_DIR": str(tmp_path / "state"),
    }
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(COMPOSE),
            "--profile",
            "tools",
            "config",
            "--format",
            "json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    services = yaml.safe_load(proc.stdout)["services"]
    for name in ("lrclib-setup", "plyrix-watch", "plyrix-cron", "plyrix"):
        assert services[name]["image"] == f"{IMAGE}:{pyproject_version()}", name
        assert "build" not in services[name], name
        assert services[name]["pull_policy"] == "missing", name
    # D-19: LRCLIB is still built from the pinned upstream commit.
    lrclib = services["lrclib"]
    assert lrclib["build"]["context"].startswith("https://github.com/tranxuanthang/lrclib.git#")
    assert lrclib["pull_policy"] == "build"

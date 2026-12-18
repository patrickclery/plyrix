"""Hold every GitHub Actions workflow to the pinning, permission and trigger rules (D-16).

Each rule is a function over a workflow's raw text or parsed YAML, so the planted-text controls
below run the same code the real files do.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]  # PyYAML ships no stubs

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"
PYTHONS = ["3.12", "3.13", "3.14", "3.15"]

USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<ref>\S+)(?P<rest>.*)$")
PINNED = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$")
VERSION_COMMENT = re.compile(r"^\s+#\s*v\d+\.\d+\.\d+\s*$")
EXPRESSION = re.compile(r"\$\{\{")
# Status functions that let a job start after a need failed or was skipped.
OVERRIDES = ("always()", "failure()", "cancelled()")
PUSH_ONLY = "github.event_name == 'push'"
PUBLISH_COMMANDS = (
    "gh release create",
    "docker push",
    "docker buildx imagetools create",
    "twine upload",
    "uv publish",
)
# The whole line, so `echo`, `|| true` or a `-k` filter around the gate does not count as the gate.
GATE_SWITCH = "PLYRIX_DOCKER_GATE"
GATE_LINE = re.compile(
    rf"(?P<inline>{GATE_SWITCH}=1 )?uv run pytest tests/gates/test_image\.py -m docker_image"
)


def workflow_files() -> list[Path]:
    return sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])


def load(text: str) -> dict[Any, Any]:
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    return data


def triggers(workflow: dict[Any, Any]) -> Any:
    """PyYAML reads the bare key `on` as the boolean True, so look under both."""
    return workflow.get("on", workflow.get(True))


def trigger_names(workflow: dict[Any, Any]) -> set[str]:
    on = triggers(workflow)
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return set(on)
    assert isinstance(on, dict), on
    return set(on)


def unpinned_uses(text: str) -> list[str]:
    """Return each `uses:` line that isn't a full-SHA pin followed by a `# vX.Y.Z` comment."""
    problems = []
    for line in text.splitlines():
        match = USES.match(line)
        if match is None:
            continue
        ref = match.group("ref").strip("'\"")
        if ref.startswith("./"):
            continue
        if not PINNED.match(ref) or not VERSION_COMMENT.match(match.group("rest")):
            problems.append(line.strip())
    return problems


def permission_problems(workflow: dict[Any, Any]) -> list[str]:
    problems = []
    if "permissions" not in workflow:
        problems.append("no top-level permissions")
    else:
        top = workflow["permissions"]
        if top not in ({}, {"contents": "read"}):
            problems.append(f"top-level permissions grant {top!r}")
    for name, job in (workflow.get("jobs") or {}).items():
        perms = job.get("permissions")
        if perms in ("write-all", "read-all") or (isinstance(perms, str)):
            problems.append(f"job {name} grants {perms!r}")
    if "pull_request_target" in trigger_names(workflow):
        problems.append("triggers on pull_request_target")
    return problems


def steps(workflow: dict[Any, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [
        (name, step)
        for name, job in (workflow.get("jobs") or {}).items()
        for step in job.get("steps") or []
    ]


def checkout_problems(workflow: dict[Any, Any]) -> list[str]:
    problems = []
    for name, step in steps(workflow):
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            if (step.get("with") or {}).get("persist-credentials") is not False:
                problems.append(f"job {name}: checkout keeps credentials")
    return problems


def expression_in_run(workflow: dict[Any, Any]) -> list[str]:
    return [
        f"job {name}: {step.get('name', step['run'][:40])}"
        for name, step in steps(workflow)
        if "run" in step and EXPRESSION.search(str(step["run"]))
    ]


def run_texts(job: dict[str, Any]) -> list[str]:
    return [str(step["run"]) for step in job.get("steps") or [] if "run" in step]


def is_publishing(job: dict[str, Any]) -> bool:
    for step in job.get("steps") or []:
        uses = str(step.get("uses", ""))
        if uses.startswith("pypa/gh-action-pypi-publish@"):
            return True
        # Only an absent or false `push` cannot push; an expression is decided at run time.
        pushes = (step.get("with") or {}).get("push", False) is not False
        if uses.startswith("docker/build-push-action@") and pushes:
            return True
    texts = [" ".join(text.split()) for text in run_texts(job)]
    return any(command in text for text in texts for command in PUBLISH_COMMANDS)


def continues_on_error(item: dict[str, Any]) -> bool:
    return item.get("continue-on-error", False) is not False


def always_runs_and_fails(step: dict[str, Any]) -> bool:
    """No `if` can skip the step and its failure fails the job."""
    return "if" not in step and not continues_on_error(step)


def gate_lines(step: dict[str, Any]) -> list[re.Match[str]]:
    lines = [" ".join(line.split()) for line in str(step.get("run", "")).splitlines()]
    return [match for line in lines if (match := GATE_LINE.fullmatch(line)) is not None]


def gate_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in job.get("steps") or [] if gate_lines(step)]


def gate_is_on(job: dict[str, Any], step: dict[str, Any]) -> bool:
    """tests/gates/test_image.py skips every test unless the switch is 1, and a skip exits 0."""
    env = {**(job.get("env") or {}), **(step.get("env") or {})}
    on = str(env.get(GATE_SWITCH, "")) == "1"
    return all(on or line["inline"] for line in gate_lines(step))


def scan_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        step
        for step in job.get("steps") or []
        if str(step.get("uses", "")).startswith("anchore/scan-action@")
    ]


def is_check(job: dict[str, Any]) -> bool:
    """A job that runs the image gate and a grype scan, fails when either fails, and cannot push.

    Every gate and scan step in the job has to hold, so one skipped architecture is not a check,
    and every gate step has to switch the gate on, or it skips its tests and passes.
    """
    gates = gate_steps(job)
    scans = scan_steps(job)
    return (
        bool(gates)
        and bool(scans)
        and all(always_runs_and_fails(step) for step in [*gates, *scans])
        and all(gate_is_on(job, step) for step in gates)
        and all((step.get("with") or {}).get("fail-build") is True for step in scans)
        and not continues_on_error(job)
        and not is_publishing(job)
    )


def needs_of(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def ancestors(found: dict[str, dict[str, Any]], name: str) -> set[str]:
    """Every job that must finish before `name` can start, following `needs` transitively."""
    result: set[str] = set()
    for parent in needs_of(found[name]):
        result |= {parent} | ancestors(found, parent)
    return result


def overrides(job: dict[str, Any]) -> bool:
    return any(word in str(job.get("if", "")) for word in OVERRIDES)


def push_only(job: dict[str, Any]) -> bool:
    """The job's `if` cannot hold on any event but a push: the push test, alone or and-ed."""
    condition = " ".join(str(job.get("if", "")).split())
    if condition.startswith("${{") and condition.endswith("}}"):
        condition = condition[3:-2]
    if "||" in condition:
        return False
    return PUSH_ONLY in [part.strip() for part in condition.split("&&")]


def publish_problems(workflow: dict[Any, Any]) -> list[str]:
    """No publishing job may run unless an image check passed before it, whatever the trigger.

    A skipped or failed job stops the jobs that need it only while none of them overrides that,
    so no job on the way to a publishing job may use a status function or continue on error.
    """
    found = workflow.get("jobs") or {}
    manual = trigger_names(workflow) - {"push"}
    problems = []
    for name, job in found.items():
        if not is_publishing(job):
            continue
        before = sorted(ancestors(found, name))
        chain = [name, *before]
        if not any(is_check(found[parent]) for parent in before):
            problems.append(f"job {name}: no image check among its needs")
        for link in chain:
            if overrides(found[link]):
                problems.append(f"job {name}: the if on {link} overrides a failed or skipped need")
        for link in before:
            if continues_on_error(found[link]):
                problems.append(f"job {name}: {link} continues on error, so its failure is lost")
        if manual and not any(push_only(found[link]) for link in chain):
            problems.append(f"job {name}: a {sorted(manual)} run can reach it")
    return problems


def test_there_is_a_ci_workflow() -> None:
    assert CI.is_file()
    assert CI in workflow_files()


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_every_action_is_pinned_by_full_sha(path: Path) -> None:
    assert unpinned_uses(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_permissions_are_read_only_at_the_top(path: Path) -> None:
    assert permission_problems(load(path.read_text(encoding="utf-8"))) == []


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_checkouts_drop_credentials(path: Path) -> None:
    assert checkout_problems(load(path.read_text(encoding="utf-8"))) == []


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_no_expression_inside_a_run_script(path: Path) -> None:
    assert expression_in_run(load(path.read_text(encoding="utf-8"))) == []


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_no_publish_job_runs_without_the_image_check(path: Path) -> None:
    assert publish_problems(load(path.read_text(encoding="utf-8"))) == []


def test_ci_runs_the_one_test_command_on_every_python() -> None:
    workflow = load(CI.read_text(encoding="utf-8"))
    assert {"push", "pull_request"} <= trigger_names(workflow)
    assert triggers(workflow)["push"]["branches"] == ["main"]
    job = workflow["jobs"]["test"]
    assert job["permissions"] == {"contents": "read"}
    assert job["strategy"]["fail-fast"] is False
    assert [str(v) for v in job["strategy"]["matrix"]["python-version"]] == PYTHONS
    runs = [str(step["run"]).strip() for step in job["steps"] if "run" in step]
    assert "uv sync --locked" in runs
    assert "uv run pytest" in runs
    assert runs.index("uv sync --locked") < runs.index("uv run pytest")


def test_ci_matches_owner_and_group_as_root() -> None:
    # A skip would let the step pass without proving anything, so the gate switch turns it into a
    # failure, and this pins the exact command and its place after the default suite.
    job = load(CI.read_text(encoding="utf-8"))["jobs"]["test"]
    runs = [str(step["run"]).strip() for step in job["steps"] if "run" in step]
    command = (
        "sudo env PLYRIX_ROOT_GATE=1 PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest "
        "-p no:cacheprovider -q tests/test_ownership.py -k as_root"
    )
    assert command in runs
    assert runs.index("uv run pytest") < runs.index(command)
    assert "${{" not in command


def test_ci_installs_a_checksummed_gitleaks() -> None:
    text = CI.read_text(encoding="utf-8")
    assert "gitleaks_8.30.1_linux_x64.tar.gz" in text
    assert "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb" in text
    assert "sha256sum -c" in text
    assert "ffmpeg" in text


# Controls: planted text each rule must refuse.

GOOD_USES = "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"


@pytest.mark.parametrize(
    "line",
    [
        "      - uses: actions/checkout@v4\n",
        "      - uses: actions/checkout@3d3c42e # v7.0.1\n",
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n",
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # main\n",
        "        uses: actions/checkout@main\n",
    ],
    ids=["tag", "short-sha", "no-comment", "branch-comment", "branch"],
)
def test_pin_rule_control(line: str) -> None:
    assert unpinned_uses(line) != []


def test_pin_rule_control_passes_a_pin() -> None:
    assert unpinned_uses(GOOD_USES) == []


@pytest.mark.parametrize(
    "text",
    [
        "on: push\njobs: {}\n",
        "on: push\npermissions: write-all\njobs: {}\n",
        "on: push\npermissions:\n  contents: write\njobs: {}\n",
        "on: push\npermissions: {}\njobs:\n  a:\n    permissions: write-all\n",
        "on: [pull_request_target]\npermissions: {}\njobs: {}\n",
    ],
    ids=["missing", "write-all", "contents-write", "job-write-all", "pr-target"],
)
def test_permission_rule_control(text: str) -> None:
    assert permission_problems(load(text)) != []


def test_permission_rule_control_passes_empty() -> None:
    assert permission_problems(load("on:\n  push:\npermissions: {}\njobs: {}\n")) == []


def test_checkout_rule_control() -> None:
    text = (
        "on: push\npermissions: {}\njobs:\n  a:\n    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
    )
    assert checkout_problems(load(text)) != []


def test_expression_rule_control() -> None:
    text = (
        "on: push\npermissions: {}\njobs:\n  a:\n    steps:\n      - run: echo ${{ github.ref }}\n"
    )
    assert expression_in_run(load(text)) != []


CHECK_JOB = """\
  check:
    steps:
      - run: PLYRIX_DOCKER_GATE=1 uv run pytest tests/gates/test_image.py -m docker_image
      - uses: anchore/scan-action@27805bf3b4e84b4a5c980df22ed233c00390a439 # v7.4.2
        with:
          fail-build: true
"""
PUSH_IMAGE = """\
    steps:
      - uses: docker/build-push-action@c3c9e263c25d99ce0380d002d59b67737d91b0dc # v7.4.0
        with:
          push: true
"""
GUARDED = "    if: github.event_name == 'push'\n"
BOTH_TRIGGERS = "  push:\n  workflow_dispatch:"


def planted(on: str, jobs: str) -> dict[Any, Any]:
    return load(f"on:\n{on}\npermissions: {{}}\njobs:\n{jobs}")


def test_publish_rule_control_refuses_an_image_publish_that_skips_the_check() -> None:
    jobs = CHECK_JOB + "  dist:\n    steps: []\n  publish:\n    needs: dist\n" + PUSH_IMAGE
    assert publish_problems(planted("  push:", jobs)) != []


def test_publish_rule_control_refuses_a_publish_that_runs_after_a_failure() -> None:
    jobs = CHECK_JOB + "  publish:\n    needs: check\n    if: always()\n" + PUSH_IMAGE
    assert any("overrides" in p for p in publish_problems(planted("  push:", jobs)))


def test_publish_rule_control_refuses_a_manual_run_that_can_publish() -> None:
    jobs = CHECK_JOB + "  publish:\n    needs: check\n" + PUSH_IMAGE
    assert any("can reach" in p for p in publish_problems(planted(BOTH_TRIGGERS, jobs)))


def test_publish_rule_control_refuses_a_check_that_also_pushes() -> None:
    both = CHECK_JOB + PUSH_IMAGE.split("steps:\n", 1)[1]
    jobs = both + "  publish:\n    needs: check\n" + PUSH_IMAGE
    assert any("no image check" in p for p in publish_problems(planted("  push:", jobs)))


def test_publish_rule_control_passes_a_good_graph() -> None:
    jobs = CHECK_JOB + "  publish:\n    needs: check\n" + GUARDED + PUSH_IMAGE
    assert publish_problems(planted(BOTH_TRIGGERS, jobs)) == []


def test_publish_rule_control_sees_the_condition_on_an_ancestor() -> None:
    jobs = (
        CHECK_JOB
        + "  first:\n    needs: check\n"
        + GUARDED
        + "    steps: []\n  publish:\n    needs: first\n"
        + PUSH_IMAGE
    )
    assert publish_problems(planted(BOTH_TRIGGERS, jobs)) == []


def test_publish_rule_control_refuses_an_always_job_after_the_guard() -> None:
    # On a manual run `gate` is skipped, `mid` runs anyway, and `publish` follows `mid`.
    jobs = (
        CHECK_JOB
        + "  gate:\n    needs: check\n"
        + GUARDED
        + "    steps: []\n  mid:\n    needs: gate\n    if: always()\n    steps: []\n"
        + "  publish:\n    needs: mid\n"
        + PUSH_IMAGE
    )
    problems = publish_problems(planted(BOTH_TRIGGERS, jobs))
    assert any("the if on mid overrides" in p for p in problems)


@pytest.mark.parametrize("word", ["always()", "'!cancelled()'", "failure()"])
def test_publish_rule_control_refuses_an_always_job_after_the_check(word: str) -> None:
    # `check` fails, `mid` runs anyway and succeeds, and `publish` follows `mid`.
    jobs = (
        CHECK_JOB
        + f"  mid:\n    needs: check\n    if: {word}\n    steps: []\n"
        + "  publish:\n    needs: mid\n"
        + GUARDED
        + PUSH_IMAGE
    )
    problems = publish_problems(planted(BOTH_TRIGGERS, jobs))
    assert any("the if on mid overrides" in p for p in problems)


def test_publish_rule_control_refuses_a_job_on_the_way_that_continues_on_error() -> None:
    jobs = (
        CHECK_JOB
        + "  mid:\n    needs: check\n    continue-on-error: true\n    steps: []\n"
        + "  publish:\n    needs: mid\n"
        + PUSH_IMAGE
    )
    assert any("mid continues on error" in p for p in publish_problems(planted("  push:", jobs)))


@pytest.mark.parametrize(
    "condition",
    [
        "github.event_name == 'push' || github.event_name == 'workflow_dispatch'",
        "github.event_name == 'push' || true",
        "${{ github.event_name == 'push' || github.event_name == 'workflow_dispatch' }}",
        "github.event_name != 'pull_request'",
        "\"!(github.event_name == 'push')\"",
        "contains('push workflow_dispatch', github.event_name)",
    ],
    ids=["or-dispatch", "or-true", "wrapped-or", "not-pr", "negated", "contains"],
)
def test_publish_rule_control_refuses_a_guard_widened_to_a_manual_run(condition: str) -> None:
    jobs = CHECK_JOB + f"  publish:\n    needs: check\n    if: {condition}\n" + PUSH_IMAGE
    assert any("can reach" in p for p in publish_problems(planted(BOTH_TRIGGERS, jobs)))


@pytest.mark.parametrize(
    "condition",
    [
        "github.event_name == 'push' && github.ref_type == 'tag'",
        "${{ github.event_name == 'push' }}",
    ],
    ids=["and-tag", "wrapped"],
)
def test_publish_rule_control_passes_a_guard_that_only_narrows(condition: str) -> None:
    jobs = CHECK_JOB + f"  publish:\n    needs: check\n    if: {condition}\n" + PUSH_IMAGE
    assert publish_problems(planted(BOTH_TRIGGERS, jobs)) == []


GATE_STEP = (
    "      - run: PLYRIX_DOCKER_GATE=1 uv run pytest tests/gates/test_image.py -m docker_image\n"
)
GATE_OFF = "      - run: uv run pytest tests/gates/test_image.py -m docker_image\n"
SCAN_OPTIONS = "        with:\n          fail-build: true\n"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("  check:\n", "  check:\n    continue-on-error: true\n"),
        (GATE_STEP, GATE_STEP + "        continue-on-error: true\n"),
        (GATE_STEP, GATE_STEP + "        if: false\n"),
        (SCAN_OPTIONS, "        continue-on-error: true\n" + SCAN_OPTIONS),
        (SCAN_OPTIONS, "        if: false\n" + SCAN_OPTIONS),
        ("fail-build: true", "fail-build: false"),
        ("uv run pytest tests", "echo tests"),
        ("-m docker_image\n", "-m docker_image || true\n"),
        ("-m docker_image\n", "-m docker_image -k nothing\n"),
        (GATE_STEP, GATE_OFF),
        (GATE_STEP, GATE_OFF + "        env:\n          PLYRIX_DOCKER_GATE: '0'\n"),
        (GATE_STEP, GATE_STEP.replace("=1 ", "=0 ")),
    ],
    ids=[
        "job-continues",
        "gate-continues",
        "gate-skipped",
        "scan-continues",
        "scan-skipped",
        "scan-does-not-fail",
        "gate-echoed",
        "gate-or-true",
        "gate-filtered",
        "gate-not-switched-on",
        "gate-switched-off-in-env",
        "gate-switched-off-inline",
    ],
)
def test_publish_rule_control_refuses_a_check_that_cannot_fail(old: str, new: str) -> None:
    assert CHECK_JOB.count(old) == 1
    jobs = CHECK_JOB.replace(old, new) + "  publish:\n    needs: check\n" + PUSH_IMAGE
    assert any("no image check" in p for p in publish_problems(planted("  push:", jobs)))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (GATE_STEP, GATE_OFF + "        env:\n          PLYRIX_DOCKER_GATE: '1'\n"),
        ("  check:\n", "  check:\n    env:\n      PLYRIX_DOCKER_GATE: 1\n"),
    ],
    ids=["step-env", "job-env"],
)
def test_publish_rule_control_passes_a_gate_switched_on_through_env(old: str, new: str) -> None:
    assert CHECK_JOB.count(old) == 1
    jobs = CHECK_JOB.replace(old, new).replace(GATE_STEP, GATE_OFF)
    jobs += "  publish:\n    needs: check\n" + PUSH_IMAGE
    assert publish_problems(planted("  push:", jobs)) == []


def test_publish_rule_control_wants_every_gate_and_scan_step_to_hold() -> None:
    # A second gate step that is switched off: one architecture would go unchecked.
    extra = GATE_STEP + "        if: false\n"
    jobs = CHECK_JOB + extra + "  publish:\n    needs: check\n" + PUSH_IMAGE
    assert any("no image check" in p for p in publish_problems(planted("  push:", jobs)))


@pytest.mark.parametrize(
    "steps_text",
    [
        "      - uses: docker/build-push-action@c3c9e263c25d99ce0380d002d59b67737d91b0dc # v7.4.0\n"
        "        with:\n          push: ${{ github.event_name == 'push' }}\n",
        "      - run: docker push ghcr.io/example/image:1\n",
        "      - run: docker buildx imagetools create --tag ghcr.io/example/image:2 x@sha256:0\n",
        "      - run: uvx twine upload dist/*\n",
        "      - run: uv publish\n",
        "      - run: |\n          set -euo pipefail\n          gh release create v1 dist/*\n",
    ],
    ids=[
        "push-expression",
        "docker-push",
        "imagetools-create",
        "twine-upload",
        "uv-publish",
        "gh-release",
    ],
)
def test_publish_rule_control_sees_every_way_to_publish(steps_text: str) -> None:
    jobs = "  publish:\n    steps:\n" + steps_text
    assert any("no image check" in p for p in publish_problems(planted("  push:", jobs)))


def test_publish_rule_control_does_not_call_a_build_that_cannot_push_a_publish() -> None:
    quiet = PUSH_IMAGE.replace("push: true", "push: false")
    assert publish_problems(planted("  push:", "  build:\n" + quiet)) == []
    assert (
        publish_problems(planted("  push:", "  build:\n" + quiet.split("        with:")[0])) == []
    )


# CI's other jobs, the scheduled audit and Dependabot (05-03)

AUDIT = WORKFLOWS / "audit.yml"
DEPENDABOT = ROOT / ".github" / "dependabot.yml"


def ci() -> dict[Any, Any]:
    return load(CI.read_text(encoding="utf-8"))


def runs_of(job: dict[str, Any]) -> list[str]:
    return [" ".join(str(step["run"]).split()) for step in job["steps"] if "run" in step]


def uses_of(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [step for step in job["steps"] if str(step.get("uses", "")).startswith(f"{action}@")]


def test_ci_has_four_read_only_jobs_with_timeouts() -> None:
    jobs = ci()["jobs"]
    assert set(jobs) == {"test", "lint", "scan", "image"}
    for name, job in jobs.items():
        assert job["permissions"] == {"contents": "read"}, name
        assert isinstance(job["timeout-minutes"], int), name


def test_the_lint_job_runs_every_static_gate() -> None:
    runs = runs_of(ci()["jobs"]["lint"])
    expected = [
        "uv sync --locked",
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run mypy src tests",
        "uv run lint-imports",
    ]
    assert [r for r in runs if r in expected] == expected


def test_the_scan_job_runs_both_scans_and_zizmor_with_default_rules() -> None:
    job = ci()["jobs"]["scan"]
    checkout = uses_of(job, "actions/checkout")
    assert checkout and checkout[0]["with"]["fetch-depth"] == 0
    runs = runs_of(job)
    assert "scripts/scan-private.sh tree" in runs
    assert "scripts/scan-private.sh history" in runs
    assert any("sha256sum -c" in r for r in runs)
    zizmor = [step for step in job["steps"] if "uvx zizmor==1.32.0" in str(step.get("run", ""))]
    assert len(zizmor) == 1
    assert ".github/workflows" in zizmor[0]["run"]
    assert "GH_TOKEN" in zizmor[0]["env"]
    # D-08: the private deny-list never reaches CI.
    text = CI.read_text(encoding="utf-8")
    assert "PLYRIX_DENY_LIST" not in text
    assert "deny-list" not in text


def test_the_image_job_builds_loads_gates_and_scans_without_pushing() -> None:
    job = ci()["jobs"]["image"]
    build = uses_of(job, "docker/build-push-action")
    assert len(build) == 1
    options = build[0]["with"]
    assert options["platforms"] == "linux/amd64"
    assert options["load"] is True
    assert options["push"] is False
    assert options["tags"] == "plyrix:local"
    assert options["provenance"] is False
    assert options["sbom"] is False
    runs = runs_of(job)
    assert "PLYRIX_DOCKER_GATE=1 uv run pytest tests/gates/test_image.py -m docker_image" in runs
    grype = uses_of(job, "anchore/scan-action")
    assert len(grype) == 1
    assert grype[0]["with"]["image"] == "plyrix:local"
    assert grype[0]["with"]["fail-build"] is True
    assert grype[0]["with"]["severity-cutoff"] == "high"
    assert grype[0]["with"]["only-fixed"] is True


def test_every_grype_ignore_is_one_cve_at_one_package_version() -> None:
    # A broad ignore would hollow out the image gate, so each one is pinned to the exact build.
    config = yaml.safe_load((ROOT / ".grype.yaml").read_text(encoding="utf-8"))
    assert set(config) == {"ignore"}
    for rule in config["ignore"]:
        assert re.fullmatch(r"(CVE|GO)-\d{4}-\d+", rule["vulnerability"]), rule
        assert set(rule) == {"vulnerability", "package"}, rule
        assert set(rule["package"]) == {"name", "version"}, rule
        assert rule["package"]["name"] and str(rule["package"]["version"]), rule


def test_ci_never_logs_in_or_pushes() -> None:
    workflow = ci()
    for name, step in steps(workflow):
        assert not str(step.get("uses", "")).startswith("docker/login-action@"), name
        assert (step.get("with") or {}).get("push") is not True, name


def test_the_audit_runs_on_a_schedule_with_hashes() -> None:
    workflow = load(AUDIT.read_text(encoding="utf-8"))
    assert trigger_names(workflow) == {"schedule", "workflow_dispatch"}
    assert triggers(workflow)["schedule"][0]["cron"]
    runs = [r for job in workflow["jobs"].values() for r in runs_of(job)]
    assert any("uv export --locked --no-dev --no-emit-project" in r for r in runs)
    audit = [r for r in runs if "uvx pip-audit==2.10.1" in r]
    assert audit and "--require-hashes" in audit[0]


def test_dependabot_covers_uv_docker_and_actions_weekly() -> None:
    data = load(DEPENDABOT.read_text(encoding="utf-8"))
    assert data["version"] == 2
    root = {u["package-ecosystem"]: u for u in data["updates"] if u["directory"] == "/"}
    assert {"uv", "docker", "github-actions"} <= set(root)
    for update in data["updates"]:
        assert update["schedule"]["interval"] == "weekly"


# The project site's workflow (05-05, D-22)

PAGES = WORKFLOWS / "pages.yml"
PAGES_PATHS = ["site/**", "README.md", "assets/brand/**", ".github/workflows/pages.yml"]


def test_pages_builds_on_relevant_pushes_and_prs_and_by_hand() -> None:
    workflow = load(PAGES.read_text(encoding="utf-8"))
    on = triggers(workflow)
    assert set(on) == {"push", "pull_request", "workflow_dispatch"}
    assert on["push"]["branches"] == ["main"]
    assert on["push"]["paths"] == PAGES_PATHS
    assert on["pull_request"]["paths"] == PAGES_PATHS


def test_pages_build_job_builds_checks_and_sends_no_telemetry() -> None:
    job = load(PAGES.read_text(encoding="utf-8"))["jobs"]["build"]
    assert job["permissions"] == {"contents": "read"}
    assert job["env"]["ASTRO_TELEMETRY_DISABLED"] == "1"
    astro = uses_of(job, "withastro/action")
    assert len(astro) == 1
    assert astro[0]["with"]["path"] == "site"
    assert astro[0]["with"]["cache"] == "false"
    runs = runs_of(job)
    assert "node --test 'site/scripts/*.test.mjs'" in runs
    assert "python3 scripts/check_public_text.py --html site/dist" in runs
    assert "python3 scripts/check_public_text.py site/src" in runs


def test_pages_deploys_only_from_main_once_patrick_turns_it_on() -> None:
    job = load(PAGES.read_text(encoding="utf-8"))["jobs"]["deploy"]
    assert job["needs"] in ("build", ["build"])
    condition = " ".join(job["if"].split())
    assert "github.event_name != 'pull_request'" in condition
    assert "github.ref == 'refs/heads/main'" in condition
    assert "vars.PLYRIX_PAGES == 'on'" in condition
    assert job["permissions"] == {"pages": "write", "id-token": "write"}
    assert job["environment"]["name"] == "github-pages"
    assert len(uses_of(job, "actions/deploy-pages")) == 1


def test_dependabot_covers_the_site_npm_packages() -> None:
    data = load(DEPENDABOT.read_text(encoding="utf-8"))
    npm = [u for u in data["updates"] if u["package-ecosystem"] == "npm"]
    assert len(npm) == 1
    assert npm[0]["directory"] == "/site"
    assert npm[0]["schedule"]["interval"] == "weekly"

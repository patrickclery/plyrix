"""The test harness: every plyrix child process a test starts gets its environment from
conftest.cli_env, so one test default reaches them all."""

import ast
from pathlib import Path

import pytest

from conftest import cli_env

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
CONFTEST = "tests/conftest.py"

LAUNCHERS = {"run", "Popen", "check_output", "check_call", "call"}
RUNNERS = {"run_cli", "start_cli"}

# Children that run a tool, a script or an lrclib-* command. Two of them also run `plyrix run`
# over a library: the update script's follow-up and test_update_flow. They keep their own
# environment, because cli_env would move git's and uv's XDG_CONFIG_HOME and drop the LRCLIB_
# names those scripts read, so they set the test defaults that matter to a walk (such as
# PLYRIX_WATCH_SETTLE) themselves, in Update.env. A key is a file relative to the repo root, or
# file::function.
OWN_ENVIRONMENT = {
    "tests/test_lidarr_shims.py": "runs the Lidarr shim shell scripts, which never walk a library",
    "tests/test_lrclib_setup_script.py": "runs scripts/lrclib-setup.sh against a fake docker",
    "tests/test_lrclib_update_script.py": (
        "runs scripts/lrclib-update.sh against a fake docker, and its plyrix run follow-up; keeps "
        "LRCLIB_* names and sets its own PLYRIX_WATCH_SETTLE in Update.env"
    ),
    "tests/gates/test_lrclib_update_gate.py": "runs the lrclib-update script against real docker",
    "tests/test_update_flow.py": (
        "runs the lrclib-* commands and plyrix run, with the environment of "
        "tests/test_lrclib_update_script.py's Update.env, which sets PLYRIX_WATCH_SETTLE"
    ),
    "tests/test_packaging.py": "runs docker, uv and the entrypoint script, not a library walk",
    "tests/test_publish_check.py": "runs scripts/publish-check.sh with git and gitleaks",
    "tests/test_release.py": "runs release scripts and git, not a library walk",
    "tests/test_repo_scan.py": "runs scripts/scan-private.sh with git and gitleaks",
    "tests/test_boundaries.py::_lint_imports": "runs lint-imports in a nested uv environment",
}


def _is_launch(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute):
        return (
            isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
            and func.attr in LAUNCHERS
        )
    return isinstance(func, ast.Name) and func.id == "Popen"


def _runner_env(call: ast.Call) -> ast.expr | None:
    """Return the env argument of a run_cli or start_cli call, or None when it has none."""
    func = call.func
    name = (
        func.id
        if isinstance(func, ast.Name)
        else func.attr
        if isinstance(func, ast.Attribute)
        else ""
    )
    if name not in RUNNERS:
        return None
    for keyword in call.keywords:
        if keyword.arg == "env":
            return keyword.value
    position = 2 if name == "start_cli" else 1
    return call.args[position] if len(call.args) > position else None


def _assignments(scope: ast.AST) -> dict[str, list[ast.expr]]:
    found: dict[str, list[ast.expr]] = {}
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(node.value)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            if isinstance(node.target, ast.Name):
                found.setdefault(node.target.id, []).append(node.value)
    return found


def _expanded(expr: ast.expr, scope: ast.AST) -> list[ast.AST]:
    """Return every node of expr, and of each value its bare names were given in the scope."""
    assigned = _assignments(scope)
    nodes: list[ast.AST] = []
    seen: set[str] = set()
    pending = [expr]
    while pending:
        current = pending.pop()
        for node in ast.walk(current):
            nodes.append(node)
            if isinstance(node, ast.Name) and node.id in assigned and node.id not in seen:
                seen.add(node.id)
                pending.extend(assigned[node.id])
    return nodes


def _calls_cli_env(nodes: list[ast.AST]) -> bool:
    for node in nodes:
        if isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Name) and func.id == "cli_env") or (
                isinstance(func, ast.Attribute) and func.attr == "cli_env"
            ):
                return True
    return False


def _reads_os_environ(nodes: list[ast.AST]) -> bool:
    for node in nodes:
        if isinstance(node, ast.Attribute) and node.attr == "environ":
            if isinstance(node.value, ast.Name) and node.value.id == "os":
                return True
        if isinstance(node, ast.Name) and node.id == "environ":
            return True
    return False


class _Scan(ast.NodeVisitor):
    def __init__(self, rel: str, tree: ast.Module) -> None:
        self.rel = rel
        self.tree = tree
        self.functions: list[ast.AST] = []
        self.names: list[str] = []
        self.offenders: list[str] = []
        self.exempt_used: set[str] = set()

    def _scope(self) -> ast.AST:
        return self.functions[-1] if self.functions else self.tree

    def _exempt(self) -> str | None:
        for key in (self.rel, *(f"{self.rel}::{name}" for name in self.names)):
            if key in OWN_ENVIRONMENT:
                return key
        return None

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.functions.append(node)
        self.names.append(node.name)
        self.generic_visit(node)
        self.names.pop()
        self.functions.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_Call(self, node: ast.Call) -> None:
        self._check(node)
        self.generic_visit(node)

    def _check(self, node: ast.Call) -> None:
        launch = _is_launch(node)
        env = _runner_env(node)
        checked: ast.expr | None = None
        if launch:
            for keyword in node.keywords:
                if keyword.arg == "env":
                    checked = keyword.value
        elif env is not None:
            checked = env
        if checked is None:
            return
        exempt = self._exempt()
        if exempt is not None:
            if launch:
                self.exempt_used.add(exempt)
            return
        nodes = _expanded(checked, self._scope())
        where = f"{self.rel}:{node.lineno}"
        if launch and not _calls_cli_env(nodes):
            self.offenders.append(f"{where}: a child's env= is not built by cli_env")
        if self.rel != CONFTEST and _reads_os_environ(nodes):
            self.offenders.append(f"{where}: an env passed on reads os.environ")


def _launches_with_env(tree: ast.Module, rel: str) -> set[str]:
    """Return every OWN_ENVIRONMENT key that has a launch with an env= keyword in this file."""
    found: set[str] = set()

    class Finder(ast.NodeVisitor):
        def __init__(self) -> None:
            self.names: list[str] = []

        def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.names.append(node.name)
            self.generic_visit(node)
            self.names.pop()

        visit_FunctionDef = _function
        visit_AsyncFunctionDef = _function

        def visit_Call(self, node: ast.Call) -> None:
            if _is_launch(node) and any(k.arg == "env" for k in node.keywords):
                found.add(rel)
                found.update(f"{rel}::{name}" for name in self.names)
            self.generic_visit(node)

    Finder().visit(tree)
    return found


def _test_files() -> list[Path]:
    return sorted(path for path in TESTS.rglob("*.py") if "__pycache__" not in path.parts)


def test_one_function_builds_every_child_environment() -> None:
    offenders: list[str] = []
    matched: set[str] = set()
    for path in _test_files():
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        scan = _Scan(rel, tree)
        scan.visit(tree)
        offenders += scan.offenders
        matched |= _launches_with_env(tree, rel) & set(OWN_ENVIRONMENT)
    stale = sorted(set(OWN_ENVIRONMENT) - matched)
    assert not offenders, "use conftest.cli_env for a child's environment:\n" + "\n".join(offenders)
    assert not stale, f"OWN_ENVIRONMENT entries that match no launch with an env=: {stale}"


def test_only_conftest_filters_inherited_plyrix_names() -> None:
    needles = (
        "k." + 'startswith("PLYRIX_")',
        "k." + 'upper().startswith("PLYRIX_")',
    )
    found: dict[str, int] = {}
    for path in _test_files():
        text = path.read_text(encoding="utf-8")
        count = sum(text.count(needle) for needle in needles)
        if count:
            found[path.relative_to(ROOT).as_posix()] = count
    assert found == {CONFTEST: 1}, (
        "only conftest.cli_env may drop inherited PLYRIX_ names, once; "
        f"use conftest.cli_env in: {sorted(set(found) - {CONFTEST})} (found {found})"
    )


def test_cli_env_drops_inherited_plyrix_names_in_any_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PLYRIX_MUSIC_ROOT", "/inherited/upper")
    monkeypatch.setenv("plyrix_music_root", "/inherited/lower")

    env = cli_env(tmp_path, {"PLYRIX_LRCLIB_URL": "http://stub.invalid"})

    assert "PLYRIX_MUSIC_ROOT" not in env
    assert "plyrix_music_root" not in env
    assert env["PLYRIX_LRCLIB_URL"] == "http://stub.invalid"
    assert Path(env["XDG_STATE_HOME"]).is_relative_to(tmp_path)
    assert Path(env["XDG_CONFIG_HOME"]).is_relative_to(tmp_path)

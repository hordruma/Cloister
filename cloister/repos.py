"""The source repos and how each one's tests are found and run.

The list is yours and stays on your machine: repos.toml at the repo root
(git-ignored; another path with CLOISTER_REPOS). repos.example.toml explains
every key. Without the file there are no repos, which is fine for SWE-bench
tasks and `cloister report`.
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .util import ROOT

SOURCES = ("prs", "commits")
RUNNER_KINDS = ("go", "jest", "vitest", "dotnet", "skip")


@dataclass(frozen=True)
class RepoSpec:
    name: str
    github: str
    # Where tasks come from: "prs" = merged pull requests, "commits" = first-parent
    # commits that changed both code and tests (for repos with few PRs).
    source: str
    # Any file matching this counts as a test file: hidden from the model, and
    # put back only for scoring.
    test_file: re.Pattern
    # Test runner kind for each runnable test file (see testers.py).
    runners: tuple[tuple[re.Pattern, str], ...] = field(default=())
    # Files that are never task content (docs, lockfiles, generated output).
    ignore: re.Pattern = re.compile(r"\.(md|lock|svg|png|jpg|jpeg|gif|pdf)$|(^|/)(dist|coverage)/")
    # Set up node_modules before the agent starts, so it can run the JS tests itself.
    node_modules: bool = False
    # Repos with a dotnet runner: the test project file, and the directory holding the
    # .NET code (both relative to the repo root).
    dotnet_project: str | None = None
    dotnet_dir: str | None = None


_REQUIRED = ("github", "source", "test_file", "runners")
_OPTIONAL = ("ignore", "node_modules", "dotnet_project", "dotnet_dir")
# Task ids are <repo>:<task> (":" becomes "__" in file names), and task files are named
# after the repo; the last name is taken by the SWE-bench tasks (swebench.REPO_NAME).
_NAME_MAY_NOT_CONTAIN = (":", "/", "__")
_NAME_TAKEN = "SWE-bench-mini"


def repos_file() -> Path:
    return Path(os.environ.get("CLOISTER_REPOS") or ROOT / "repos.toml")


def load_repos(path: Path) -> dict[str, RepoSpec]:
    """One table per repo, in file order. A missing file means no repos."""
    if not path.exists():
        return {}
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{path}: not valid TOML: {e}") from None
    return {name: _spec(path, name, table) for name, table in raw.items()}


def _spec(path: Path, name: str, table) -> RepoSpec:
    def bad(key: str, why: str) -> ValueError:
        return ValueError(f"{path}: [{name}] {key}: {why}")

    def regex(key: str, value) -> re.Pattern:
        if not isinstance(value, str):
            raise bad(key, f"must be a regex string, not {value!r}")
        try:
            return re.compile(value)
        except re.error as e:
            raise bad(key, f"bad regex {value!r}: {e}") from None

    if not isinstance(table, dict):
        raise ValueError(f"{path}: {name}: must be a table, one per repo: [{name}]")
    for part in _NAME_MAY_NOT_CONTAIN:
        if part in name:
            raise ValueError(f"{path}: [{name}]: a repo name must not contain {part!r} "
                             "(it would collide with task ids and file names)")
    if name == _NAME_TAKEN:
        raise ValueError(f"{path}: [{name}]: this repo name is taken by the SWE-bench tasks")
    for key in table:
        if key not in _REQUIRED + _OPTIONAL:
            raise bad(key, f"unknown key (known: {', '.join(_REQUIRED + _OPTIONAL)})")
    for key in _REQUIRED:
        if key not in table:
            raise bad(key, "missing")
    if not isinstance(table["github"], str):
        raise bad("github", f'must be "owner/name", not {table["github"]!r}')
    if table["source"] not in SOURCES:
        raise bad("source", f"unknown source {table['source']!r} (choose from {', '.join(SOURCES)})")
    if not isinstance(table["runners"], list):
        raise bad("runners", "must be a list of [regex, kind] pairs")
    runners = []
    for i, pair in enumerate(table["runners"]):
        key = f"runners[{i}]"
        if not isinstance(pair, list) or len(pair) != 2:
            raise bad(key, f"must be a [regex, kind] pair, not {pair!r}")
        pattern, kind = pair
        if kind not in RUNNER_KINDS:
            raise bad(key, f"unknown runner kind {kind!r} (choose from {', '.join(RUNNER_KINDS)})")
        runners.append((regex(key, pattern), kind))
    extra = {}
    if "ignore" in table:
        extra["ignore"] = regex("ignore", table["ignore"])
    if "node_modules" in table:
        if not isinstance(table["node_modules"], bool):
            raise bad("node_modules", f"must be true or false, not {table['node_modules']!r}")
        extra["node_modules"] = table["node_modules"]
    for key in ("dotnet_project", "dotnet_dir"):
        if key in table:
            if not isinstance(table[key], str) or not table[key]:
                raise bad(key, f"must be a path inside the repo, not {table[key]!r}")
            extra[key] = table[key]
        elif any(kind == "dotnet" for _, kind in runners):
            raise bad(key, "missing (required because the repo has a dotnet runner)")
    return RepoSpec(name=name, github=table["github"], source=table["source"],
                    test_file=regex("test_file", table["test_file"]), runners=tuple(runners), **extra)


REPOS: dict[str, RepoSpec] = load_repos(repos_file())


def no_repos_hint() -> str:
    """What to tell someone whose command needs a repo when none is configured."""
    path = repos_file()
    if not path.exists():
        return (f"no repos are configured: {path} is missing. Copy repos.example.toml to "
                f"repos.toml and list your own repos there.")
    return f"no repos are configured: {path} lists none (see repos.example.toml)."


def wants_node_modules(repo: str) -> bool:
    spec = REPOS.get(repo)
    return bool(spec and spec.node_modules)


# Accepted changes bigger than this are whole-app rewrites, not typical tickets.
MAX_CODE_LINES = 5000


# Tasks whose tests take longer than this are switched off in round 1.
# They stay recorded (slow=True) so a later round can re-enable them with a longer limit.
ROUND1_MAX_TEST_SECONDS = 300


def is_slow(task: dict) -> bool:
    secs = task.get("test_seconds") or {}
    return bool(task.get("slow")) or max(secs.values(), default=0) > ROUND1_MAX_TEST_SECONDS


def in_scope(task: dict) -> bool:
    return task["code_lines"] <= MAX_CODE_LINES and not is_slow(task)


def runner_for(spec: RepoSpec, path: str) -> str | None:
    for pattern, kind in spec.runners:
        if pattern.search(path):
            return None if kind == "skip" else kind
    return None

"""Run a task's test units in a repo copy and report pass/fail per unit.

A unit is what one runner can pass or fail on its own:
  go     -> a Go package (directory of the _test.go file)
  jest   -> one test file
  vitest -> one test file
  dotnet -> one test file (filtered by its class name = file stem)
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from pathlib import Path

from .repos import RepoSpec, runner_for
from . import sandbox
from .util import WORK, sh as _sh
from .workspace import node_modules

# Slow simulation tests may run up to an hour by default (override with CLOISTER_TEST_TIMEOUT).
def sh(cmd, cwd=None, timeout=None, env=None, check=True, wt=None):
    """Every test command runs model-written code, so it runs in the sandbox: only the
    repo copy is writable, no sudo, no Docker, home hidden (see sandbox.py)."""
    root = Path(wt or cwd)
    full = {**sandbox.cache_env(), "HOME": "/tmp", **(env or {})}
    return _sh(sandbox.wrap(cmd, [root], cwd or root, read_only=[WORK / "cache" / "npm"]),
               cwd=cwd, timeout=timeout, env=full, check=check)


TEST_TIMEOUT = int(os.environ.get("CLOISTER_TEST_TIMEOUT", "3600"))
STAGE_TIMEOUT = 300


def units_for(spec: RepoSpec, test_files: list[str]) -> dict[str, list[str]]:
    """kind -> sorted unit ids."""
    out: dict[str, set[str]] = defaultdict(set)
    for f in test_files:
        kind = runner_for(spec, f)
        if kind == "go":
            out["go"].add(str(Path(f).parent))
        elif kind:
            out[kind].add(f)
    return {k: sorted(v) for k, v in out.items()}


def stage(wt: Path) -> None:
    """Before the scoring tests: make the index of the copy's own repository match the
    copy's files, as it does in a checkout of the accepted change. Some scoring tests list
    files with `git ls-files`, and a file the change deleted that the index still names
    breaks them. (Until 4 Dec 2026 computing the patch left the index like this.)
    In the sandbox, because that repository's settings are the agent's. A copy whose
    `.git` the agent removed or broke stays as the agent left it."""
    sh(["git", "add", "-A"], cwd=wt, timeout=STAGE_TIMEOUT, check=False)
    sh(["git", "rm", "-r", "-q", "--cached", "--ignore-unmatch", "node_modules"], cwd=wt,
       timeout=STAGE_TIMEOUT, check=False)


def run_units(spec: RepoSpec, wt: Path, units: dict[str, list[str]]) -> dict[str, dict]:
    results: dict[str, dict] = {}
    for kind, ids in units.items():
        results.update(RUNNERS[kind](spec, wt, ids))
    return results


def _res(passed: bool, out: str = "") -> dict:
    return {"passed": passed, "tail": out[-1500:]}


def _go(spec: RepoSpec, wt: Path, pkgs: list[str]) -> dict[str, dict]:
    res = {}
    for pkg in pkgs:
        if not (wt / pkg).is_dir():
            res[pkg] = _res(False, "package missing")
            continue
        mod_dir = wt / pkg
        while not (mod_dir / "go.mod").exists() and mod_dir != wt:
            mod_dir = mod_dir.parent
        if not (mod_dir / "go.mod").exists():
            res[pkg] = _res(False, "no go.mod above package")
            continue
        rel = "./" + str((wt / pkg).relative_to(mod_dir)) if mod_dir != wt / pkg else "."
        p = sh(["go", "test", "-count=1", rel], cwd=mod_dir, timeout=TEST_TIMEOUT, check=False,
               env={"GOTOOLCHAIN": "auto", "GOFLAGS": "-buildvcs=false"}, wt=wt)
        res[pkg] = _res(p.returncode == 0, p.stdout + p.stderr)
    return res


def _js(runner: str):
    def run(spec: RepoSpec, wt: Path, files: list[str]) -> dict[str, dict]:
        present = [f for f in files if (wt / f).exists()]
        res = {f: _res(False, "test file missing") for f in files if f not in present}
        if not present:
            return res
        node_modules(wt)
        # inside the repo copy: the sandbox gives the runner a private /tmp the host can't see
        out = str(wt / f".cloister-{runner}-{os.getpid()}.json")
        if runner == "jest":
            cmd = ["npx", "--no-install", "jest", "--ci", "--coverage=false", "--json",
                   f"--outputFile={out}", "--runTestsByPath", *present]
        else:
            cmd = ["npx", "--no-install", "vitest", "run", "--reporter=json",
                   f"--outputFile={out}", *present]
        p = sh(cmd, cwd=wt, timeout=TEST_TIMEOUT, check=False, env={"CI": "1"})
        status: dict[str, bool] = {}
        try:
            data = json.loads(Path(out).read_text())
            for r in data.get("testResults", []):
                rel = os.path.relpath(r["name"], wt)
                status[rel] = r.get("status") == "passed"
        except (OSError, json.JSONDecodeError):
            pass
        finally:
            Path(out).unlink(missing_ok=True)
        for f in present:
            res[f] = _res(status.get(f, False), p.stdout[-800:] + p.stderr)
        return res
    return run


def _dotnet(spec: RepoSpec, wt: Path, files: list[str]) -> dict[str, dict]:
    res = {}
    proj = wt / spec.dotnet_project
    for f in files:
        if not (wt / f).exists() or not proj.exists():
            res[f] = _res(False, "test file or project missing")
            continue
        stem = Path(f).stem
        p = sh(["dotnet", "test", str(proj), "--nologo", "--filter",
                f"FullyQualifiedName~{stem}"], cwd=wt, timeout=TEST_TIMEOUT, check=False,
               env={"DOTNET_CLI_TELEMETRY_OPTOUT": "1"})
        ran = "No test matches" not in p.stdout
        res[f] = _res(p.returncode == 0 and ran, p.stdout + p.stderr)
    return res


RUNNERS = {"go": _go, "jest": _js("jest"), "vitest": _js("vitest"), "dotnet": _dotnet}


# ---------------------------------------------------------------------------
# The repo's own tests related to a change (the "test" step of variants B and C).
# These are the tests already in the repo copy, not the hidden scoring tests. Only
# tests touching the changed files run, so failures elsewhere don't mislead the agent.

RELATED_TIMEOUT = int(os.environ.get("CLOISTER_RELATED_TIMEOUT", "600"))
_JS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")


def changed_files(wt: Path) -> list[str]:
    out = _sh(["git", "-C", str(wt), "status", "--porcelain", "-uall", "--no-renames"],
              check=False).stdout
    files = []
    for line in out.splitlines():
        path = line[3:].strip().strip('"')
        if path and not path.startswith("node_modules") and (wt / path).exists():
            files.append(path)
    return files


def related_tests(spec: RepoSpec | None, wt: Path, files: list[str]) -> dict:
    """Run the repo's tests related to `files`. Returns {"ran", "passed", "output"}.
    What runs follows from the repo's runner kinds, always in the order go, jest,
    vitest, dotnet. No spec (a repo that is not in repos.toml) = nothing to run."""
    kinds = {kind for _, kind in spec.runners if kind != "skip"} if spec else set()
    runs: list[tuple[list[str], Path]] = []
    # the .NET code's own directory: its .cs files trigger the test project, and its
    # JS/TS files are not the JS runner's business
    native = spec.dotnet_dir.rstrip("/") + "/" if spec and spec.dotnet_dir else None
    js = [f for f in files if f.endswith(_JS) and not (native and f.startswith(native))]
    if "go" in kinds:
        pkgs = sorted({str(Path(f).parent) for f in files if f.endswith(".go")})[:10]
        for pkg in pkgs:
            mod = wt / pkg
            while not (mod / "go.mod").exists() and mod != wt:
                mod = mod.parent
            if (mod / "go.mod").exists():
                rel = "./" + str((wt / pkg).relative_to(mod)) if mod != wt / pkg else "."
                runs.append((["go", "test", "-count=1", rel], mod))
    if "jest" in kinds and js:
        node_modules(wt)
        runs.append((["npx", "--no-install", "jest", "--ci", "--coverage=false",
                      "--passWithNoTests", "--findRelatedTests", *js], wt))
    if "vitest" in kinds and js:
        node_modules(wt)
        runs.append((["npx", "--no-install", "vitest", "related", "--run",
                      "--passWithNoTests", *js], wt))
    if "dotnet" in kinds and any(f.startswith(native) and f.endswith(".cs") for f in files):
        runs.append((["dotnet", "test", spec.dotnet_project, "--nologo"], wt))
    if not runs:
        return {"ran": False, "passed": True, "output": "no tests relate to the changed files"}
    passed, out = True, []
    for cmd, cwd in runs:
        p = sh(cmd, cwd=cwd, timeout=RELATED_TIMEOUT, check=False,
               env={"CI": "1", "GOTOOLCHAIN": "auto", "GOFLAGS": "-buildvcs=false",
                    "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}, wt=wt)
        passed = passed and p.returncode == 0
        out.append(f"$ {' '.join(cmd[:6])}{' ...' if len(cmd) > 6 else ''}\n{(p.stdout + p.stderr)[-6000:]}")
    return {"ran": True, "passed": passed, "output": "\n".join(out)[-8000:]}

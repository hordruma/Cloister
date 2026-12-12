"""SWE-bench Verified mini as a Cloister task source.

The published 50-task subset (MariusHobbhahn/swe-bench-verified-mini: 25 Django,
25 Sphinx, chosen to match the full benchmark's solve rate and difficulty), with
each task's entry taken from the current official SWE-bench/SWE-bench_Verified,
which carries its Docker image and evaluation script.

Per task:
  1. the repo is copied out of the task's official Docker image (/testbed) into a
     plain folder, where the agent (OpenCode) works exactly as on Cloister's repos
  2. the test step of variants B and C runs the project's own test command inside
     that image, on tests related to the changed files only (never the hidden ones)
  3. the patch is scored by the official SWE-bench harness (swebench 5.0.2), so
     "solved" means what it means on public leaderboards
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

from .util import DATA, RESULTS, WORK, Timer, git, sh, write_jsonl

REPO_NAME = "SWE-bench-mini"
MINI = "MariusHobbhahn/swe-bench-verified-mini"
OFFICIAL = "SWE-bench/SWE-bench_Verified"
DATASET_FILE = DATA / "swebench" / "verified-mini.jsonl"   # official entries, 50 mini ids
_pull_lock = threading.Lock()


def _hf(dataset: str) -> tuple[Path, str]:
    """Download a dataset's test parquet at its current revision; return (path, revision)."""
    with urllib.request.urlopen(f"https://huggingface.co/api/datasets/{dataset}", timeout=60) as r:
        rev = json.load(r)["sha"]
    dest = WORK / "cache" / "swebench" / f"{dataset.replace('/', '__')}-{rev[:12]}.parquet"
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://huggingface.co/datasets/{dataset}/resolve/{rev}/data/test-00000-of-00001.parquet"
        urllib.request.urlretrieve(url, dest)
    return dest, rev


def fetch_tasks() -> None:
    import pyarrow.parquet as pq
    mini_path, mini_rev = _hf(MINI)
    off_path, off_rev = _hf(OFFICIAL)
    ids = [r["instance_id"] for r in pq.read_table(mini_path).to_pylist()]
    official = {r["instance_id"]: r for r in pq.read_table(off_path).to_pylist()}
    missing = [i for i in ids if i not in official]
    if missing:
        raise RuntimeError(f"mini ids missing from {OFFICIAL}: {missing}")
    rows = [official[i] for i in ids]
    write_jsonl(DATASET_FILE, rows)
    tasks = []
    for r in rows:
        gold_lines = sum(1 for line in r["patch"].splitlines()
                         if line[:1] in "+-" and line[:3] not in ("+++", "---"))
        test_lines = [line for line in r["eval_script"].splitlines()
                      if "runtests.py" in line or line.startswith("tox ") or " pytest " in f" {line}"]
        prefix = _test_prefix(r["repo"], test_lines[-1] if test_lines else "")
        title = r["problem_statement"].strip().splitlines()[0][:150] if r["problem_statement"].strip() else r["instance_id"]
        tasks.append({
            "id": f"{REPO_NAME}:{r['instance_id']}", "repo": REPO_NAME, "source": "swebench",
            "instance_id": r["instance_id"], "swe_repo": r["repo"], "version": r["version"],
            "image": r["image"], "base": r["base_commit"], "title": title,
            "body": r["problem_statement"].strip(), "gold_patch": r["patch"],
            "test_cmd": prefix, "code_lines": gold_lines,
            "size": "small" if gold_lines < 60 else "medium" if gold_lines < 400 else "large",
            "difficulty": r.get("difficulty"), "valid": True,
            "dataset_revisions": {MINI: mini_rev, OFFICIAL: off_rev},
        })
    write_jsonl(DATA / "validated" / f"{REPO_NAME}.jsonl", tasks)
    by = {s: sum(t["size"] == s for t in tasks) for s in ("small", "medium", "large")}
    print(f"{REPO_NAME}: {len(tasks)} tasks {by}; mini rev {mini_rev[:10]}, official rev {off_rev[:10]}")


def _test_prefix(repo: str, line: str) -> str:
    """The project's test command without the hidden test targets."""
    if repo == "django/django":
        return "./tests/runtests.py --verbosity 2 --settings=test_sqlite --parallel 1"
    if repo == "sphinx-doc/sphinx":
        return line.split(" -- ", 1)[0] + " --" if " -- " in line else "tox --current-env -epy39 -v --"
    raise ValueError(f"no test command known for {repo}")


# ---- workspace ---------------------------------------------------------------

def ensure_image(image: str) -> None:
    with _pull_lock:
        if sh(["docker", "image", "inspect", image], check=False).returncode != 0:
            sh(["docker", "pull", image], timeout=3600)


def workspace(task: dict, label: str) -> Path:
    ensure_image(task["image"])
    wt = WORK / "wt" / REPO_NAME / label
    shutil.rmtree(wt, ignore_errors=True)
    wt.parent.mkdir(parents=True, exist_ok=True)
    cid = sh(["docker", "create", task["image"], "true"]).stdout.strip()
    try:
        sh(["docker", "cp", f"{cid}:/testbed", str(wt)], timeout=900)
    finally:
        sh(["docker", "rm", "-f", cid], check=False)
    # The official images add one "SWE-bench" commit on top of the base commit that
    # changes no file contents; accept HEAD == base or exactly that one commit on top.
    head = git(wt, "rev-parse", "HEAD", check=False).strip()
    parent = git(wt, "rev-parse", "--verify", "--quiet", "HEAD^", check=False).strip()
    if head != task["base"] and parent != task["base"]:
        raise RuntimeError(f"/testbed is at {head[:10]}, expected base {task['base'][:10]}")
    return wt


def _in_image(task: dict, wt: Path, command: str, timeout: int) -> subprocess.CompletedProcess:
    return sh(["docker", "run", "--rm", "--network", "none",
               "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
               "-e", "PYTHONDONTWRITEBYTECODE=1", "-v", f"{wt}:/testbed", "-w", "/testbed",
               task["image"], "bash", "-lc",
               f"source /opt/miniconda3/bin/activate && conda activate testbed && {command}"],
              timeout=timeout, check=False)


# ---- test step (variants B and C) ---------------------------------------------

def related_targets(task: dict, wt: Path, files: list[str]) -> list[str]:
    py = [f for f in files if f.endswith(".py")]
    out: list[str] = []
    if task["swe_repo"] == "django/django":
        test_dirs = sorted(p.name for p in (wt / "tests").iterdir() if p.is_dir())
        for f in py:
            parts = Path(f).with_suffix("").parts
            if parts[0] == "tests" and len(parts) > 1:
                out.append(".".join(parts[1:]))
            elif parts[0] == "django":
                # django/contrib/<app>/... -> <app>_tests first (e.g. auth -> auth_tests)
                if len(parts) > 2 and parts[1] == "contrib" and f"{parts[2]}_tests" in test_dirs:
                    out.append(f"{parts[2]}_tests")
                    continue
                comps = [c for c in parts[1:] if c not in ("__init__", "base", "utils", "core", "contrib")]
                for c in reversed(comps):  # most specific first
                    hits = [d for d in test_dirs if d == c or d.startswith(c + "_") or d.endswith("_" + c)]
                    if hits:
                        out += hits[:2]
                        break
    else:  # sphinx: tests/test_<path joined by _>.py, also trying singular names
        for f in py:
            parts = Path(f).with_suffix("").parts
            if parts[0] == "tests" and Path(f).name.startswith("test_"):
                out.append(f)
            elif parts[0] == "sphinx":
                comps = [c for c in parts[1:] if c != "__init__"]
                found = False
                for k in range(len(comps), 0, -1):  # e.g. ext_napoleon_docstring, then ext_napoleon
                    for key in dict.fromkeys(["_".join(comps[:k]),
                                              "_".join(c.rstrip("s") for c in comps[:k])]):
                        hits = sorted(str(p.relative_to(wt)) for p in (wt / "tests").glob(f"test_{key}*.py"))
                        if hits:
                            out += hits[:2]
                            found = True
                            break
                    if found:
                        break
    return list(dict.fromkeys(out))[:4]


_FAIL_RE = __import__("re").compile(r"^(?:FAIL|ERROR): (\S+ \(\S+\))|^FAILED (\S+)|^ERROR (\S+)", __import__("re").M)


def _failures(output: str) -> set[str]:
    names = {next(g for g in m.groups() if g) for m in _FAIL_RE.finditer(output)}
    return {n for n in names if not n.startswith("(")}  # not Django's "FAILED (failures=8)"


def related_tests_swebench(task: dict, wt: Path, files: list[str]) -> dict:
    """Related tests in the task's image. If they fail, the same tests run on the unchanged
    code too, and only NEW failures count, so the agent is never sent to fix failures that
    were there before its change."""
    targets = related_targets(task, wt, files)
    if not targets:
        return {"ran": False, "passed": True, "output": "no tests relate to the changed files"}
    timeout = int(os.environ.get("CLOISTER_RELATED_TIMEOUT", "600"))
    cmd = f"{task['test_cmd']} {' '.join(targets)}"
    p = _in_image(task, wt, cmd, timeout)
    out = (p.stdout + p.stderr)
    if p.returncode == 0:
        return {"ran": True, "passed": True, "output": f"$ {cmd}\n{out[-3000:]}"}
    # baseline: same tests on the unchanged code (agent's work stashed, then restored)
    stashed = sh(["git", "-C", str(wt), "stash", "push", "--include-untracked", "-q"],
                 check=False).returncode == 0 and \
        sh(["git", "-C", str(wt), "stash", "list"], check=False).stdout.strip() != ""
    try:
        base = _in_image(task, wt, cmd, timeout)
    finally:
        if stashed:
            sh(["git", "-C", str(wt), "stash", "pop", "-q"], check=False)
    new = _failures(out) - _failures(base.stdout + base.stderr)
    if base.returncode != 0 and not new:
        return {"ran": True, "passed": True, "baseline_failing": True,
                "output": f"$ {cmd}\nfails the same way before the change; no new failures"}
    return {"ran": True, "passed": False,
            "output": f"$ {cmd}\nnew failures: {sorted(new) or 'see output'}\n{out[-6000:]}"}


# ---- scoring -------------------------------------------------------------------

def score(run: str, task: dict, patch: str) -> dict:
    """Official SWE-bench harness on one prediction."""
    sid = task["id"].replace(":", "__")
    out = RESULTS / run / "swebench" / sid
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    preds = out / "preds.jsonl"
    preds.write_text(json.dumps({"instance_id": task["instance_id"], "model_name_or_path": run,
                                 "model_patch": patch}) + "\n")
    if not patch.strip():
        return {"resolved": False, "status": "empty patch"}
    p = sh([sys.executable, "-m", "swebench.harness.run_evaluation",
            "--dataset_name", str(DATASET_FILE), "--predictions_path", str(preds),
            "--instance_ids", task["instance_id"], "--max_workers", "1",
            "--run_id", f"{run}__{sid}", "--report_dir", str(out), "--timeout", "1800"],
           cwd=out, timeout=3600, check=False)
    (out / "harness.log").write_text(p.stdout + p.stderr)
    for rep in sorted(out.rglob("*.json")):
        try:
            data = json.loads(rep.read_text())
        except ValueError:
            continue
        if isinstance(data, dict) and "resolved_ids" in data:
            return {"resolved": task["instance_id"] in data["resolved_ids"],
                    "status": "resolved" if task["instance_id"] in data["resolved_ids"] else
                    ("error" if task["instance_id"] in data.get("error_ids", []) else "unresolved"),
                    "report": str(rep.relative_to(RESULTS))}
    return {"resolved": False, "status": f"no harness report (exit {p.returncode})"}


def _builtin(name: str, task: dict, wt: Path) -> int:
    if name == "@noop":
        return 0
    if name == "@oracle":  # the accepted (gold) patch: checks the scoring, not a model
        p = subprocess.run(["git", "-C", str(wt), "apply", "-"], input=task["gold_patch"],
                           text=True, capture_output=True)
        if p.returncode:
            raise RuntimeError(f"gold patch did not apply: {p.stderr[-500:]}")
        return 0
    raise ValueError(f"unknown built-in agent {name}")


def run_task_swebench(cfg: dict, run: str, task: dict, port: int | None) -> dict:
    from .run import run_agent, safe_id, save_patch
    wt = workspace(task, f"run-{run}-{safe_id(task['id']).split('__', 1)[1]}")
    try:
        agent = run_agent(cfg, run, task, wt, port, _builtin,
                          related=lambda w, files: related_tests_swebench(task, w, files))
        git(wt, "add", "-A")
        patch = git(wt, "diff", "--cached", "HEAD")
        patch_lines = save_patch(run, task, patch)
        with Timer() as t_test:
            res = score(run, task, patch)
    finally:
        shutil.rmtree(wt, ignore_errors=True)
    return {"run": run, "setup": cfg["name"], "task": task["id"], "repo": REPO_NAME,
            "size": task["size"], "solved": res["resolved"], "swebench": res,
            "variant": cfg.get("variant"), **agent, "test_seconds": t_test.seconds,
            "patch_lines": patch_lines}

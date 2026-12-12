"""Turn already-accepted work into candidate tasks.

A task = the repo just before an accepted change (base), the text that asked for
it (PR title+body, or commit message), and the accepted result (merge commit).
The model only ever sees base + text. The accepted result's test files are kept
back for scoring.
"""
from __future__ import annotations

import json

from .repos import MAX_CODE_LINES, REPOS, RepoSpec, in_scope, no_repos_hint, runner_for
from .util import DATA, git, sh, write_jsonl
from .workspace import mirror


def size_bucket(lines: int) -> str:
    return "small" if lines < 60 else "medium" if lines < 400 else "large"


def _diffstat(mir, base: str, head: str) -> list[tuple[str, int]]:
    out = git(mir, "diff", "--numstat", "--no-renames", base, head)
    rows = []
    for line in out.splitlines():
        add, dele, path = line.split("\t", 2)
        n = (int(add) if add.isdigit() else 0) + (int(dele) if dele.isdigit() else 0)
        rows.append((path, n))
    return rows


def _task(spec: RepoSpec, mir, tid: str, base: str, head: str, title: str, body: str,
          extra: dict) -> dict | None:
    files = _diffstat(mir, base, head)
    tests = [p for p, _ in files if spec.test_file.search(p)]
    code = [(p, n) for p, n in files if p not in tests and not spec.ignore.search(p)]
    if not tests or not code:
        return None
    runnable = sorted({p for p in tests if runner_for(spec, p)})
    code_lines = sum(n for _, n in code)
    return {
        "id": f"{spec.name}:{tid}",
        "repo": spec.name,
        "base": base,
        "head": head,
        "title": title.strip(),
        "body": (body or "").strip(),
        "code_files": [p for p, _ in code],
        "test_files": tests,
        "runnable_tests": runnable,
        "code_lines": code_lines,
        "size": size_bucket(code_lines),
        **extra,
    }


def mine_prs(spec: RepoSpec, mir) -> list[dict]:
    raw = sh(["gh", "pr", "list", "-R", spec.github, "--state", "merged", "--limit", "2000",
              "--json", "number,title,body,mergeCommit,mergedAt,url"], timeout=300).stdout
    tasks = []
    for pr in json.loads(raw):
        head = (pr.get("mergeCommit") or {}).get("oid")
        if not head or git(mir, "cat-file", "-t", head, check=False).strip() != "commit":
            continue
        base = git(mir, "rev-parse", "--verify", "--quiet", f"{head}^1", check=False).strip()
        if not base:
            continue
        t = _task(spec, mir, f"pr{pr['number']}", base, head, pr["title"], pr.get("body"),
                  {"source": "pr", "url": pr["url"], "accepted_at": pr["mergedAt"]})
        if t:
            tasks.append(t)
    return tasks


def mine_commits(spec: RepoSpec, mir) -> list[dict]:
    head_ref = git(mir, "symbolic-ref", "HEAD").strip()
    # Every non-merge commit that reached the default branch counts as accepted work.
    shas = git(mir, "rev-list", "--no-merges", head_ref).split()
    tasks = []
    for sha in shas:
        parent = git(mir, "rev-parse", "--verify", "--quiet", f"{sha}^1", check=False).strip()
        if not parent:
            continue
        subject, _, body = git(mir, "log", "-1", "--format=%s%n%b", sha).partition("\n")
        date = git(mir, "log", "-1", "--format=%cI", sha).strip()
        t = _task(spec, mir, sha[:10], parent, sha, subject, body,
                  {"source": "commit", "url": f"https://github.com/{spec.github}/commit/{sha}",
                   "accepted_at": date})
        if t:
            tasks.append(t)
    return tasks


def mine(names: list[str]) -> None:
    if not names:
        raise SystemExit(no_repos_hint())
    for name in names:
        spec = REPOS[name]
        mir = mirror(spec, refresh=True)
        tasks = mine_prs(spec, mir) if spec.source == "prs" else mine_commits(spec, mir)
        too_big = sum(not in_scope(t) for t in tasks)
        tasks = [t for t in tasks if in_scope(t)]
        out = DATA / "candidates" / f"{name}.jsonl"
        write_jsonl(out, tasks)
        by = {s: sum(t["size"] == s for t in tasks) for s in ("small", "medium", "large")}
        runnable = sum(bool(t["runnable_tests"]) for t in tasks)
        print(f"{name}: {len(tasks)} candidates ({by}); {runnable} with runnable tests; "
              f"{too_big} left out as over {MAX_CODE_LINES:,} lines -> {out}")

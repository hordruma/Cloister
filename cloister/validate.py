"""Keep only tasks the tests can actually judge.

For each candidate:
  1. base code + the accepted test files  -> run the units   (should FAIL)
  2. accepted code (head)                 -> run the units   (should PASS)
Units that go fail -> pass are the task's scoring tests (fail_to_pass).
Units that pass both ways are regression checks (pass_to_pass).
A task with no fail_to_pass unit can't be scored automatically and is dropped.
"""
from __future__ import annotations

import random

from .repos import REPOS, in_scope, no_repos_hint
from .testers import run_units, stage, units_for
from .util import DATA, Timer, append_jsonl, read_jsonl
from .workspace import copy, overlay, prune_empty_dirs, remove_copy


def validate_task(task: dict) -> dict:
    spec = REPOS[task["repo"]]
    units = units_for(spec, task["runnable_tests"])
    if not units:
        return {**task, "valid": False, "why": "no runnable tests"}
    label = "validate-" + task["id"].split(":", 1)[1]
    wt = copy(spec, task["base"], label)
    try:
        with Timer() as t_base:
            overlay(wt, task["head"], task["test_files"])
            prune_empty_dirs(wt)
            stage(wt)
            before = run_units(spec, wt, units)
    finally:
        remove_copy(wt)
    wt = copy(spec, task["head"], label)  # a copy of its own: one made at base cannot move to head
    try:
        with Timer() as t_head:
            after = run_units(spec, wt, units)
    finally:
        remove_copy(wt)
    timed_out = any("[timeout]" in (r.get("tail") or "") for r in [*before.values(), *after.values()])
    if timed_out:  # round 1: slow, switched off (not "failing")
        return {**task, "units": units, "valid": False, "slow": True,
                "test_seconds": {"base": t_base.seconds, "head": t_head.seconds},
                "why": "slow tests: over the round-1 time limit, switched off for now"}
    f2p = sorted(u for u in after if after[u]["passed"] and not before.get(u, {}).get("passed"))
    p2p = sorted(u for u in after if after[u]["passed"] and before.get(u, {}).get("passed"))
    broken = sorted(u for u in after if not after[u]["passed"])
    return {
        **task,
        "units": units,
        "fail_to_pass": f2p,
        "pass_to_pass": p2p,
        "fail_at_head": broken,
        "test_seconds": {"base": t_base.seconds, "head": t_head.seconds},
        "valid": bool(f2p),
        "why": "" if f2p else ("tests fail on accepted code" if broken else "tests already pass before the change"),
        "head_fail_tail": {u: after[u]["tail"] for u in broken},
    }


def validate(names: list[str], per_size: int | None, seed: int) -> None:
    if not names:
        raise SystemExit(no_repos_hint())
    for name in names:
        cands = [t for t in read_jsonl(DATA / "candidates" / f"{name}.jsonl") if t["runnable_tests"] and in_scope(t)]
        out = DATA / "validated" / f"{name}.jsonl"
        done = {t["id"] for t in read_jsonl(out)}
        if per_size:
            rng = random.Random(seed)
            picked = []
            for size in ("small", "medium", "large"):
                pool = [t for t in cands if t["size"] == size]
                rng.shuffle(pool)
                picked += pool[:per_size]
            cands = picked
        todo = [t for t in cands if t["id"] not in done]
        print(f"{name}: validating {len(todo)} ({len(done)} already done)", flush=True)
        for i, task in enumerate(todo, 1):
            try:
                row = validate_task(task)
            except Exception as e:  # keep going; record why
                row = {**task, "valid": False, "why": f"error: {e}"[:2000]}
            append_jsonl(out, row)
            print(f"  [{i}/{len(todo)}] {task['id']} {task['size']}: "
                  f"{'VALID' if row['valid'] else 'dropped - ' + row['why'][:120]}", flush=True)

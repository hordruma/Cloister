"""Repair a run without redoing the agents' work.

  * SWE-bench results the harness could not score are scored again from the saved patch
  * missing LAYA scores are filled in (they depend only on the task text)
  * results that ended in an error are removed, so `cloister run` redoes only those
"""
from __future__ import annotations

from .run import safe_id, task_prompt
from .util import DATA, RESULTS, Timer, read_jsonl, write_jsonl


def rescore(run: str) -> None:
    from . import route
    from .swebench import score
    tasks = {t["id"]: t for f in (DATA / "validated").glob("*.jsonl") for t in read_jsonl(f)}
    path = RESULTS / run / "results.jsonl"
    rows = read_jsonl(path)
    kept, redo, rescored, laya_filled = [], 0, 0, 0
    for r in rows:
        if r.get("error"):
            redo += 1
            continue
        task = tasks[r["task"]]
        if not r.get("laya"):
            r["laya"] = route.score(task_prompt(task))
            laya_filled += 1
        sw = r.get("swebench") or {}
        if r["repo"] == "SWE-bench-mini" and str(sw.get("status", "")).startswith("no harness report"):
            patch = (RESULTS / run / "patches" / f"{safe_id(r['task'])}.diff").read_text()
            with Timer() as t:
                res = score(run, task, patch)
            r.update(solved=res["resolved"], swebench=res, test_seconds=t.seconds, rescored=True)
            rescored += 1
            print(f"  {r['task']}: {res['status']}", flush=True)
        kept.append(r)
    write_jsonl(path, kept)
    print(f"{run}: {rescored} SWE-bench results re-scored, {laya_filled} LAYA scores filled, "
          f"{redo} errored results removed for a rerun; {len(kept)} kept")

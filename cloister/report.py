"""Compare runs: solve rate, tokens and time, per setup x repo x size.

No single combined score: weigh quality, tokens and time case by case.
"""
from __future__ import annotations

import statistics
from collections import defaultdict

from .repos import in_scope
from .util import DATA, RESULTS, read_jsonl


def _scope() -> set[str]:
    """Task ids currently in scope (round 1: no giant tasks, no slow-test tasks)."""
    return {t["id"] for f in (DATA / "validated").glob("*.jsonl") for t in read_jsonl(f)
            if t.get("valid") and in_scope(t)}


def _tokens(run: str) -> dict[tuple[str, str], dict]:
    """(task, role) -> {"in": n, "out": n, "calls": n}"""
    acc: dict = defaultdict(lambda: {"in": 0, "out": 0, "calls": 0})
    for u in read_jsonl(RESULTS / run / "usage.jsonl"):
        a = acc[(u["task"].replace("__", ":", 1), u["role"])]
        a["in"] += u["tokens_in"]
        a["out"] += u["tokens_out"]
        a["calls"] += 1
    return acc


def report(runs: list[str] | None) -> str:
    if not RESULTS.is_dir():  # a fresh clone: nothing has run yet
        return f"No results yet: {RESULTS} does not exist. `cloister run` creates it."
    runs = runs or sorted(p.name for p in RESULTS.iterdir() if (p / "results.jsonl").exists())
    groups: dict = defaultdict(list)
    roles_seen: dict = defaultdict(lambda: defaultdict(lambda: {"in": 0, "out": 0}))
    scope = _scope()
    for run in runs:
        tok = _tokens(run)
        for r in read_jsonl(RESULTS / run / "results.jsonl"):
            if r["task"] not in scope:
                continue
            t_in = sum(v["in"] for (task, _), v in tok.items() if task == r["task"])
            t_out = sum(v["out"] for (task, _), v in tok.items() if task == r["task"])
            for (task, role), v in tok.items():
                if task == r["task"]:
                    roles_seen[run][role]["in"] += v["in"]
                    roles_seen[run][role]["out"] += v["out"]
            row = {**r, "t_in": t_in, "t_out": t_out}
            groups[(run, r["repo"], r["size"])].append(row)
            groups[(run, "ALL", "ALL")].append(row)

    lines = ["| run | repo | size | solved | median time (s) | tokens in / task | tokens out / task | tokens per solved task |",
             "|---|---|---|---|---|---|---|---|"]
    for (run, repo, size), rows in sorted(groups.items()):
        n = len(rows)
        solved = sum(r["solved"] for r in rows)
        secs = [r.get("agent_seconds", 0) for r in rows]
        tin = sum(r["t_in"] for r in rows)
        tout = sum(r["t_out"] for r in rows)
        per_solved = f"{(tin + tout) / solved:,.0f}" if solved else "-"
        lines.append(f"| {run} | {repo} | {size} | {solved}/{n} ({100 * solved / n:.0f}%) | "
                     f"{statistics.median(secs):.0f} | {tin / n:,.0f} | {tout / n:,.0f} | {per_solved} |")
    if any(roles_seen.values()):
        lines += ["", "| run | role | tokens in | tokens out |", "|---|---|---|---|"]
        for run, roles in sorted(roles_seen.items()):
            for role, v in sorted(roles.items()):
                lines.append(f"| {run} | {role} | {v['in']:,} | {v['out']:,} |")
    lines += speed(runs, scope)
    lines += laya_cutoffs(runs)
    text = "\n".join(lines)
    (RESULTS / "report.md").write_text(text + "\n")
    return text


def _busy_hours(rows: list[dict]) -> float:
    """Elapsed time during which at least one of these tasks was running: the union of
    each task's [end - agent time - scoring time, end]. Pauses between tasks do not count."""
    spans = sorted((r["ts"] - (r["agent_seconds"] or 0) - (r.get("test_seconds") or 0), r["ts"]) for r in rows)
    total, (start, end) = 0.0, spans[0]
    for s, e in spans[1:]:
        if s > end:
            total, start, end = total + end - start, s, e
        else:
            end = max(end, e)
    return (total + end - start) / 3600


def speed(runs: list[str], scope: set[str]) -> list[str]:
    """Speed, next to quality: a quality test alone does not show what extra machines or
    parallelism add. One row per run and per number of tasks run at once.
    Tasks per hour is measured: tasks finished / hours in which any of them was running
    (so pauses do not count, and slots left idle by a bottleneck do). Output speed is per
    model call, as the meter saw it."""
    out = []
    for run in runs:
        rows = [r for r in read_jsonl(RESULTS / run / "results.jsonl")
                if r["task"] in scope and r.get("agent_seconds") is not None and r.get("ts")]
        if not rows:
            continue
        rates = [u["tokens_out"] / u["seconds"] for u in read_jsonl(RESULTS / run / "usage.jsonl")
                 if u.get("tokens_out", 0) > 50 and u.get("seconds", 0) > 1]
        tok_s = f"{statistics.median(rates):.0f}" if rates else "-"
        if not out:
            out += ["", "Speed (tasks per hour = tasks finished / hours in which any of them was running):", "",
                    "| run | tasks at once | tasks | mean time per task (s) | hours running | tasks per hour | "
                    "solved per hour | output tokens/s per call (median) |",
                    "|---|---|---|---|---|---|---|---|"]
        for par in sorted({r.get("parallel") or 1 for r in rows}):
            rs = [r for r in rows if (r.get("parallel") or 1) == par]
            mean = statistics.mean((r["agent_seconds"] or 0) + (r.get("test_seconds") or 0) for r in rs)
            hours = _busy_hours(rs)
            solved = sum(bool(r["solved"]) for r in rs)
            out.append(f"| {run} | {par} | {len(rs)} | {mean:.0f} | {hours:.2f} | "
                       f"{len(rs) / hours:.1f} | {solved / hours:.1f} | {tok_s} |" if hours else
                       f"| {run} | {par} | {len(rs)} | {mean:.0f} | 0 | - | - | {tok_s} |")
    return out


def laya_cutoffs(runs: list[str]) -> list[str]:
    """For choosing S1's agent.simple_below: in each run, how the tasks below each
    possible LAYA cut-off did. Read it on the laptop-alone (S4) run: a good cut-off
    keeps the solve rate below it high while still sending a useful share to the laptop."""
    out = []
    for run in runs:
        scope = _scope()
        rows = [r for r in read_jsonl(RESULTS / run / "results.jsonl")
                if r.get("laya") and r["task"] in scope]
        if not rows:
            continue
        if not out:
            out += ["", "LAYA cut-off check (tasks with difficulty below the cut-off, and how many this run solved):",
                    "", "| run | cut-off | tasks below | solved below | tasks at/above | solved at/above |",
                    "|---|---|---|---|---|---|"]
        def pct(xs: list[dict]) -> str:
            return f"{sum(r['solved'] for r in xs)}/{len(xs)}" + (
                f" ({100 * sum(r['solved'] for r in xs) / len(xs):.0f}%)" if xs else "")

        for cut in [x / 10 for x in range(14, 26)]:
            lo = [r for r in rows if r["laya"]["difficulty"] < cut]
            hi = [r for r in rows if r["laya"]["difficulty"] >= cut]
            out.append(f"| {run} | {cut:.1f} | {len(lo)} | {pct(lo)} | {len(hi)} | {pct(hi)} |")
    return out

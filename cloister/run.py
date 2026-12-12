"""Run validated tasks on a setup and score them with the hidden tests.

Per task:
  1. fresh copy of the repo at the base commit (the accepted tests and the accepted
     change are NOT there, not even in its git history)
  2. the setup's agent gets the task text and does the work, its model calls
     going through the token meter
  3. the accepted test files are put back; solved = every fail_to_pass unit
     passes and no pass_to_pass unit broke
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import remote
from .cluster import ClusterError, describe_roles, load_cluster, needs_health
from .repos import REPOS, in_scope
from .setups import load_setup
from .testers import run_units, stage
from .util import DATA, RESULTS, WORK, Timer, append_jsonl, git, read_jsonl, sh
from .workspace import copy, mirror, overlay, patch, prune_empty_dirs, remove_copy


def safe_id(task_id: str) -> str:
    return task_id.replace(":", "__")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_proxy(setup_path: Path, port: int, variant: str | None,
                 roles: dict | None = None, also_on: list[str] | None = None) -> subprocess.Popen:
    """`also_on`: more addresses for the meter to listen on, next to 127.0.0.1 (only for
    --remote: this machine's cluster addresses, so agents on other machines reach it)."""
    # The meter gets the addresses this run resolved, so a lane that changes state
    # between the two loads cannot make them disagree.
    urls = json.dumps({name: r["base_url"] for name, r in (roles or {}).items()})
    p = subprocess.Popen([sys.executable, "-m", "cloister.proxy", str(setup_path), str(port),
                          variant or "", *(also_on or [])],
                         cwd=Path(__file__).resolve().parent.parent,
                         env={**os.environ, "CLOISTER_ROLE_URLS": urls})
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return p
        except OSError:
            time.sleep(0.1)
    p.kill()
    raise RuntimeError("token meter did not start")


def task_prompt(task: dict) -> str:
    return f"# {task['title']}\n\n{task['body']}\n"


def _builtin_agent(name: str, task: dict, wt: Path) -> int:
    if name == "@noop":
        return 0
    if name == "@oracle":  # applies the accepted change: checks the scoring, not a model
        # Every non-test file the accepted change touched, docs and assets
        # included (some tests read README.md or icons). Read from the mirror: the
        # copy has no commit after the base.
        changed = git(mirror(REPOS[task["repo"]]), "diff", "--name-only", "--no-renames", "-z",
                      task["base"], task["head"])
        tests = set(task["test_files"])
        overlay(wt, task["head"], [p for p in changed.split("\0") if p and p not in tests])
        return 0
    raise ValueError(f"unknown built-in agent {name}")


SCORE_HERE = object()   # run_agent's `laya` when nobody scored the task yet


def meter_urls(roles: dict, run: str, sid: str, host: str, port: int | None) -> dict:
    """Where an agent finds each role: the token meter's address for this run and task."""
    return {role: f"http://{host}:{port}/t/{run}/{sid}/{role}/v1" for role in roles}


def laya_score(cfg: dict, task: dict) -> dict | None:
    """LAYA difficulty for every real run (feeds the S1 cut-off); S1 also routes on it."""
    if cfg["agent"]["cmd"][0] in ("@oracle", "@noop"):
        return None
    from . import route
    if route.available():
        return route.score(task_prompt(task))
    if cfg["agent"].get("route") == "laya":
        raise RuntimeError("route = laya but laya is not installed: uv sync")
    return None


def run_agent(cfg: dict, run: str, task: dict, wt: Path, port: int | None, builtin,
              related=None, meter: dict | None = None, laya=SCORE_HERE) -> dict:
    """Score LAYA difficulty, then let the setup's agent work on `wt`. Shared by Cloister's
    own repos and SWE-bench. `builtin(name, task, wt)` handles @oracle / @noop.
    On another machine's slot (worker.py) the run's machine has done both of these already:
    `meter` is the meter's address per role there, `laya` its LAYA result."""
    sid = safe_id(task["id"])
    prompt = WORK / "prompts" / run / f"{sid}.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text(task_prompt(task))
    env = {"CLOISTER_RUN": run, "CLOISTER_TASK_ID": task["id"],
           "CLOISTER_TASK_FILE": str(prompt), "CLOISTER_WORKDIR": str(wt),
           "CLOISTER_ROLES": ",".join(cfg["roles"])}
    for role, url in (meter or meter_urls(cfg["roles"], run, sid, "127.0.0.1", port)).items():
        env[f"CLOISTER_URL_{role.upper()}"] = url
    cmd = [c.format(**env) for c in cfg["agent"]["cmd"]]
    laya_info = laya_score(cfg, task) if laya is SCORE_HERE else laya
    build_role = cfg["agent"].get("models", {}).get("build")
    steps_info = None
    with Timer() as t_agent:
        if cmd[0] == "@opencode":
            from .opencode_agent import run_opencode
            code, tail, build_role, steps_info = run_opencode(
                cfg, task_prompt(task), wt, env, run, sid, laya_info, related)
        elif cmd[0].startswith("@"):
            code, tail = builtin(cmd[0], task, wt), ""
        else:
            p = sh(cmd, cwd=wt, env=env, timeout=cfg["agent"]["timeout"], check=False)
            code, tail = p.returncode, (p.stdout + p.stderr)[-3000:]
    return {"agent_exit": code, "agent_tail": tail, "laya": laya_info, "build_role": build_role,
            "steps": steps_info, "agent_seconds": t_agent.seconds}


def changed_lines(patch: str) -> int:
    return sum(1 for line in patch.splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---"))


def save_patch(run: str, task: dict, patch: str) -> int:
    (RESULTS / run / "patches").mkdir(parents=True, exist_ok=True)
    (RESULTS / run / "patches" / f"{safe_id(task['id'])}.diff").write_text(patch)
    return changed_lines(patch)


def run_task(cfg: dict, run: str, task: dict, port: int | None, meter: dict | None = None,
             laya=SCORE_HERE, keep_patch=save_patch) -> dict:
    """`meter`, `laya`: see run_agent. `keep_patch(run, task, patch)` takes the agent's patch
    and returns its changed lines: here it is saved under results/, on another machine's
    slot it is sent back instead (worker.py)."""
    if task.get("source") == "swebench":
        from .swebench import run_task_swebench
        return run_task_swebench(cfg, run, task, port)
    spec = REPOS[task["repo"]]
    sid = safe_id(task["id"])
    wt = copy(spec, task["base"], f"run-{run}-{sid.split('__', 1)[1]}")
    try:
        agent = run_agent(cfg, run, task, wt, port, _builtin_agent, meter=meter, laya=laya)
        patch_lines = keep_patch(run, task, patch(wt))
        # put the hidden tests back, then score
        overlay(wt, task["head"], task["test_files"])
        prune_empty_dirs(wt)
        stage(wt)
        keep = set(task["fail_to_pass"]) | set(task["pass_to_pass"])
        units = {k: [u for u in v if u in keep] for k, v in task["units"].items()}
        with Timer() as t_test:
            res = run_units(spec, wt, {k: v for k, v in units.items() if v})
    finally:
        remove_copy(wt)
    f2p = {u: res.get(u, {}).get("passed", False) for u in task["fail_to_pass"]}
    p2p = {u: res.get(u, {}).get("passed", False) for u in task["pass_to_pass"]}
    return {
        "run": run, "setup": cfg["name"], "task": task["id"], "repo": task["repo"],
        "size": task["size"], "solved": all(f2p.values()) and all(p2p.values()),
        "fail_to_pass": f2p, "pass_to_pass": p2p, "variant": cfg.get("variant"),
        **agent, "test_seconds": t_test.seconds, "patch_lines": patch_lines,
    }


def preflight(cfg: dict, tasks: list[dict]) -> None:
    """Stop before starting if anything a run depends on is missing (3 Dec 2026: a run
    went 8.6 h with LAYA and the SWE-bench scorer silently uninstalled)."""
    import importlib
    import urllib.request
    problems = []
    real = cfg["agent"]["cmd"][0] not in ("@oracle", "@noop")
    needed = (["laya"] if real else []) + (["swebench", "pyarrow"] if any(t.get("source") == "swebench" for t in tasks) else [])
    for mod in needed:
        try:
            importlib.import_module(mod)
        except ImportError:
            problems.append(f"python package {mod!r} is not installed (uv sync)")
    if cfg["agent"]["cmd"][0] == "@opencode":
        from . import sandbox
        if not sandbox.available():
            problems.append("bubblewrap (bwrap) is not installed; model-written code only runs sandboxed")
        try:
            sandbox.opencode()
        except Exception as e:
            problems.append(f"OpenCode: {e}")
    if real:
        for role, r in cfg["roles"].items():
            root = r["base_url"].rstrip("/").removesuffix("/v1")
            try:
                with urllib.request.urlopen(root + "/health", timeout=5) as resp:
                    ok = resp.status == 200
            except Exception as e:
                ok, why = False, type(e).__name__
            else:
                why = "not healthy"
            if not ok and not needs_health(r):
                continue  # cloud endpoints have no /health; the first call will tell
            if not ok:
                problems.append(f"role {role}: {root} is not answering ({why})")
    if problems:
        raise SystemExit("preflight failed:\n  " + "\n  ".join(problems))


def record_endpoints(cfg: dict, path: Path) -> None:
    """Which model file each role's server actually serves (llama.cpp /props), so a
    dense and an MoE run behind the same role name can't be mixed up."""
    import json
    import urllib.request
    out = {}
    for role, r in cfg["roles"].items():
        info = {"base_url": r["base_url"], "model": r["model"]}
        root = r["base_url"].rstrip("/").removesuffix("/v1")
        for ep in ("/props", "/v1/models"):
            try:
                with urllib.request.urlopen(root + ep, timeout=5) as resp:
                    data = json.load(resp)
                info[ep.strip("/")] = {k: data.get(k) for k in ("model_path", "model_alias", "n_ctx",
                                                                   "total_slots", "build_info", "data")
                                       if k in data}
            except Exception as e:  # cloud endpoints have neither; that's fine
                info[ep.strip("/")] = f"unavailable: {type(e).__name__}"
        out[role] = info
    path.write_text(json.dumps(out, indent=1))


def record_cluster(cfg: dict, path: Path, task_slots: dict | None = None) -> None:
    """The machines and servers behind this run's roles, as cluster.toml describes them
    (without ssh: no usernames in results), so results say what hardware they came from.
    `task_slots` (a run with --remote that uses other machines): how many tasks at once
    each machine ran, this one included, as the run started."""
    import json
    cluster = load_cluster() if any("server" in r for r in cfg["roles"].values()) else None
    described = describe_roles(cfg["roles"], cluster)
    if task_slots:
        described["task_slots"] = task_slots
    path.write_text(json.dumps(described, indent=1))


def run(setup_path: Path, run_name: str, repos: list[str], sizes: list[str] | None,
        limit: int | None, task_ids: list[str] | None, variant: str | None = None,
        parallel: int = 1, remote_machines: list[str] | None = None) -> None:
    """parallel > 1 runs that many tasks at once (the "busy day" test): name such runs
    apart, e.g. s2-workstation-alone-B-p4, so the report compares them.
    remote_machines (--remote): also use the task slots of the other machines in
    cluster.toml: [] = every machine that has slots, or the named ones (remote.py).
    None = this machine only."""
    cfg = load_setup(setup_path, variant)
    # Which machine a result came from: this machine's name in cluster.toml, or "local".
    try:
        cluster = load_cluster()
    except ClusterError as e:
        if remote_machines is not None:
            raise SystemExit(f"--remote: {e}")
        cluster = None
    host = cluster["local"] if cluster else "local"
    try:
        there = remote.machines(cluster, remote_machines) if remote_machines is not None else {}
    except ClusterError as e:
        raise SystemExit(f"--remote: {e}")
    if parallel < 0:
        raise SystemExit("--parallel must be 0 or more")
    if parallel == 0 and not there:
        raise SystemExit("--parallel 0 requires --remote with at least one machine that has slots")
    # Tasks at once, over all machines: --parallel here plus the other machines' slots.
    local_slots = parallel if there else max(1, parallel)
    task_slots = {host: local_slots, **there} if there else None
    at_once = sum(task_slots.values()) if there else local_slots
    tasks = [t for r in repos for t in read_jsonl(DATA / "validated" / f"{r}.jsonl")
             if t["valid"] and in_scope(t)]
    if sizes:
        tasks = [t for t in tasks if t["size"] in sizes]
    if task_ids:
        tasks = [t for t in tasks if t["id"] in task_ids]
    if limit:
        tasks = tasks[:limit]
    out = RESULTS / run_name / "results.jsonl"
    done = {r["task"] for r in read_jsonl(out)}
    tasks = [t for t in tasks if t["id"] not in done]
    preflight(cfg, tasks)
    (RESULTS / run_name).mkdir(parents=True, exist_ok=True)
    (RESULTS / run_name / "setup.toml").write_text(setup_path.read_text())
    record_endpoints(cfg, RESULTS / run_name / "endpoints.json")
    record_cluster(cfg, RESULTS / run_name / "cluster.json", task_slots)
    proxy = None
    port = None
    if cfg["roles"] and cfg["agent"]["cmd"][0] not in ("@oracle", "@noop"):
        port = _free_port()
        proxy = _start_proxy(setup_path, port, variant, cfg["roles"],
                             remote.meter_addresses(cluster) if there else None)
        # Only the meter needs the API keys. Take them out of this process's environment
        # so the agent and the tests on its code (which inherit it) never see them.
        for r in cfg["roles"].values():
            if r.get("api_key_env"):
                os.environ.pop(r["api_key_env"], None)
    try:
        concurrency = f"{at_once} at a time ({parallel} local)" if there else f"{parallel} at a time"
        print(f"{run_name}: {len(tasks)} tasks on setup {cfg['name']}, {concurrency} "
              f"({len(done)} already done)", flush=True)
        if remote_machines is not None:
            print("  --remote: " + (", ".join(f"{m} adds {n} at a time" for m, n in there.items())
                                    + " (tasks of the repos in repos.toml only)" if there else
                                    "no other machine has slots; running here only"), flush=True)
        counter = iter(range(1, len(tasks) + 1))
        streak = {"errors": 0}
        state_lock = threading.Lock()
        MAX_ERRORS_IN_A_ROW = 3

        def one(task: dict, machine: str | None = None) -> None:
            """`machine`: the other machine whose slot runs the task (--remote only)."""
            with state_lock:
                if streak["errors"] >= MAX_ERRORS_IN_A_ROW:
                    return  # stopping: something is broken, don't burn hours on it
            try:
                if machine:
                    row = remote.run_task_there(cluster, machine, cfg, run_name, task, port)
                else:
                    row = run_task(cfg, run_name, task, port)
            except remote.MachineFailed:
                raise  # not a task error: the task goes back to a slot here (remote.schedule)
            except Exception as e:
                row = {"run": run_name, "setup": cfg["name"], "task": task["id"],
                       "repo": task["repo"], "size": task["size"], "solved": False,
                       "error": str(e)[:2000]}
            row["host"] = machine or host
            row["parallel"] = at_once
            row["local_parallel"] = parallel
            row["ts"] = time.time()
            append_jsonl(out, row)
            with state_lock:
                streak["errors"] = streak["errors"] + 1 if row.get("error") else 0
                if streak["errors"] == MAX_ERRORS_IN_A_ROW:
                    print(f"STOPPING: {MAX_ERRORS_IN_A_ROW} tasks in a row ended in an error; "
                          f"last: {row['error'][:300]}", flush=True)
                idx = next(counter)
                print(f"  [{idx}/{len(tasks)}] {task['id']} {task['size']}: "
                      f"{'ERROR (not scored)' if row.get('error') else 'SOLVED' if row['solved'] else 'not solved'}",
                      flush=True)

        if there:
            remote.schedule(tasks, local_slots, there, one,
                            lambda: streak["errors"] >= MAX_ERRORS_IN_A_ROW)
        elif parallel <= 1:
            for task in tasks:
                one(task)
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=parallel) as pool:
                list(pool.map(one, tasks))
    finally:
        if proxy:
            proxy.terminate()
            proxy.wait(10)
    os.environ.pop("CLOISTER_RUN", None)

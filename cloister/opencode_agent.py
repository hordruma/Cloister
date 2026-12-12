"""Run a task with OpenCode.

Each OpenCode agent (build, plan, review) is pointed at one setup role through
the token meter. The setup's `steps` run in order in one OpenCode session.

Isolation per task:
  * config, data, state and cache dirs live under work/opencode/<run>/<task>,
    so your own OpenCode setup and history are neither used nor touched
  * the config file sits outside the repo copy, so it never shows up in the diff
  * web fetch/search are denied (no looking up the accepted PR, no code leaving
    the machine) and so is any directory outside the repo copy
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from . import sandbox
from .repos import REPOS, wants_node_modules
from .testers import changed_files, related_tests
from .util import WORK, sh
from .workspace import changed, node_modules

DEFAULT_PROMPTS = {
    # Plan plus acceptance criteria (used by step variants B and C)
    "plan": ("Read the task below and the repository. Do not edit any files. Reply with:\n"
             "1. A short, concrete plan: which files to change and how.\n"
             "2. One to five acceptance criteria: concrete, checkable statements of what must "
             "be true when the task is done.\n\n{task}"),
    "build": ("Implement the task below in this repository. Work until it is done. Do not ask "
              "questions; nobody will answer.\n\n{task}"),
    "build_after_plan": ("Implement the task, following the plan and meeting every acceptance "
                         "criterion above. Do not ask questions; nobody will answer."),
    "build_after_test": ("The repository's tests related to your change failed. Their output:\n\n"
                         "{test_output}\n\nFix the cause. Do not ask questions; nobody will answer."),
    "review": ("Review the uncommitted changes in this repository (run `git diff` and "
               "`git status`) against the task and the acceptance criteria above. List concrete "
               "bugs, missing pieces and unmet criteria. Do not edit any files."),
    "build_after_review": ("Fix every real problem the review above found. If it found none, "
                           "stop without changing anything."),
}


def _config(cfg: dict, env: dict) -> dict:
    agent_models = cfg["agent"].get("models", {})
    providers, agents = {}, {}
    for role, r in cfg["roles"].items():
        providers[f"cloister_{role}"] = {
            "npm": "@ai-sdk/anthropic" if r.get("api") == "anthropic" else "@ai-sdk/openai-compatible",
            "name": f"cloister {role} ({r.get('where', '')})",
            "options": {"baseURL": env[f"CLOISTER_URL_{role.upper()}"], "apiKey": "metered"},
            "models": {r["model"]: {"name": r["model"]}},
        }
    for oc_agent, role in agent_models.items():
        if role not in cfg["roles"]:
            raise ValueError(f"agent.models.{oc_agent} = {role!r} is not a role of this setup")
        ref = f"cloister_{role}/{cfg['roles'][role]['model']}"
        if oc_agent == "review":
            agents["review"] = {"mode": "primary", "model": ref,
                                "description": "Reviews the current change for bugs",
                                "permission": {"edit": "deny"}}
        else:
            agents[oc_agent] = {"model": ref}
    build_role = agent_models.get("build")
    if not build_role:
        raise ValueError("agent.models.build is required (which role writes the code)")
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": f"cloister_{build_role}/{cfg['roles'][build_role]['model']}",
        "provider": providers,
        "agent": agents,
        "permission": {"webfetch": "deny", "websearch": "deny", "external_directory": "deny",
                       "edit": "allow", "bash": "allow"},
        "share": "disabled",
        "autoupdate": False,
    }


def route_build_role(cfg: dict, laya_info: dict | None) -> str:
    """Which role writes the code. With route = "laya", a task whose LAYA difficulty is
    below agent.simple_below goes to agent.simple_build (default role "simple")."""
    agent = cfg["agent"]
    build = agent["models"]["build"]
    if not agent.get("route"):
        return build
    if agent["route"] != "laya":
        raise ValueError(f"unknown agent.route {agent['route']!r}")
    cut = agent.get("simple_below")
    if cut is None:
        raise ValueError("agent.simple_below (the LAYA cut-off) is not set: choose it from the "
                         "laptop-alone (S4) results with `cloister report`")
    if laya_info is None:
        raise RuntimeError("route = laya but there is no LAYA score for this task")
    return agent.get("simple_build", "simple") if laya_info["difficulty"] < cut else build


def run_opencode(cfg: dict, task_text: str, wt: Path, env: dict, run: str, sid: str,
                 laya_info: dict | None = None, related=None) -> tuple[int, str, str, dict]:
    """`related(wt, files)` runs the test step; default: Cloister's own repos."""
    build_role = route_build_role(cfg, laya_info)
    cfg = {**cfg, "agent": {**cfg["agent"], "models": {**cfg["agent"]["models"], "build": build_role}}}
    home = WORK / "opencode" / run / sid
    shutil.rmtree(home, ignore_errors=True)
    for d in ("config", "data", "state", "cache", "home"):
        (home / d).mkdir(parents=True, exist_ok=True)
    conf = home / "opencode.json"
    conf.write_text(json.dumps(_config(cfg, env), indent=1))
    # Own HOME too: the plan agent writes plan files under ~/.opencode/plan, which would
    # otherwise leak between tasks and into the host home. Toolchain caches stay shared
    # so a task does not re-download every Go module or npm package.
    caches = {**sandbox.cache_env(), "PATH": os.environ.get("PATH", "")}
    oc_env = {**env, **caches, "HOME": str(home / "home"), "OPENCODE_CONFIG": str(conf),
              "XDG_CONFIG_HOME": str(home / "config"), "XDG_DATA_HOME": str(home / "data"),
              "XDG_STATE_HOME": str(home / "state"), "XDG_CACHE_HOME": str(home / "cache")}
    log: list[str] = []
    repo = env["CLOISTER_TASK_ID"].split(":", 1)[0]
    if wants_node_modules(repo):  # repos.toml: node_modules = true (never SWE-bench: Sphinx ships a stale lockfile)
        try:
            node_modules(wt)  # so the agent (and the test step) can run JS tests
        except Exception as e:  # never fail the task over it; the agent can still work
            log.append(f"node_modules not linked: {str(e)[:300]}")
    prompts = {**DEFAULT_PROMPTS, **cfg["agent"].get("prompts", {})}
    steps = cfg["agent"].get("steps", ["build"])
    deadline = time.monotonic() + cfg["agent"]["timeout"]  # one budget for all steps
    code, session = 0, None
    info = {"steps": []}
    test_output, skip_next_build = "", False
    for i, step in enumerate(steps):
        prev = steps[i - 1] if i else None
        left = deadline - time.monotonic()
        if left <= 0:
            log.append(f"--- step {i + 1} {step}: out of time, stopped")
            info["steps"].append({"step": step, "skipped": "out of time"})
            code = code or 124
            break
        if step == "test":  # run by Cloister, not the model
            t0 = time.monotonic()
            # Cloister's own repo copies: the change as the harness sees it, which is right
            # whatever the agent did to .git (committed, deleted, `git init`)
            files = changed_files(wt) if related else changed(wt)
            res = related(wt, files) if related else related_tests(REPOS.get(repo), wt, files)
            test_output = res["output"]
            skip_next_build = res["passed"]
            info["steps"].append({"step": "test", "ran": res["ran"], "passed": res["passed"],
                                  "seconds": round(time.monotonic() - t0, 1)})
            log.append(f"--- step {i + 1} test ran={res['ran']} passed={res['passed']}\n{test_output[-3000:]}")
            continue
        if step == "build" and prev == "test" and skip_next_build:
            info["steps"].append({"step": "build", "skipped": "tests passed"})
            log.append(f"--- step {i + 1} build skipped: related tests passed")
            continue
        key = f"{step}_after_{prev}" if prev and f"{step}_after_{prev}" in prompts else step
        msg = prompts[key].format(task=task_text, test_output=test_output[-6000:]).replace("\x00", "")
        cmd = [sandbox.opencode(), "run", "--standalone", "--auto", "--archived", "--format", "json",
               "--agent", step]
        if session:
            cmd += ["--session", session]
        else:
            cmd += ["--title", f"cloister {run} {sid}"]
        cmd.append(msg)
        t0 = time.monotonic()
        # sandboxed: only the repo copy and this task's OpenCode folder are writable;
        # no sudo, no Docker, home hidden (see sandbox.py)
        p = sh(sandbox.wrap(cmd, [wt, home], wt, read_only=[WORK / "cache" / "npm"]),
               cwd=wt, env=oc_env, timeout=left, check=False)
        info["steps"].append({"step": step, "exit": p.returncode,
                              "seconds": round(time.monotonic() - t0, 1)})
        log.append(f"--- step {i + 1} {step} exit {p.returncode}\n{p.stdout[-4000:]}\n{p.stderr[-2000:]}")
        code = code or p.returncode
        if session is None:
            session = _session_id(p.stdout)
            if session is None and len(steps) > 1:
                log.append("could not find the session id; later steps skipped")
                code = code or 1
                break
    (home / "agent.log").write_text("\n".join(log))
    return code, "\n".join(log)[-3000:], build_role, info


def _session_id(stdout: str) -> str | None:
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        for k in ("sessionID", "session_id", "sessionId"):
            v = ev.get(k) if isinstance(ev, dict) else None
            if not v and isinstance(ev, dict):
                for sub in ev.values():
                    if isinstance(sub, dict) and sub.get(k):
                        v = sub[k]
            if v:
                return v
    return None

"""`cloister worker`: run one task for a `cloister run --remote` started on another machine.

Started over ssh by that machine (remote.py), in a login shell, in this machine's
Cloister folder:

    stdin   one JSON job:    {"run", "task", "setup", "laya", "meter"}
    stdout  one JSON answer: {"row": <what run_task returns>, "patch": <the agent's patch>}
    stderr  everything else

The repo copy comes from this machine's own mirror (work/mirrors), the agent, the test
step and the scoring tests run exactly as in a run started here (run.run_task), and the
copy is removed afterwards. The worker starts no meter, loads no LAYA and reads no API
keys: `setup` arrives resolved, `laya` is the score the other machine computed, `meter`
is that machine's token meter (one address per role). It needs no cluster.toml; if this
folder has one, only its [sandbox] table is read, as always (sandbox.py).

Before the agent starts, the worker checks that it can reach that meter: an agent that
cannot reach its models would only look like a task it did not solve.

Anything that goes wrong ends the worker with a non-zero exit and no answer; the other
machine then runs the task itself and stops using this one.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import urllib.parse

METER_TIMEOUT = 5   # seconds to wait for the meter to take a connection


def check_meter(meter: dict | None) -> None:
    """Open a connection to every meter address of the job; raise if one does not answer."""
    places = {(u.hostname, u.port) for u in map(urllib.parse.urlsplit, (meter or {}).values())}
    for host, port in sorted(places, key=str):
        try:
            socket.create_connection((host, port), timeout=METER_TIMEOUT).close()
        except (OSError, TypeError, ValueError) as e:
            raise RuntimeError(f"cannot reach the token meter at {host}:{port} from this machine "
                               f"({e}): is that port open on the machine the run started on?") from None


def work(job: dict) -> dict:
    from .repos import REPOS
    from .run import changed_lines, run_task
    from .util import WORK
    task = job["task"]
    if task.get("source") == "swebench" or task["repo"] not in REPOS:
        raise RuntimeError(f"{task['id']}: repo {task['repo']!r} is not in this machine's repos.toml "
                           f"(`cloister cluster prepare` copies it here)")
    mirror = WORK / "mirrors" / f"{task['repo']}.git"
    if not mirror.exists():   # never cloned from here: the mirror is copied from the other machine
        raise RuntimeError(f"{task['id']}: no mirror at {mirror} "
                           f"(`cloister cluster prepare` copies the mirrors here)")
    check_meter(job["meter"])
    patches = []

    def keep(run: str, task: dict, patch: str) -> int:   # sent back, not saved here
        patches.append(patch)
        return changed_lines(patch)

    row = run_task(job["setup"], job["run"], task, None, meter=job["meter"], laya=job["laya"],
                   keep_patch=keep)
    return {"row": row, "patch": patches[0]}


def main() -> None:
    # Stdout carries the answer and nothing else: whatever this process or a child writes
    # to stdout meanwhile goes to stderr.
    sys.stdout.flush()
    answer_fd = os.dup(1)
    os.dup2(2, 1)
    stdout, sys.stdout = sys.stdout, sys.stderr
    try:
        answer = json.dumps(work(json.load(sys.stdin)))
    finally:
        sys.stdout = stdout
        os.dup2(answer_fd, 1)
        os.close(answer_fd)
    sys.stdout.write(answer + "\n")
    sys.stdout.flush()

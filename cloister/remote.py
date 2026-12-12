"""Task slots on the other machines of the cluster: `cloister run ... --remote`.

The machine `cloister run` starts on stays in charge: it owns the task queue, the LAYA
score, the token meter, the API keys and the results. A machine in cluster.toml with
`slots = N` (and `dir`, where Cloister is checked out on it) adds N slots. A slot runs one
task's agent and tests on that machine, in the same sandbox, and sends the result back:

    ssh <options> <machine> "bash -lc 'cd <dir> && uv run cloister worker'"
                                                    job on stdin, answer on stdout

A login shell, so that tools the machine's ~/.profile puts on the PATH (uv, node, go,
dotnet under ~/.local/bin) are found; the ssh options are SSH_OPTIONS below.

The job and the answer are one JSON object each (see `run_task_there` and worker.py). The
agent on the other machine reaches the models through this machine's token meter, which
for such a run also listens on this machine's cluster addresses.

Only tasks of the repos in repos.toml go to another machine; SWE-bench tasks stay here
(their Docker images are only here). `cloister cluster prepare <machine>` (prepare.py)
gets a machine ready.
"""
from __future__ import annotations

import bisect
import json
import re
import shlex
import subprocess
import threading

from .cluster import ClusterError, addresses, is_local, shell_dir, slots
from .repos import REPOS

WORKER_COMMAND = "uv run cloister worker"
# Every ssh call for task slots (the worker, cluster prepare): never ask for a password
# (a missing key fails at once), and notice a dead link in about a minute, not in hours.
SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]


def ssh_argv(target: str, command: str) -> list[str]:
    """`command` on the other machine, in a login shell (it reads ~/.profile)."""
    return ["ssh", *SSH_OPTIONS, target, "bash -lc " + shlex.quote(command)]


def ssh_line(target: str, command: str) -> str:
    """ssh_argv as one line to type here (for --dry-run and messages)."""
    escaped = re.sub(r'([\\"$`])', r"\\\1", ssh_argv(target, command)[-1])
    return f'ssh {" ".join(SSH_OPTIONS)} {shlex.quote(target)} "{escaped}"'


class MachineFailed(Exception):
    """A task could not be run on another machine for a reason that lies with the machine
    (ssh failed, the worker ended without an answer, the answer could not be read). Not a
    task error: the task goes back to a slot here."""


def machines(cluster: dict, names: list[str]) -> dict[str, int]:
    """The other machines this run uses and their slots, in file order. No names = every
    other machine that has slots; named machines must be other machines with slots."""
    for name in names:
        if name not in cluster["machines"]:
            raise ClusterError(f"unknown machine {name!r}; {cluster['path']} has "
                               f"{', '.join(cluster['machines'])}")
        if is_local(cluster, name):
            raise ClusterError(f"{name} is this machine; its slots are --parallel")
        if not slots(cluster, name):
            raise ClusterError(f"machine {name} has no slots in {cluster['path']} (slots = N, and dir)")
    return {name: slots(cluster, name) for name in cluster["machines"]
            if not is_local(cluster, name) and slots(cluster, name) and (not names or name in names)}


def can_run_there(task: dict) -> bool:
    """Only tasks of the repos in repos.toml: a SWE-bench task needs its Docker image,
    and those are only on the machine the run started on."""
    return task.get("source") != "swebench" and task["repo"] in REPOS


def meter_addresses(cluster: dict) -> list[str]:
    """This machine's cluster addresses: where the meter also listens in a run that uses
    other machines, next to 127.0.0.1."""
    return addresses(cluster["machines"][cluster["local"]])


# --- one task on another machine ---------------------------------------------------------

def _ssh(target: str, command: str, stdin: str) -> tuple[int, str, str]:
    p = subprocess.run(ssh_argv(target, command), input=stdin, capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def send(cluster: dict, machine: str, job: dict) -> dict:
    """Run one job on a machine's worker and return its answer: {"row": ..., "patch": ...}."""
    command = f"cd {shell_dir(cluster, machine)} && {WORKER_COMMAND}"
    try:
        code, out, err = _ssh(cluster["machines"][machine]["ssh"], command, json.dumps(job))
    except OSError as e:
        raise MachineFailed(f"ssh could not be started: {e}") from None
    try:
        answer = json.loads(out)
        row, patch = answer["row"], answer["patch"]
        if not isinstance(row, dict) or not isinstance(patch, str) or row.get("task") != job["task"]["id"]:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        last = (err.strip().splitlines() or ["no message"])[-1][:300]
        what = f"exit {code} without a result" if code else "its answer could not be read"
        raise MachineFailed(f"{what}: {last}") from None
    return answer


def run_task_there(cluster: dict, machine: str, cfg: dict, run: str, task: dict,
                   port: int | None) -> dict:
    """One task on another machine's slot; returns the row run_task returns for a task
    here. LAYA scores the task here, the patch is saved here; the agent there is given the
    meter on this machine's (first) cluster address."""
    from .run import laya_score, meter_urls, safe_id, save_patch
    job = {"run": run, "task": task, "setup": cfg, "laya": laya_score(cfg, task),
           "meter": meter_urls(cfg["roles"], run, safe_id(task["id"]),
                               meter_addresses(cluster)[0], port) if port else None}
    answer = send(cluster, machine, job)
    save_patch(run, task, answer["patch"])
    return answer["row"]


# --- the queue ----------------------------------------------------------------------------

class Queue:
    """The run's one task queue. A slot here takes the first task; a slot on another
    machine takes the first task that can run there. A task given back by a machine that
    failed returns to its place in the queue, for a slot here only."""

    def __init__(self, tasks: list[dict], can_run_there=can_run_there):
        self._waiting = list(enumerate(tasks))   # (place, task), in order
        self._here_only: set[int] = set()        # places of tasks that were given back
        self._away = 0                           # tasks out on other machines: may come back
        self._can = can_run_there
        self._cv = threading.Condition()
        self.retired: dict[str, str] = {}        # machine -> why it is out of use

    def take_here(self, stopped=lambda: False):
        """The next task for a slot here, or None when there will be no more."""
        with self._cv:
            while True:
                if stopped():
                    return None
                if self._waiting:
                    return self._waiting.pop(0)
                if not self._away:
                    return None
                self._cv.wait()   # a task that is away may still be given back

    def take_there(self, machine: str, stopped=lambda: False):
        """The next task for a slot on `machine`, or None when there will be no more."""
        with self._cv:
            if stopped() or machine in self.retired:
                return None
            for i, (place, task) in enumerate(self._waiting):
                if place not in self._here_only and self._can(task):
                    self._away += 1
                    return self._waiting.pop(i)
            return None

    def came_back(self) -> None:
        """A task that was away is finished (it has its result)."""
        with self._cv:
            self._away -= 1
            self._cv.notify_all()

    def give_back(self, entry, machine: str, why: str) -> bool:
        """`machine` failed on this task: the task waits again, for a slot here, and the
        machine is out of use. True if this is what took the machine out of use."""
        with self._cv:
            first = machine not in self.retired
            self.retired.setdefault(machine, why)
            self._here_only.add(entry[0])
            bisect.insort(self._waiting, entry, key=lambda e: e[0])
            self._away -= 1
            self._cv.notify_all()
            return first


def schedule(tasks: list[dict], here: int, there: dict[str, int], one, stopped,
             say=lambda line: print(line, flush=True)) -> None:
    """Run the tasks on `here` slots on this machine and `there[machine]` slots on each
    other machine. `one(task)` runs a task here, `one(task, machine)` on another machine
    (raising MachineFailed if the machine let it down); both write the result themselves.
    `stopped()` is true once the run is giving up."""
    from concurrent.futures import ThreadPoolExecutor
    queue = Queue(tasks)

    def slot_here() -> None:
        while (entry := queue.take_here(stopped)) is not None:
            one(entry[1])

    def slot_there(machine: str) -> None:
        while (entry := queue.take_there(machine, stopped)) is not None:
            try:
                one(entry[1], machine)
            except MachineFailed as e:
                if queue.give_back(entry, machine, str(e)):
                    say(f"  machine {machine} FAILED ({e}): not used for the rest of this run; "
                        f"{entry[1]['id']} goes back to a slot here")
                else:
                    say(f"  machine {machine} (already out of use) also failed on "
                        f"{entry[1]['id']}: it goes back to a slot here")
            except BaseException:
                queue.came_back()
                raise
            else:
                queue.came_back()

    with ThreadPoolExecutor(max_workers=max(1, here + sum(there.values()))) as pool:
        slots_ = [pool.submit(slot_here) for _ in range(here)]
        slots_ += [pool.submit(slot_there, m) for m, n in there.items() for _ in range(n)]
        for slot in slots_:
            slot.result()
    # With --parallel 0 (here == 0), drain any tasks that could not run remotely
    # (SWE-bench or tasks returned by a failed remote machine) locally instead of dropping them.
    if here == 0 and not stopped():
        slot_here()

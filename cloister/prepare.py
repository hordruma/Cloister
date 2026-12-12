"""`cloister cluster prepare <machine>`: get a machine ready to run tasks for
`cloister run --remote` (remote.py), over ssh and rsync, never with sudo.

  1. copies the code (the files git tracks here) to the machine's `dir` (cluster.toml)
  2. runs `uv sync` there
  3. copies repos.toml and the repo mirrors (work/mirrors) there
  4. reports what the tasks need there, next to this machine's versions: bwrap, git, uv,
     the OpenCode binary, go, node, npm, dotnet. Every difference is flagged: a different
     OpenCode or toolchain version makes the results of the two machines incomparable.

It installs nothing but the Python packages of step 2; what is missing is printed.
Every command on the machine runs in a login shell over ssh (remote.ssh_argv), which is
also how a task's worker is started: a tool counts if the machine's ~/.profile puts it
on the PATH. rsync uses the same ssh options.
"""
from __future__ import annotations

import shlex
import subprocess

from . import sandbox
from .cluster import ClusterError, is_local, load_cluster, shell_dir
from .remote import SSH_OPTIONS, ssh_argv, ssh_line
from .repos import repos_file
from .util import ROOT, WORK

OPENCODE_THERE = ("\"$(uv run python -c 'from cloister import sandbox; print(sandbox.opencode())')\""
                  " --version")
# What the tasks need on a machine, and the command that prints its version.
CHECKS = [("bwrap", "bwrap --version"), ("git", "git --version"), ("uv", "uv --version"),
          ("opencode", OPENCODE_THERE), ("go", "go version"), ("node", "node --version"),
          ("npm", "npm --version"), ("dotnet", "dotnet --version")]


RSYNC = "rsync -a -e " + shlex.quote("ssh " + " ".join(SSH_OPTIONS))


def _rsync_dir(cluster: dict, machine: str) -> str:
    """The machine's `dir` as rsync takes it: a path under the home folder is relative."""
    d = cluster["machines"][machine]["dir"].rstrip("/")
    return d[2:] if d.startswith("~/") else d


def copy_steps(cluster: dict, machine: str) -> list[tuple[str, str]]:
    """Steps 1 to 3 in order, as (where, command): where is "there" (a shell command for
    the machine), "here" (a shell command for this machine), or "skip" (a note)."""
    d = shell_dir(cluster, machine)
    target = cluster["machines"][machine]["ssh"] + ":" + _rsync_dir(cluster, machine)
    root, repos, mirrors = shlex.quote(str(ROOT)), repos_file(), WORK / "mirrors"
    steps = [("there", f"mkdir -p {d}/work/mirrors"),
             ("here", f"git -C {root} ls-files -z | {RSYNC} --from0 --files-from=- {root}/ "
                      f"{shlex.quote(target + '/')}"),
             ("there", f"cd {d} && uv sync")]
    if repos.exists():
        steps.append(("here", f"{RSYNC} {shlex.quote(str(repos))} {shlex.quote(target + '/repos.toml')}"))
    else:
        steps.append(("skip", f"no repos.toml here ({repos}): nothing to copy, and no task can run there"))
    if mirrors.is_dir():
        # without what versions before 4 Dec 2026 left in the mirrors: worktree records
        # (they name repo copies of this machine) and lock files
        steps.append(("here", f"{RSYNC} --exclude='/*/worktrees/' --exclude='/*.lock' {shlex.quote(str(mirrors))}/ "
                              f"{shlex.quote(target + '/work/mirrors/')}"))
    else:
        steps.append(("skip", f"no mirrors here ({mirrors}): nothing to copy"))
    return steps


def _run_here(command: str) -> int:
    return subprocess.run(["bash", "-o", "pipefail", "-c", command]).returncode


def _run_there(target: str, command: str) -> int:
    return subprocess.run(ssh_argv(target, command)).returncode


def _version(p: subprocess.CompletedProcess) -> str | None:
    lines = [line.strip() for line in p.stdout.splitlines() if line.strip()]
    return lines[0] if p.returncode == 0 and lines else None


def version_here(name: str, command: str) -> str | None:
    if name == "opencode":   # the binary a task here would use (sandbox.py)
        try:
            return _version(subprocess.run([sandbox.opencode(), "--version"], capture_output=True, text=True))
        except Exception:
            return None
    return _version(subprocess.run(command, shell=True, capture_output=True, text=True, cwd=ROOT))


def version_there(target: str, d: str, command: str) -> str | None:
    return _version(subprocess.run(ssh_argv(target, f"cd {d} && {command}"), capture_output=True, text=True))


def compare(machine: str, here: str, versions: list[tuple[str, str | None, str | None]]) -> tuple[list[str], bool]:
    """The report for (name, version there, version here) rows, and whether all is well."""
    width = max(len(there or "-") for _, there, _ in versions)
    lines = [f"{machine}, next to this machine ({here}):"]
    missing, different = [], []
    for name, there, mine in versions:
        if there is None and mine is None:
            note = "on neither machine"
        elif there is None:
            note = "MISSING"
            missing.append(name)
        elif there != mine:
            note = "DIFFERENT"
            different.append(name)
        else:
            note = "same"
        lines.append(f"  {name:<9} {there or '-':<{width}}   here: {mine or '-'}   {note}")
    if missing:
        lines.append(f"Missing on {machine}: {', '.join(missing)}. Install there (cloister installs nothing), "
                     f"where a login shell finds it (on the PATH that ~/.profile sets).")
    if different:
        lines.append(f"Different on {machine}: {', '.join(different)}. A different OpenCode or toolchain "
                     f"version makes results from the two machines incomparable.")
    if not missing and not different:
        lines.append(f"{machine} has what the tasks need, in the same versions as this machine.")
    return lines, not missing and not different


def prepare(machine: str, dry_run: bool = False) -> None:
    try:
        cluster = load_cluster()
        if machine not in cluster["machines"]:
            raise ClusterError(f"unknown machine {machine!r}; {cluster['path']} has "
                               f"{', '.join(cluster['machines'])}")
        if is_local(cluster, machine):
            raise ClusterError(f"{machine} is this machine (it has no ssh); prepare is for the others")
        if "dir" not in cluster["machines"][machine]:
            raise ClusterError(f"machine {machine} has no dir in {cluster['path']}: where Cloister "
                               f"goes on it, e.g. dir = \"~/cloister\"")
    except ClusterError as e:
        raise SystemExit(f"cluster: {e}")
    target, d = cluster["machines"][machine]["ssh"], shell_dir(cluster, machine)
    for where, command in copy_steps(cluster, machine):
        line = ssh_line(target, command) if where == "there" else command
        if where == "skip":
            print(f"# {command}")
        elif dry_run:
            print(line)
        elif (_run_there(target, command) if where == "there" else _run_here(command)) != 0:
            raise SystemExit(f"prepare {machine}: this step failed, nothing after it was done:\n  {line}")
    if dry_run:
        print("# then compare what each of these prints there with what it prints here:")
        for _, command in CHECKS:
            print(ssh_line(target, f"cd {d} && {command}"))
        return
    lines, ready = compare(machine, cluster["local"],
                           [(name, version_there(target, d, command), version_here(name, command))
                            for name, command in CHECKS])
    print("\n".join(lines))
    if not ready:
        raise SystemExit(1)

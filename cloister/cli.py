"""Cloister: benchmark local and cloud LLM setups across one or more machines."""
from __future__ import annotations

import argparse
from pathlib import Path

from . import __version__
from .repos import REPOS, no_repos_hint


def main() -> None:
    ap = argparse.ArgumentParser(prog="cloister", description=__doc__)
    ap.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    repos = list(REPOS)

    m = sub.add_parser("mine", help="list accepted PRs/commits as candidate tasks")
    m.add_argument("repos", nargs="*", default=repos)

    v = sub.add_parser("validate", help="keep candidates whose tests go fail -> pass")
    v.add_argument("repos", nargs="*", default=repos)
    v.add_argument("--per-size", type=int, help="validate a sample of N per size bucket")
    v.add_argument("--seed", type=int, default=7)

    r = sub.add_parser("run", help="run validated tasks on one setup")
    r.add_argument("setup", type=Path)
    r.add_argument("--name", help="run name (default: setup name, plus -B/-C)")
    r.add_argument("--variant", help="step variant from the setup's [agent.variants], e.g. B or C")
    r.add_argument("--repos", nargs="*", default=repos)
    r.add_argument("--sizes", nargs="*", choices=["small", "medium", "large"])
    r.add_argument("--limit", type=int)
    r.add_argument("--task", nargs="*", dest="tasks")
    r.add_argument("--parallel", type=int, default=1,
                   help="run N tasks at once on this machine (0 with --remote to run on remote machines only); "
                        "give busy-day runs their own --name")
    r.add_argument("--remote", nargs="*", metavar="MACHINE",
                   help="also run tasks on the other machines in cluster.toml that have slots "
                        "(all of them, or only the named ones)")

    sub.add_parser("worker", help="run one task for a `cloister run --remote` on another machine "
                                  "(started by it over ssh: job on stdin, answer on stdout)")

    rs = sub.add_parser("rescore", help="re-score saved SWE-bench patches, fill LAYA scores, drop errored results")
    rs.add_argument("run")

    sub.add_parser("swebench-tasks", help="fetch the SWE-bench Verified mini tasks (50)")

    p = sub.add_parser("report", help="compare runs")
    p.add_argument("runs", nargs="*")

    c = sub.add_parser("cluster", help="start, stop or show the model servers described in cluster.toml; "
                                       "prepare a machine for `run --remote`")
    csub = c.add_subparsers(dest="action", required=True)
    for action in ("start", "stop"):
        ca = csub.add_parser(action, help=f"{action} one server (container cluster-<server>) on its machine")
        ca.add_argument("server")
        ca.add_argument("--dry-run", action="store_true", help="print the commands instead of running them")
    cs = csub.add_parser("status", help="per machine: the cluster-* containers and GPU memory")
    cs.add_argument("--dry-run", action="store_true", help="print the commands instead of running them")
    cp = csub.add_parser("prepare", help="get a machine ready to run tasks for `cloister run --remote`: copy the "
                                         "code, repos.toml and the mirrors to its dir, then report what is missing")
    cp.add_argument("machine")
    cp.add_argument("--dry-run", action="store_true", help="print the commands instead of running them")

    a = ap.parse_args()
    for name in getattr(a, "repos", []) or []:
        if name not in REPOS and not (a.cmd == "run" and name == "SWE-bench-mini"):
            ap.error(f"unknown repo {name!r}; choose from {repos}" if REPOS
                     else f"unknown repo {name!r}: {no_repos_hint()}")
    if a.cmd == "run" and not a.repos:
        ap.error(no_repos_hint() + " Or pass --repos SWE-bench-mini.")
    if a.cmd == "mine":
        from .mine import mine
        mine(a.repos)
    elif a.cmd == "validate":
        from .validate import validate
        validate(a.repos, a.per_size, a.seed)
    elif a.cmd == "run":
        from .run import run
        from .setups import load_setup
        name = a.name or load_setup(a.setup, a.variant)["name"]
        run(a.setup, name, a.repos, a.sizes, a.limit, a.tasks, a.variant, a.parallel, a.remote)
    elif a.cmd == "worker":
        from .worker import main as worker_main
        worker_main()
    elif a.cmd == "rescore":
        from .rescore import rescore
        rescore(a.run)
    elif a.cmd == "swebench-tasks":
        from .swebench import fetch_tasks
        fetch_tasks()
    elif a.cmd == "cluster" and a.action == "prepare":
        from .prepare import prepare
        prepare(a.machine, a.dry_run)
    elif a.cmd == "cluster":
        from .cluster import main as cluster_main
        cluster_main(a.action, getattr(a, "server", None), a.dry_run)
    elif a.cmd == "report":
        from .report import report
        print(report(a.runs or None))


if __name__ == "__main__":
    main()

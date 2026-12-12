"""Isolated copies of the source repos.

Never touches your working repo clones: each source repo is mirrored into
work/mirrors/, and every task runs in its own throwaway copy under work/wt/.

A copy is its own git repository (4 Dec 2026): `.git` is a directory inside the copy
and holds the history up to the commit the copy is made at, nothing later. So git works
inside the sandbox, which cannot see the mirror, and the agent can use it freely without
being able to read the accepted change. Before that a copy was a linked worktree of the
mirror: inside the sandbox every git command failed, and with it every scoring test
that calls git.

The harness does not rely on that `.git`. Next to each copy, outside it, sits a git
directory of its own (`<copy>.git`) that reads its objects from the mirror. Through it
the harness takes later commits from the mirror (the accepted tests, the accepted change)
and works out what the agent changed, whatever the agent did to `.git`.
"""
from __future__ import annotations

import fcntl
import hashlib
import shutil
from pathlib import Path

from .repos import RepoSpec
from .util import WORK, git, sh

GH_CRED = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
# Who the agent's own commits and stashes are by: in the sandbox git finds no identity
# (the home directory is hidden) and would refuse to commit.
IDENTITY = {"user.name": "Cloister agent", "user.email": "agent@cloister.invalid"}


def mirror(spec: RepoSpec, refresh: bool = False) -> Path:
    path = WORK / "mirrors" / f"{spec.name}.git"
    url = f"https://github.com/{spec.github}.git"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        sh(["git", *GH_CRED, "clone", "--mirror", url, str(path)], timeout=1800)
    elif refresh:
        sh(["git", *GH_CRED, "-C", str(path), "fetch", "--prune", "origin"], timeout=1800)
    return path


def copy(spec: RepoSpec, sha: str, label: str) -> Path:
    """A fresh copy of the repo at commit `sha`: a git repository of its own with the
    history up to `sha` and no later commit, no remote and no tags. Only reads the mirror."""
    mir = mirror(spec)
    path = WORK / "wt" / spec.name / label
    remove_copy(path)
    path.mkdir(parents=True)
    sh(["git", "init", "-q", str(path)])
    # Exactly this commit and what it is built on. Protocol 2 hands out a commit by its
    # id, so the mirror needs no setting for this and is never written.
    git(path, "-c", "protocol.version=2", "fetch", "-q", "--no-tags", str(mir), sha)
    git(path, "checkout", "-q", "--detach", sha)
    (path / ".git" / "FETCH_HEAD").unlink()  # names the mirror's path
    for key, value in IDENTITY.items():
        git(path, "config", key, value)
    # The harness's own git directory for this copy: the mirror's objects, the copy's
    # commit as HEAD, and the index exactly as the checkout left it.
    own = _own(path)
    sh(["git", "init", "-q", "--bare", str(own)])
    (own / "objects" / "info" / "alternates").write_text(f"{mir / 'objects'}\n")
    sh(["git", f"--git-dir={own}", "update-ref", "--no-deref", "HEAD", sha])
    shutil.copy2(path / ".git" / "index", own / "index")
    return path


def remove_copy(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
    shutil.rmtree(_own(path), ignore_errors=True)


def _own(wt: Path) -> Path:
    """The harness's git directory for the copy `wt`: next to it, never inside, so the
    sandbox does not show it and the agent cannot change it."""
    return wt.with_name(wt.name + ".git")


def _own_git(wt: Path, *args: str) -> str:
    return sh(["git", f"--git-dir={_own(wt)}", f"--work-tree={wt}", *args], cwd=wt).stdout


def patch(wt: Path) -> str:
    """What the agent changed: the copy's files against the commit the copy was made at
    (ignored files and node_modules left out). Does not read the copy's `.git`, so it is
    the same whether the agent committed, switched branches, or deleted or replaced it."""
    _own_git(wt, "add", "-A")
    _own_git(wt, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "node_modules")  # never part of a patch
    return _own_git(wt, "diff", "--cached", "HEAD")


def changed(wt: Path) -> list[str]:
    """The files of that change that exist in the copy (for the test step)."""
    _own_git(wt, "add", "-A")
    names = _own_git(wt, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD")
    return [p for p in names.split("\0")
            if p and not p.startswith("node_modules") and (wt / p).exists()]


def overlay(wt: Path, src_sha: str, paths: list[str]) -> None:
    """Make `paths` in the copy match commit `src_sha` (deleting files absent there).
    The commit is read from the mirror: the copy's own repository may not have it."""
    for p in paths:
        exists = sh(["git", f"--git-dir={_own(wt)}", "cat-file", "-e", f"{src_sha}:{p}"],
                    check=False).returncode == 0
        target = wt / p
        if exists:
            _own_git(wt, "checkout", src_sha, "--", p)
        elif target.exists():
            target.unlink()


def prune_empty_dirs(wt: Path) -> None:
    """Remove directories left empty in the copy. Git does not track empty directories,
    so a checkout of the same change would not have them, and a test may assert that
    (seen 4 Dec 2026: a file's deletion left its folder behind and the oracle failed)."""
    import os
    for root, dirs, files in os.walk(wt, topdown=False):
        here = Path(root)
        rel = here.relative_to(wt).parts
        if here == wt or ".git" in rel or "node_modules" in rel:
            continue
        if not any(here.iterdir()):
            here.rmdir()


def node_modules(wt: Path, subdir: str = ".") -> None:
    """Link a cached node_modules for this lockfile, installing it once per lockfile hash."""
    proj = wt / subdir
    lock = proj / "package-lock.json"
    if not lock.exists() or (proj / "node_modules").exists() or (proj / "node_modules").is_symlink():
        return
    key = hashlib.sha256(lock.read_bytes() + (proj / "package.json").read_bytes()).hexdigest()[:16]
    cache = WORK / "cache" / "npm" / key
    cache.mkdir(parents=True, exist_ok=True)
    with open(cache / ".lock", "w") as lk:  # one install per lockfile, across threads and processes
        fcntl.flock(lk, fcntl.LOCK_EX)
        if not (cache / "node_modules").exists():
            shutil.copy(proj / "package.json", cache / "package.json")
            shutil.copy(lock, cache / "package-lock.json")
            # sandboxed: an agent may have changed the lockfile, and npm runs install scripts
            from . import sandbox
            sh(sandbox.wrap(["npm", "ci", "--no-audit", "--no-fund", "--loglevel=error"], [cache], cache),
               cwd=cache, timeout=3600, env={**sandbox.cache_env(), "HOME": "/tmp"})
    # A real node_modules per repo copy, linking each cached package: tools like Vite write
    # temp files into node_modules, while the shared packages stay read-only in the sandbox
    # (so one task's agent cannot tamper with packages later tasks use).
    nm = proj / "node_modules"
    nm.mkdir()
    for entry in (cache / "node_modules").iterdir():
        if entry.name.startswith(".") and entry.name not in (".bin", ".package-lock.json"):
            continue  # tool caches/temp dirs (.vite, .vite-temp, .cache): fresh per repo copy
        (nm / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())

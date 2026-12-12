"""A repo copy is its own git repository, without the accepted change in it, and the
harness never relies on what the agent does to it. Tiny throwaway repos only."""
import re
import subprocess
from types import SimpleNamespace

import pytest

from cloister import repos, run, sandbox, testers, util, validate, workspace

TINY = repos.RepoSpec(name="tiny", github="example/tiny", source="commits",
                      test_file=re.compile(r"_test\.go$"), runners=((re.compile(r"_test\.go$"), "go"),))


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def _fails(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True).returncode != 0


def _commit(src, message):
    _git(src, "add", "-A")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", message)
    return _git(src, "rev-parse", "HEAD").strip()


@pytest.fixture
def tiny(tmp_path, monkeypatch):
    """work/mirrors/tiny.git with four commits: first, base, head (the accepted change:
    a.txt says two, tool.sh is new and executable, gone.txt is deleted, a_test.go is its
    test and old_test.go is dropped) and one later commit; a branch and a tag sit on the
    later ones, as in a real mirror."""
    work = tmp_path / "work"
    for module in (util, run, workspace):
        monkeypatch.setattr(module, "WORK", work)
    monkeypatch.setitem(repos.REPOS, "tiny", TINY)
    monkeypatch.setenv("CLOISTER_CLUSTER", str(tmp_path / "no-cluster.toml"))
    staged = []   # testers.stage runs git in the sandbox: only the tests marked for it do that
    monkeypatch.setattr(run, "stage", staged.append)
    monkeypatch.setattr(validate, "stage", staged.append)
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q")
    (src / ".gitignore").write_text("*.log\n")
    (src / "a.txt").write_text("zero\n")
    first = _commit(src, "first")
    (src / "a.txt").write_text("one\n")
    (src / "gone.txt").write_text("going\n")
    (src / "old_test.go").write_text("package old\n")
    base = _commit(src, "base")
    (src / "a.txt").write_text("two\n")
    (src / "a_test.go").write_text("package a\n")
    (src / "tool.sh").write_text("#!/bin/sh\n")
    (src / "tool.sh").chmod(0o755)
    (src / "gone.txt").unlink()
    (src / "old_test.go").unlink()
    head = _commit(src, "accepted")
    _git(src, "tag", "v1")
    (src / "a.txt").write_text("three\n")
    later = _commit(src, "later")
    _git(src, "branch", "next")
    mir = work / "mirrors" / "tiny.git"
    mir.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", "--mirror", str(src), str(mir)], check=True)
    task = {"id": "tiny:c1", "repo": "tiny", "title": "Change", "body": "Make a.txt say two.",
            "base": base, "head": head, "test_files": ["a_test.go", "old_test.go"],
            "runnable_tests": ["a_test.go"], "units": {"go": ["."]}, "fail_to_pass": ["."],
            "pass_to_pass": [], "size": "small", "code_lines": 1, "valid": True}
    return SimpleNamespace(work=work, mirror=mir, first=first, base=base, head=head, later=later, task=task,
                           staged=staged)


def _objects(repo):
    out = _git(repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
    return set(out.split())


# ---- the copy -----------------------------------------------------------------

def test_copy_is_a_git_repository_of_its_own(tiny):
    wt = workspace.copy(TINY, tiny.base, "run-x-1")
    assert (wt / ".git").is_dir() and not (wt / ".git").is_symlink()
    assert _git(wt, "rev-parse", "HEAD").strip() == tiny.base
    assert _git(wt, "status", "--porcelain") == ""
    assert (wt / "a.txt").read_text() == "one\n" and not (wt / "a_test.go").exists()
    # nothing in it leads to the mirror: not the config, not a leftover of the fetch
    assert _git(wt, "remote") == ""
    assert "remote" not in (wt / ".git" / "config").read_text()
    for f in (wt / ".git").rglob("*"):
        if f.is_file() and "objects" not in f.relative_to(wt).parts:
            assert str(tiny.mirror) not in f.read_text(errors="replace"), f
    assert not (wt / ".git" / "objects" / "info" / "alternates").exists()
    # and the mirror was only read
    assert not (tiny.mirror / "worktrees").exists()
    assert "uploadpack" not in (tiny.mirror / "config").read_text()


def test_copy_has_no_history_after_its_commit(tiny):
    wt = workspace.copy(TINY, tiny.base, "run-x-1")
    assert _fails(wt, "cat-file", "-e", tiny.head)
    assert _fails(wt, "cat-file", "-e", tiny.later)
    ancestors = set(_git(tiny.mirror, "rev-list", tiny.base).split())
    assert ancestors == {tiny.base, tiny.first}
    assert set(_git(wt, "log", "--all", "--format=%H").split()) == ancestors
    # no branch or tag, and not one object that is not part of the base's history
    assert _git(wt, "for-each-ref") == ""
    assert _objects(wt) == set(_git(tiny.mirror, "rev-list", "--objects", "--no-object-names", tiny.base).split())
    # the accepted file contents are in the mirror, not in the copy
    two = _git(tiny.mirror, "rev-parse", f"{tiny.head}:a.txt").strip()
    assert _fails(wt, "cat-file", "-e", two)


def test_copy_made_at_head_has_history_up_to_head(tiny):
    wt = workspace.copy(TINY, tiny.head, "validate-c1")
    assert _git(wt, "rev-parse", "HEAD").strip() == tiny.head
    assert set(_git(wt, "log", "--all", "--format=%H").split()) == {tiny.head, tiny.base, tiny.first}
    assert _fails(wt, "cat-file", "-e", tiny.later)
    assert (wt / "a.txt").read_text() == "two\n" and (wt / "a_test.go").exists()


def test_copy_replaces_an_earlier_one_and_remove_leaves_nothing(tiny):
    wt = workspace.copy(TINY, tiny.base, "run-x-1")
    (wt / "junk.txt").write_text("x\n")
    assert workspace.copy(TINY, tiny.base, "run-x-1") == wt
    assert not (wt / "junk.txt").exists()
    workspace.remove_copy(wt)
    assert list(wt.parent.iterdir()) == []


@pytest.mark.skipif(not sandbox.available(), reason="needs bubblewrap")
def test_git_works_inside_the_sandbox(tiny):
    wt = workspace.copy(TINY, tiny.base, "run-x-1")

    def inside(*cmd):  # the way every test on model-written code runs
        return testers.sh(list(cmd), cwd=wt, check=False)

    # the sandbox shows neither the mirror nor the harness's own git directory
    assert inside("ls", str(tiny.mirror)).returncode != 0
    assert inside("ls", str(workspace._own(wt))).returncode != 0
    status = inside("git", "status", "--porcelain")
    assert (status.returncode, status.stdout) == (0, "")
    assert inside("git", "ls-files").stdout.split() == [".gitignore", "a.txt", "gone.txt", "old_test.go"]
    assert inside("sh", "-c", "echo two > a.txt && echo new > b.txt").returncode == 0
    assert "+two" in inside("git", "diff").stdout
    assert sorted(inside("git", "ls-files", "-co", "--exclude-standard").stdout.split()) == [
        ".gitignore", "a.txt", "b.txt", "gone.txt", "old_test.go"]
    assert inside("git", "stash").returncode == 0 and (wt / "a.txt").read_text() == "one\n"
    assert inside("git", "stash", "pop").returncode == 0 and (wt / "a.txt").read_text() == "two\n"
    assert inside("git", "add", "-A").returncode == 0
    commit = inside("git", "commit", "-q", "-m", "work")
    assert commit.returncode == 0, commit.stderr
    assert inside("git", "status", "--porcelain").stdout == ""
    assert len(inside("git", "log", "--oneline").stdout.splitlines()) == 3  # first, base, work
    # still nothing of the accepted change to find
    assert inside("git", "cat-file", "-e", tiny.head).returncode != 0
    assert inside("git", "log", "--all", "--format=%s").stdout.split() == ["work", "base", "first"]


@pytest.mark.skipif(not sandbox.available(), reason="needs bubblewrap")
def test_scoring_tests_see_an_index_that_matches_the_files(tiny):
    """A scoring test that lists files with `git ls-files` must not get a file the change
    deleted (seen 4 Dec 2026: the accepted change itself failed two tasks that way)."""
    def listed(wt):
        return sorted(testers.sh(["git", "ls-files"], cwd=wt, check=False).stdout.split())

    accepted = sorted(_git(tiny.mirror, "ls-tree", "-r", "--name-only", tiny.head).split())
    wt = workspace.copy(TINY, tiny.base, "run-x-1")
    run._builtin_agent("@oracle", tiny.task, wt)
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "x.js").write_text("1\n")
    workspace.overlay(wt, tiny.head, tiny.task["test_files"])
    assert "gone.txt" in listed(wt) and "tool.sh" not in listed(wt)  # the index is still the base's
    testers.stage(wt)
    assert listed(wt) == accepted

    # an agent that committed its work: the same
    wt = workspace.copy(TINY, tiny.base, "run-x-2")
    run._builtin_agent("@oracle", tiny.task, wt)
    testers.sh(["sh", "-c", "git add -A && git commit -q -m work"], cwd=wt)
    workspace.overlay(wt, tiny.head, tiny.task["test_files"])
    testers.stage(wt)
    assert listed(wt) == accepted

    # an agent that deleted .git: nothing to stage, and no error
    subprocess.run(["rm", "-rf", str(wt / ".git")], check=True)
    testers.stage(wt)
    assert listed(wt) == []


# ---- the accepted change comes from the mirror ---------------------------------

def test_overlay_reads_the_accepted_tests_from_the_mirror(tiny):
    wt = workspace.copy(TINY, tiny.base, "run-x-1")
    workspace.overlay(wt, tiny.head, ["a_test.go", "old_test.go"])
    assert (wt / "a_test.go").read_text() == "package a\n"   # new in the accepted change
    assert not (wt / "old_test.go").exists()                  # deleted by it
    assert (wt / "a.txt").read_text() == "one\n"              # nothing else moved
    assert _fails(wt, "cat-file", "-e", tiny.head)            # and the copy's history did not grow


def test_overlay_works_after_the_agent_deleted_git(tiny):
    wt = workspace.copy(TINY, tiny.base, "run-x-1")
    subprocess.run(["rm", "-rf", str(wt / ".git")], check=True)
    workspace.overlay(wt, tiny.head, ["a_test.go", "old_test.go"])
    assert (wt / "a_test.go").exists() and not (wt / "old_test.go").exists()


def test_oracle_applies_the_accepted_change_from_the_mirror(tiny):
    wt = workspace.copy(TINY, tiny.base, "run-x-1")
    assert run._builtin_agent("@oracle", tiny.task, wt) == 0
    assert (wt / "a.txt").read_text() == "two\n"
    assert (wt / "tool.sh").stat().st_mode & 0o111            # file modes come along
    assert not (wt / "gone.txt").exists()
    assert not (wt / "a_test.go").exists() and (wt / "old_test.go").exists()  # tests are not its job
    patch = workspace.patch(wt)
    assert patch == _git(tiny.mirror, "diff", tiny.base, tiny.head, "--", "a.txt", "tool.sh", "gone.txt")


# ---- the agent's change, whatever it did to .git -------------------------------

def _agent_edits(wt):
    (wt / "a.txt").write_text("two\n")
    (wt / "gone.txt").unlink()
    (wt / "sub").mkdir()
    (wt / "sub" / "new.txt").write_text("new\n")
    (wt / "run.sh").write_text("#!/bin/sh\n")
    (wt / "run.sh").chmod(0o755)
    (wt / "debug.log").write_text("ignored by the repo's .gitignore\n")
    (wt / "node_modules" / "pkg").mkdir(parents=True)
    (wt / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1\n")


def _patch_as_before(wt, base):
    """What run_task did until 4 Dec 2026, in the copy's own repository."""
    _git(wt, "add", "-A")
    _git(wt, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "node_modules")
    return _git(wt, "diff", "--cached", base)


AGENT_GIT = {
    "nothing": "true",
    "commit of everything": "git add -A && git commit -q -m work",
    "new branch": "git checkout -q -b x",
    "commit on a new branch": "git checkout -q -b x && git add -A && git commit -q -m work",
    "reset": "git add -A && git reset -q",
    "staged half": "git add a.txt",
    "stash and pop": "git stash -q -u && git stash pop -q",
    "rm -rf .git": "rm -rf .git",
    "rm -rf .git && git init": "rm -rf .git && git init -q",
    "git init and commit": "rm -rf .git && git init -q && git add -A && "
                           "git -c user.name=a -c user.email=a@example.invalid commit -q -m mine",
}


@pytest.mark.parametrize("what", AGENT_GIT)
def test_patch_is_the_same_whatever_the_agent_did_to_git(tiny, what):
    ref = workspace.copy(TINY, tiny.base, "run-x-ref")
    _agent_edits(ref)
    expected = _patch_as_before(ref, tiny.base)
    assert "+two" in expected and "sub/new.txt" in expected and "deleted file" in expected

    wt = workspace.copy(TINY, tiny.base, "run-x-1")
    _agent_edits(wt)
    subprocess.run(["sh", "-c", AGENT_GIT[what]], cwd=wt, check=True, capture_output=True)
    patch = workspace.patch(wt)
    assert patch == expected
    assert "node_modules" not in patch and "debug.log" not in patch
    assert ".git" not in patch.replace("diff --git", "").replace(".gitignore", "")
    assert workspace.patch(wt) == expected  # asking twice changes nothing
    assert sorted(workspace.changed(wt)) == ["a.txt", "run.sh", "sub/new.txt"]  # for the test step


def test_patch_of_an_untouched_copy_is_empty(tiny):
    wt = workspace.copy(TINY, tiny.base, "run-x-1")
    assert workspace.patch(wt) == "" and workspace.changed(wt) == []
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "x.js").write_text("1\n")
    assert workspace.patch(wt) == "" and workspace.changed(wt) == []


# ---- the same path in a run and in validation ----------------------------------

def _passes_when_a_says_two(seen=None):
    def run_units(spec, wt, units):
        if seen is not None:
            seen.append({"head": _git(wt, "rev-parse", "HEAD").strip(),
                         "has_test": (wt / "a_test.go").exists(), "old_test": (wt / "old_test.go").exists(),
                         "knows_head": not _fails(wt, "cat-file", "-e", seen_head[0]),
                         "knows_later": not _fails(wt, "cat-file", "-e", seen_head[1])})
        return {u: {"passed": (wt / "a.txt").read_text() == "two\n", "tail": ""}
                for ids in units.values() for u in ids}
    seen_head = []
    run_units.commits = seen_head
    return run_units


@pytest.mark.parametrize("git_step", ["true", "git add -A && git commit -q -m work", "rm -rf .git && git init -q"])
def test_run_task_scores_and_keeps_the_patch(tiny, monkeypatch, git_step):
    monkeypatch.setattr(run, "run_units", _passes_when_a_says_two())
    cfg = {"name": "sh", "roles": {}, "agent": {"cmd": ["sh", "-c", f"echo two > a.txt && {git_step}"],
                                                 "timeout": 60}}
    kept = []
    row = run.run_task(cfg, "x", tiny.task, None, laya=None,
                       keep_patch=lambda run_name, task, patch: kept.append(patch) or run.changed_lines(patch))
    assert row["solved"] and row["patch_lines"] == 2 and "git_relinked" not in row
    assert kept == [_git(tiny.mirror, "diff", tiny.base, tiny.head, "--", "a.txt")]
    assert len(tiny.staged) == 1  # once, before the scoring tests
    assert list((tiny.work / "wt" / "tiny").iterdir()) == []  # the copy and its harness side are gone


def test_noop_is_not_solved_and_oracle_is(tiny, monkeypatch):
    monkeypatch.setattr(run, "run_units", _passes_when_a_says_two())
    for agent, solved in (("@noop", False), ("@oracle", True)):
        cfg = {"name": agent, "roles": {}, "agent": {"cmd": [agent]}}
        row = run.run_task(cfg, "x", tiny.task, None, keep_patch=lambda *a: 0)
        assert row["solved"] is solved


def test_validate_runs_the_tests_in_a_copy_at_base_and_one_at_head(tiny, monkeypatch):
    seen = []
    fake = _passes_when_a_says_two(seen)
    fake.commits += [tiny.head, tiny.later]
    monkeypatch.setattr(validate, "run_units", fake)
    row = validate.validate_task(tiny.task)
    assert row["valid"] and row["fail_to_pass"] == ["."] and row["pass_to_pass"] == []
    assert seen == [
        # base and the accepted tests, taken from the mirror; the copy knows nothing later
        {"head": tiny.base, "has_test": True, "old_test": False, "knows_head": False, "knows_later": False},
        # the accepted code: history up to head, nothing after it
        {"head": tiny.head, "has_test": True, "old_test": False, "knows_head": True, "knows_later": False},
    ]
    assert len(tiny.staged) == 1  # the copy at base, after the accepted tests went in
    assert list((tiny.work / "wt" / "tiny").iterdir()) == []


def test_prune_empty_dirs(tmp_path):
    """A deleted file must not leave its folder behind: a checkout would not have it."""
    from cloister import workspace as ws
    wt = tmp_path / "copy"
    (wt / "a" / "b").mkdir(parents=True)          # empty chain: both go
    (wt / "keep").mkdir()
    (wt / "keep" / "f.txt").write_text("x")
    (wt / "keep" / "empty").mkdir()               # empty inside a kept folder: goes
    (wt / ".git" / "refs" / "heads").mkdir(parents=True)           # git's own empties stay
    (wt / "node_modules" / "pkg" / "empty").mkdir(parents=True)    # so do package folders
    ws.prune_empty_dirs(wt)
    assert not (wt / "a").exists()
    assert (wt / "keep" / "f.txt").exists() and not (wt / "keep" / "empty").exists()
    assert (wt / ".git" / "refs" / "heads").is_dir()
    assert (wt / "node_modules" / "pkg" / "empty").is_dir()
    assert wt.is_dir()

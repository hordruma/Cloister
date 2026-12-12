"""Task slots on other machines (`cloister run --remote`, `cloister worker`,
`cloister cluster prepare`). No test here uses ssh, rsync or Docker: ssh is a fake that
runs the real worker function in this process, against a tiny git mirror in tmp_path."""
import io
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from cloister import cluster as cl
from cloister import prepare, proxy, remote, repos, run, swebench, util, worker, workspace

REPO = Path(__file__).resolve().parent.parent
IMAGE = "example.org/llama.cpp@sha256:0000"

# desk is where the run starts; big and small are reached over ssh. big has task slots.
CLUSTER = f'''image = "{IMAGE}"
[machines.desk]
address = "10.0.0.1"
[machines.big]
ssh = "someone@10.0.0.2"
address = "10.0.0.2"
slots = 2
dir = "~/cloister"
[machines.small]
ssh = "other@10.0.0.3"
address = "10.0.0.3"
'''
BIG = 'slots = 2\ndir = "~/cloister"\n'   # the lines the validation tests change
WORKER = "cd $HOME/cloister && uv run cloister worker"
OPTIONS = "-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=4"
SSH = f"ssh {OPTIONS} someone@10.0.0.2"                    # as the dry runs print it
RSYNC = f"rsync -a -e 'ssh {OPTIONS}'"


def write(tmp_path, body, name="cluster.toml"):
    p = tmp_path / name
    p.write_text(body)
    return p


def load(tmp_path, body=CLUSTER):
    return cl.load_cluster(write(tmp_path, body))


# --- cluster.toml: slots and dir ---------------------------------------------------------

def test_slots_default_to_none_and_dir_is_kept(tmp_path):
    c = load(tmp_path)
    assert [cl.slots(c, m) for m in ("desk", "big", "small")] == [0, 2, 0]
    assert c["machines"]["big"]["dir"] == "~/cloister" and cl.shell_dir(c, "big") == "$HOME/cloister"
    c = load(tmp_path, CLUSTER.replace('dir = "~/cloister"', 'dir = "/srv/my cloister/"'))
    assert cl.shell_dir(c, "big") == "'/srv/my cloister'"


@pytest.mark.parametrize("old, new, message", [
    (BIG, 'slots = 2\n', "machine big: has slots, so it needs dir too"),
    ('slots = 2', 'slots = -1', "machine big: slots must be a whole number"),
    ('slots = 2', 'slots = 2.5', "machine big: slots must be a whole number"),
    ('slots = 2', 'slots = "2"', "machine big: slots must be a whole number"),
    ('slots = 2', 'slots = true', "machine big: slots must be a whole number"),
    ('dir = "~/cloister"', 'dir = "cloister"', "machine big: dir .* must be a folder starting with / or ~/"),
    ('dir = "~/cloister"', 'dir = "~/"', "machine big: dir .* must be a folder"),
    ('dir = "~/cloister"', 'dir = 3', "machine big: dir .* must be a folder"),
])
def test_slots_and_dir_validation(tmp_path, old, new, message):
    assert old in CLUSTER
    with pytest.raises(cl.ClusterError, match=message):
        load(tmp_path, CLUSTER.replace(old, new, 1))


def test_slots_zero_needs_no_dir_and_the_local_machine_needs_none_either(tmp_path):
    assert cl.slots(load(tmp_path, CLUSTER.replace(BIG, "slots = 0\n")), "big") == 0
    assert "dir" in load(tmp_path, CLUSTER.replace(BIG, 'dir = "~/c"\n'))["machines"]["big"]   # ready, not in use
    c = load(tmp_path, CLUSTER.replace('[machines.desk]\n', '[machines.desk]\nslots = 9\n'))
    assert remote.machines(c, []) == {"big": 2}   # this machine's slots are --parallel, not `slots`


def test_slots_and_dir_stay_out_of_the_hardware_record(tmp_path):
    c = load(tmp_path, CLUSTER + '[servers.w]\nmachine = "big"\ngpus = [0]\nport = 8090\nalias = "writer"\nmodel = "a.gguf"\n')
    d = cl.describe_roles({"all": {"server": "writer", "base_url": "http://10.0.0.2:8090/v1", "model": "writer"}}, c)
    assert d["machines"] == {"big": {"address": "10.0.0.2", "models_dir": "~/models", "local": False}}


def test_which_machines_a_run_uses(tmp_path):
    both = CLUSTER.replace('address = "10.0.0.3"\n', 'address = "10.0.0.3"\nslots = 1\ndir = "/srv/c"\n')
    c = load(tmp_path, both)
    assert remote.machines(c, []) == {"big": 2, "small": 1}            # --remote: all with slots, file order
    assert remote.machines(c, ["small"]) == {"small": 1}               # --remote small
    assert remote.machines(c, ["small", "big"]) == {"big": 2, "small": 1}
    c = load(tmp_path)
    assert remote.machines(c, []) == {"big": 2}
    assert remote.machines(load(tmp_path, CLUSTER.replace(BIG, "")), []) == {}   # nobody has slots
    for name, message in (("nope", "unknown machine 'nope'"), ("desk", "desk is this machine"),
                          ("small", "machine small has no slots")):
        with pytest.raises(cl.ClusterError, match=message):
            remote.machines(c, [name])


def test_example_file_documents_slots_and_dir(tmp_path):
    text = (REPO / "cluster.example.toml").read_text()
    assert remote.machines(cl.load_cluster(REPO / "cluster.example.toml"), []) == {}   # as shipped: off
    assert '# slots = 8\n# dir = "~/cloister"\n' in text
    on = text.replace('# slots = 8\n# dir = "~/cloister"\n', 'slots = 8\ndir = "~/cloister"\n', 1)
    assert remote.machines(load(tmp_path, on), []) == {"workstation": 8}


# --- a tiny repo, its mirror and its tasks -----------------------------------------------

def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def _commit(src, message):
    _git(src, "add", "-A")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", message)
    return _git(src, "rev-parse", "HEAD").strip()


def make_mirror(work: Path) -> tuple[str, str]:
    """work/mirrors/tiny.git with two commits: base (a.txt = one) and head, the accepted
    change (a.txt = two, plus its test file). Returns (base, head)."""
    src = work / "src"
    src.mkdir(parents=True)
    _git(src, "init", "-q")
    (src / "a.txt").write_text("one\n")
    base = _commit(src, "base")
    (src / "a.txt").write_text("two\n")
    (src / "a_test.go").write_text("package a\n")
    head = _commit(src, "accepted")
    (work / "mirrors").mkdir()
    subprocess.run(["git", "clone", "-q", "--mirror", str(src), str(work / "mirrors" / "tiny.git")], check=True)
    return base, head


def tiny_task(n: int, base: str, head: str) -> dict:
    return {"id": f"tiny:c{n}", "repo": "tiny", "title": f"Change {n}", "body": "Make a.txt say two.",
            "base": base, "head": head, "test_files": ["a_test.go"], "units": {"go": ["."]},
            "fail_to_pass": ["."], "pass_to_pass": [], "size": "small", "code_lines": 1, "valid": True}


def swe_task(n: int) -> dict:
    return {"id": f"SWE-bench-mini:x-{n}", "repo": "SWE-bench-mini", "source": "swebench", "title": "t",
            "body": "b", "size": "small", "code_lines": 1, "valid": True}


TINY = repos.RepoSpec(name="tiny", github="example/tiny", source="commits",
                      test_file=re.compile(r"_test\.go$"), runners=((re.compile(r"_test\.go$"), "go"),))


@pytest.fixture
def bench(tmp_path, monkeypatch):
    """A whole Cloister in tmp_path: work/ with the tiny mirror, data/, results/, the repo
    `tiny`, and scoring tests replaced by "a.txt says two" (no toolchain, no sandbox)."""
    work = tmp_path / "work"
    base, head = make_mirror(work)
    for module in (util, run, workspace):
        monkeypatch.setattr(module, "WORK", work)
    monkeypatch.setattr(run, "DATA", tmp_path / "data")
    monkeypatch.setattr(run, "RESULTS", tmp_path / "results")
    monkeypatch.setitem(repos.REPOS, "tiny", TINY)
    monkeypatch.setattr(run, "run_units", lambda spec, wt, units: {
        u: {"passed": (wt / "a.txt").read_text() == "two\n"} for ids in units.values() for u in ids})
    monkeypatch.setattr(run, "stage", lambda wt: None)   # runs git in the sandbox
    monkeypatch.setattr(run, "preflight", lambda cfg, tasks: None)
    monkeypatch.setattr(swebench, "run_task_swebench", lambda cfg, run_name, task, port: {
        "run": run_name, "setup": cfg["name"], "task": task["id"], "repo": task["repo"],
        "size": task["size"], "solved": True})   # never Docker
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, CLUSTER)))

    class Bench:
        root = tmp_path
        results = tmp_path / "results"
        setup = write(tmp_path, 'name = "oracle"\n[agent]\ncmd = ["@oracle"]\n', "oracle.toml")

        @staticmethod
        def tasks(*tasks):
            for repo in {t["repo"] for t in tasks}:
                util.write_jsonl(tmp_path / "data" / "validated" / f"{repo}.jsonl",
                                 [t for t in tasks if t["repo"] == repo])

        @staticmethod
        def tiny(n):
            return tiny_task(n, base, head)

        @staticmethod
        def rows(name="r"):
            return util.read_jsonl(tmp_path / "results" / name / "results.jsonl")

        def run(self, name="r", repos_=("tiny",), parallel=1, remote_machines=None, setup=None):
            run.run(setup or self.setup, name, list(repos_), None, None, None, None, parallel, remote_machines)
    return Bench()


def worker_over_fake_ssh(calls: list):
    """An ssh that runs the real worker function in this process."""
    def ssh(target, command, stdin):
        calls.append((target, command, json.loads(stdin)))
        return 0, json.dumps(worker.work(json.loads(stdin))), ""
    return ssh


# --- ssh: a login shell and the options, on every call -------------------------------------

def test_ssh_command_is_a_login_shell_with_the_options():
    assert remote.ssh_argv("someone@10.0.0.2", WORKER) == [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4", "someone@10.0.0.2",
        "bash -lc 'cd $HOME/cloister && uv run cloister worker'"]
    assert remote.ssh_line("someone@10.0.0.2", WORKER) == \
        SSH + ' "bash -lc \'cd \\$HOME/cloister && uv run cloister worker\'"'


@pytest.fixture
def other_machine(tmp_path, monkeypatch):
    """A stand-in `ssh` on the PATH: it notes its arguments and hands the last one to sh,
    as sshd hands the command to the user's shell, with tmp_path/home as the home folder.
    Its ~/.profile puts ~/.local/bin on the PATH, where `sometool` lives. No network."""
    home, bin_ = tmp_path / "home", tmp_path / "bin"
    (home / ".local" / "bin").mkdir(parents=True)
    (home / "my cloister").mkdir()
    (home / ".profile").write_text('export PATH="$HOME/.local/bin:$PATH"\n')
    tool = home / ".local" / "bin" / "sometool"
    tool.write_text("#!/bin/sh\necho sometool 1.2.3\n")
    tool.chmod(0o755)
    bin_.mkdir()
    ssh = bin_ / "ssh"
    ssh.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$SSH_LOG"\nfor last; do :; done\nexec sh -c "$last"\n')
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SSH_LOG", str(tmp_path / "ssh.log"))
    import shutil
    assert shutil.which("ssh") == str(ssh)   # never the real ssh
    return tmp_path


def test_login_shell_finds_tools_that_profile_puts_on_the_path(other_machine):
    plain = subprocess.run([str(other_machine / "bin" / "ssh"), "someone@10.0.0.2", "sometool"],
                           capture_output=True, text=True)
    assert plain.returncode == 127   # what a plain `ssh host "cmd"` gives: not found
    code, out, err = remote._ssh("someone@10.0.0.2", "sometool", "")
    assert (code, out) == (0, "sometool 1.2.3\n")
    log = (other_machine / "ssh.log").read_text().splitlines()
    assert log == [*OPTIONS.split(), "someone@10.0.0.2", "bash -lc sometool"]


def test_quoting_survives_and_the_printed_line_is_the_command_that_runs(other_machine):
    command = r"""cd "$HOME/my cloister" && echo "it's in $(basename "$PWD")" 'a  b' `echo tick` \\ && cat"""
    code, out, err = remote._ssh("someone@10.0.0.2", command, "the job")
    assert (code, out) == (0, "it's in my cloister a  b tick \\\nthe job")   # stdin reaches the command too
    sent = (other_machine / "ssh.log").read_text()
    typed = subprocess.run(["bash", "-c", remote.ssh_line("someone@10.0.0.2", command)], input="the job",
                           capture_output=True, text=True)
    assert (typed.returncode, typed.stdout) == (code, out)
    assert (other_machine / "ssh.log").read_text() == sent   # --dry-run prints exactly what is run
    line = remote.ssh_line("someone@10.0.0.2", "cd $HOME/cloister && " + prepare.OPENCODE_THERE)
    subprocess.run(["bash", "-c", line], capture_output=True)
    assert (other_machine / "ssh.log").read_text().splitlines()[-1] == \
        "bash -lc " + shlex.quote("cd $HOME/cloister && " + prepare.OPENCODE_THERE)


def test_worker_is_started_through_that_ssh(tmp_path, monkeypatch):
    ran = []

    class Done:
        returncode, stdout, stderr = 0, json.dumps({"row": {"task": "tiny:c1"}, "patch": ""}), ""
    monkeypatch.setattr(remote.subprocess, "run", lambda cmd, **k: ran.append((cmd, k)) or Done())
    remote.send(load(tmp_path), "big", {"task": {"id": "tiny:c1"}})
    (cmd, k), = ran
    assert cmd == remote.ssh_argv("someone@10.0.0.2", WORKER)
    assert json.loads(k["input"]) == {"task": {"id": "tiny:c1"}} and k["capture_output"]


# --- a job, there and back ---------------------------------------------------------------

def test_job_round_trip(bench, monkeypatch, capsys):
    """The run builds a job, the (fake) ssh hands it to the real worker, the row comes back
    with the machine's name and the patch is saved under this machine's results/."""
    calls, gone = [], threading.Event()

    def ssh(target, command, stdin):
        try:
            return worker_over_fake_ssh(calls)(target, command, stdin)
        finally:
            gone.set()
    monkeypatch.setattr(remote, "_ssh", ssh)
    here = swebench.run_task_swebench

    def held_back(cfg, run_name, task, port):   # the slot here is busy until big has answered
        assert gone.wait(20)
        return here(cfg, run_name, task, port)
    monkeypatch.setattr(swebench, "run_task_swebench", held_back)
    bench.tasks(swe_task(1), bench.tiny(1))
    bench.run(repos_=("SWE-bench-mini", "tiny"), remote_machines=[])

    (target, command, job), = calls
    assert (target, command) == ("someone@10.0.0.2", WORKER)
    assert set(job) == {"run", "task", "setup", "laya", "meter"}
    assert job["run"] == "r" and job["task"] == bench.tiny(1) and job["setup"]["agent"]["cmd"] == ["@oracle"]
    assert job["laya"] is None and job["meter"] is None   # a calibration agent: no LAYA, no meter
    rows = {r["task"]: r for r in bench.rows()}
    assert rows["tiny:c1"]["host"] == "big" and rows["SWE-bench-mini:x-1"]["host"] == "desk"
    row = rows["tiny:c1"]
    assert row["solved"] is True and row["fail_to_pass"] == {".": True} and row["patch_lines"] == 2
    assert row["run"] == "r" and row["setup"] == "oracle" and "error" not in row
    # tasks at once = 1 here (--parallel) + big's 2 slots, on every row of the run
    assert {(r["parallel"], r["local_parallel"]) for r in rows.values()} == {(3, 1)}
    assert json.loads((bench.results / "r" / "cluster.json").read_text())["task_slots"] == {"desk": 1, "big": 2}
    patch = (bench.results / "r" / "patches" / "tiny__c1.diff").read_text()
    assert "-one" in patch and "+two" in patch and "a_test.go" not in patch
    assert not list((bench.root / "work" / "wt" / "tiny").iterdir())   # the worker removed its copy
    assert "--remote: big adds 2 at a time" in capsys.readouterr().out


def test_worker_row_equals_local_row(bench):
    task = bench.tiny(1)
    cfg = {"name": "oracle", "roles": {}, "agent": {"cmd": ["@oracle"], "timeout": 3600}}
    local = run.run_task(cfg, "a", task, None)
    answer = worker.work(json.loads(json.dumps({"run": "a", "task": task, "setup": cfg, "laya": None, "meter": None})))
    timing = ("agent_seconds", "test_seconds")
    assert {k: v for k, v in answer["row"].items() if k not in timing} == \
        {k: v for k, v in local.items() if k not in timing}
    assert list(answer["row"]) == list(local)
    assert answer["patch"] == (bench.results / "a" / "patches" / "tiny__c1.diff").read_text()
    assert not (bench.results / "a" / "swebench").exists()


def test_job_carries_the_laya_score_and_meter_urls_on_the_cluster_address(tmp_path, monkeypatch):
    c = load(tmp_path, CLUSTER.replace('address = "10.0.0.1"', 'address = ["10.0.0.1", "10.0.1.1"]'))
    cfg = {"name": "s", "roles": {"hard": {"base_url": "https://api.example.com/v1", "model": "m",
                                           "api_key_env": "SOME_KEY"}, "simple": {"base_url": "http://h/v1", "model": "n"}},
           "agent": {"cmd": ["@opencode"], "models": {"build": "hard"}}}
    task = {"id": "tiny:c7", "repo": "tiny", "title": "T", "body": "B"}
    monkeypatch.setattr(run, "laya_score", lambda cfg_, task_: {"difficulty": 1.7})
    monkeypatch.setattr(run, "RESULTS", tmp_path / "results")
    sent = []
    monkeypatch.setattr(remote, "_ssh", lambda target, command, stdin: sent.append(json.loads(stdin)) or (
        0, json.dumps({"row": {"task": "tiny:c7", "solved": False}, "patch": "P"}), ""))
    row = remote.run_task_there(c, "big", cfg, "r", task, 4321)
    assert row == {"task": "tiny:c7", "solved": False}
    assert sent[0]["laya"] == {"difficulty": 1.7}   # scored here, before the job leaves
    assert sent[0]["meter"] == {"hard": "http://10.0.0.1:4321/t/r/tiny__c7/hard/v1",
                                "simple": "http://10.0.0.1:4321/t/r/tiny__c7/simple/v1"}
    assert sent[0]["setup"] == cfg and sent[0]["task"] == task
    assert (tmp_path / "results" / "r" / "patches" / "tiny__c7.diff").read_text() == "P"


def test_worker_uses_the_jobs_meter_and_laya_and_none_of_its_own(bench, monkeypatch):
    """A real (command) agent on the worker: it is pointed at the meter address of the job,
    the row carries the job's LAYA result, and the worker neither scores with LAYA, nor
    starts a meter, nor reads cluster.toml, nor writes results."""
    monkeypatch.setattr(run, "laya_score", lambda *a: pytest.fail("the worker loaded LAYA"))
    monkeypatch.setattr(run, "_start_proxy", lambda *a, **k: pytest.fail("the worker started a meter"))
    monkeypatch.setattr(cl, "load_cluster", lambda *a: pytest.fail("the worker read cluster.toml"))
    monkeypatch.setenv("CLOISTER_CLUSTER", str(bench.root / "missing.toml"))   # no file: sandbox defaults
    from cloister import sandbox
    assert sandbox.settings() == {} and sandbox.read_only_paths() == sandbox.READ_ONLY
    meter = socket.socket()   # stands in for the other machine's meter: the worker checks it answers
    meter.bind(("127.0.0.1", 0))
    meter.listen()
    url = f"http://127.0.0.1:{meter.getsockname()[1]}/t/r/tiny__c1/all/v1"
    cfg = {"name": "s", "roles": {"all": {"base_url": "https://api.example.com/v1", "model": "m",
                                          "api_key_env": "SOME_KEY"}},
           "agent": {"cmd": ["sh", "-c", "echo $CLOISTER_URL_ALL > seen.txt; echo two > a.txt"], "timeout": 60}}
    answer = worker.work({"run": "r", "task": bench.tiny(1), "setup": cfg,
                          "laya": {"difficulty": 2.1}, "meter": {"all": url}})
    assert f"+{url}" in answer["patch"] and "+two" in answer["patch"]
    assert answer["row"]["laya"] == {"difficulty": 2.1} and answer["row"]["solved"] is True
    assert not bench.results.exists()
    meter.close()


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_worker_checks_the_meter_before_the_agent_starts(bench, monkeypatch):
    monkeypatch.setattr(run, "run_task", lambda *a, **k: pytest.fail("the agent was started"))
    port = closed_port()
    job = {"run": "r", "task": bench.tiny(1), "laya": None,
           "setup": {"name": "s", "roles": {"all": {}, "hard": {}}, "agent": {"cmd": ["@opencode"]}},
           "meter": {"all": f"http://127.0.0.1:{port}/t/r/tiny__c1/all/v1",
                     "hard": f"http://127.0.0.1:{port}/t/r/tiny__c1/hard/v1"}}
    with pytest.raises(RuntimeError, match=f"cannot reach the token meter at 127.0.0.1:{port} from this machine"):
        worker.work(job)
    worker.check_meter(None)   # a calibration run has no meter: nothing to check
    worker.check_meter({})
    with socket.socket() as meter:
        meter.bind(("127.0.0.1", 0))
        meter.listen()
        worker.check_meter({"all": f"http://127.0.0.1:{meter.getsockname()[1]}/t/r/x/all/v1"})


def test_unreachable_meter_is_a_machine_failure_not_an_unsolved_task(bench, monkeypatch, capsys):
    """The whole way: the worker cannot reach the meter, ends without an answer, and the
    run takes the task back and stops using the machine. No row says "not solved"."""
    import traceback
    port, failed = closed_port(), threading.Event()

    def ssh(target, command, stdin):   # a worker process: an exception is exit 1 and a traceback
        job = json.loads(stdin)
        job["meter"] = {"all": f"http://127.0.0.1:{port}/t/r/tiny__c1/all/v1"}   # as a real setup's job has
        try:
            return 0, json.dumps(worker.work(job)), ""
        except Exception:
            return 1, "", traceback.format_exc()
        finally:
            failed.set()
    monkeypatch.setattr(remote, "_ssh", ssh)
    real = run.run_task
    monkeypatch.setattr(run, "run_task", lambda *a, **k: failed.wait(20) and real(*a, **k))
    bench.tasks(bench.tiny(1), bench.tiny(2))
    bench.run(remote_machines=[])
    rows = bench.rows()
    assert sorted(r["task"] for r in rows) == ["tiny:c1", "tiny:c2"]
    assert all(r["host"] == "desk" and r["solved"] and "error" not in r for r in rows)
    out = capsys.readouterr().out
    assert out.count("machine big FAILED") == 1
    assert f"exit 1 without a result: RuntimeError: cannot reach the token meter at 127.0.0.1:{port}" in out


def test_worker_refuses_what_it_cannot_run(bench):
    job = {"run": "r", "setup": {"name": "n", "roles": {}, "agent": {"cmd": ["@noop"]}}, "laya": None, "meter": None}
    with pytest.raises(RuntimeError, match="not in this machine's repos.toml"):
        worker.work({**job, "task": swe_task(1)})
    with pytest.raises(RuntimeError, match="not in this machine's repos.toml"):
        worker.work({**job, "task": {**bench.tiny(1), "repo": "other", "id": "other:c1"}})
    import shutil
    shutil.rmtree(bench.root / "work" / "mirrors" / "tiny.git")
    with pytest.raises(RuntimeError, match="no mirror at .*cluster prepare"):   # never cloned from the worker
        worker.work({**job, "task": bench.tiny(1)})


# --- the worker's stdout -----------------------------------------------------------------

def test_worker_prints_only_the_answer_on_stdout(monkeypatch, capfd):
    def noisy(job):
        print("python noise")
        sys.stdout.flush()
        subprocess.run(["sh", "-c", "echo child noise"], check=True)   # inherits stdout
        os.write(1, b"fd noise\n")
        return {"row": {"task": job["task"]["id"]}, "patch": "P"}
    monkeypatch.setattr(worker, "work", noisy)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"task": {"id": "tiny:c1"}})))
    worker.main()
    out, err = capfd.readouterr()
    assert out == '{"row": {"task": "tiny:c1"}, "patch": "P"}\n'
    assert "python noise" in err and "child noise" in err and "fd noise" in err


def test_worker_that_fails_prints_nothing_on_stdout(monkeypatch, capfd):
    def broken(job):
        print("half a result")
        raise RuntimeError("no mirror")
    monkeypatch.setattr(worker, "work", broken)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    with pytest.raises(RuntimeError):
        worker.main()
    assert capfd.readouterr().out == ""
    print("stdout works again")
    assert capfd.readouterr().out == "stdout works again\n"


def test_cloister_worker_command(tmp_path):
    """The real command in its own process, as ssh starts it: one JSON line on stdout."""
    work = tmp_path / "work"
    base, head = make_mirror(work)
    write(tmp_path, "[tiny]\ngithub = \"example/tiny\"\nsource = \"commits\"\n"
                    "test_file = '_test\\.go$'\nrunners = [['_test\\.go$', 'go']]\n", "repos.toml")
    env = {**os.environ, "CLOISTER_WORK": str(work), "CLOISTER_REPOS": str(tmp_path / "repos.toml"),
           "CLOISTER_CLUSTER": str(tmp_path / "missing.toml")}
    task = {**tiny_task(1, base, head), "units": {}, "fail_to_pass": []}   # nothing to run: no toolchain needed
    job = {"run": "r", "task": task, "setup": {"name": "oracle", "roles": {}, "agent": {"cmd": ["@oracle"]}},
           "laya": None, "meter": None}
    p = subprocess.run([sys.executable, "-m", "cloister.cli", "worker"], input=json.dumps(job), env=env,
                       cwd=REPO, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr
    assert p.stdout.count("\n") == 1
    answer = json.loads(p.stdout)
    assert answer["row"]["task"] == "tiny:c1" and answer["row"]["patch_lines"] == 2
    assert "+two" in answer["patch"]
    assert not list((work / "wt" / "tiny").iterdir())

    bad = subprocess.run([sys.executable, "-m", "cloister.cli", "worker"],
                         input=json.dumps({**job, "task": {**task, "repo": "nope", "id": "nope:c1"}}),
                         env=env, cwd=REPO, capture_output=True, text=True, timeout=120)
    assert bad.returncode != 0 and bad.stdout == "" and "not in this machine's repos.toml" in bad.stderr

    port = closed_port()
    cut = subprocess.run([sys.executable, "-m", "cloister.cli", "worker"],
                         input=json.dumps({**job, "meter": {"all": f"http://127.0.0.1:{port}/t/r/tiny__c1/all/v1"}}),
                         env=env, cwd=REPO, capture_output=True, text=True, timeout=120)
    assert cut.returncode != 0 and cut.stdout == ""
    assert cut.stderr.strip().splitlines()[-1].startswith(
        f"RuntimeError: cannot reach the token meter at 127.0.0.1:{port} from this machine")


# --- scheduling ---------------------------------------------------------------------------

def ids(entries):
    return [e[1]["id"] for e in entries]


def drain(take):
    out = []
    while (entry := take()) is not None:
        out.append(entry)
    return out


def test_swebench_tasks_never_go_to_another_machine(monkeypatch):
    monkeypatch.setitem(repos.REPOS, "tiny", TINY)
    assert remote.can_run_there({"id": "tiny:c1", "repo": "tiny"})
    assert not remote.can_run_there(swe_task(1))
    assert not remote.can_run_there({"id": "gone:c1", "repo": "gone"})   # not in repos.toml
    tasks = [swe_task(1), {"id": "tiny:c1", "repo": "tiny"}, swe_task(2), {"id": "tiny:c2", "repo": "tiny"}]
    q = remote.Queue(tasks)
    assert ids(drain(lambda: q.take_there("big"))) == ["tiny:c1", "tiny:c2"]   # first that can run there, in order
    for _ in range(2):
        q.came_back()
    assert ids(drain(q.take_here)) == ["SWE-bench-mini:x-1", "SWE-bench-mini:x-2"]


def test_queue_order_is_kept(monkeypatch):
    monkeypatch.setitem(repos.REPOS, "tiny", TINY)
    tasks = [{"id": f"tiny:c{n}", "repo": "tiny"} for n in range(1, 7)]
    assert ids(drain(remote.Queue(tasks).take_here)) == [t["id"] for t in tasks]
    q = remote.Queue(tasks)
    order = [q.take_here(), q.take_there("big"), q.take_there("small"), q.take_here()]
    assert ids(order) == ["tiny:c1", "tiny:c2", "tiny:c3", "tiny:c4"]   # every slot takes the first one waiting


def test_given_back_task_returns_to_its_place_for_a_slot_here_only(monkeypatch):
    monkeypatch.setitem(repos.REPOS, "tiny", TINY)
    tasks = [{"id": f"tiny:c{n}", "repo": "tiny"} for n in range(1, 5)]
    q = remote.Queue(tasks)
    first, second = q.take_there("big"), q.take_there("big")
    assert q.give_back(second, "big", "ssh failed") is True      # this takes big out of use
    assert q.give_back(first, "big", "ssh failed too") is False  # already out
    assert q.retired == {"big": "ssh failed"}
    assert q.take_there("big") is None                           # out of use for the rest of the run
    assert ids([q.take_there("small")]) == ["tiny:c3"]           # c1, c2 are for a slot here now
    q.came_back()
    assert ids(drain(q.take_here)) == ["tiny:c1", "tiny:c2", "tiny:c4"]


def test_slot_here_waits_for_tasks_that_may_come_back(monkeypatch):
    monkeypatch.setitem(repos.REPOS, "tiny", TINY)
    q = remote.Queue([{"id": "tiny:c1", "repo": "tiny"}])
    entry = q.take_there("big")
    got = []
    t = threading.Thread(target=lambda: got.append(q.take_here()))
    t.start()
    t.join(0.2)
    assert t.is_alive() and not got       # nothing waiting, but the task is away: do not leave yet
    q.give_back(entry, "big", "gone")
    t.join(10)
    assert ids(got) == ["tiny:c1"]
    assert q.take_here() is None          # nothing waiting, nothing away: done


def test_schedule_runs_every_task_once_and_swebench_here(monkeypatch):
    monkeypatch.setitem(repos.REPOS, "tiny", TINY)
    tasks = [t for n in range(1, 13) for t in (swe_task(n), {"id": f"tiny:c{n}", "repo": "tiny"})]
    ran, lock = [], threading.Lock()

    def one(task, machine=None):
        with lock:
            ran.append((task["id"], machine))
    remote.schedule(tasks, 2, {"big": 2, "small": 1}, one, lambda: False)
    assert sorted(i for i, _ in ran) == sorted(t["id"] for t in tasks)
    assert all(machine is None for i, machine in ran if i.startswith("SWE-bench-mini"))


def test_schedule_stops_handing_out_tasks_once_the_run_gives_up(monkeypatch):
    monkeypatch.setitem(repos.REPOS, "tiny", TINY)
    ran = []
    remote.schedule([{"id": f"tiny:c{n}", "repo": "tiny"} for n in range(1, 9)], 1, {"big": 1},
                    lambda task, machine=None: ran.append(task["id"]), lambda: len(ran) >= 2)
    assert 2 <= len(ran) <= 3


def test_no_machine_has_slots_means_this_machine_only(bench, monkeypatch, capsys):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(bench.root, CLUSTER.replace(BIG, ""))))
    monkeypatch.setattr(remote, "schedule", lambda *a, **k: pytest.fail("no slots: the loop of a run without --remote"))
    monkeypatch.setattr(remote, "_ssh", lambda *a: pytest.fail("ssh"))
    bench.tasks(*[bench.tiny(n) for n in (1, 2, 3)])
    bench.run(remote_machines=[])
    rows = bench.rows()
    assert [r["task"] for r in rows] == ["tiny:c1", "tiny:c2", "tiny:c3"]   # queue order
    assert {r["host"] for r in rows} == {"desk"} and all(r["solved"] for r in rows)
    assert {(r["parallel"], r["local_parallel"]) for r in rows} == {(1, 1)}
    assert "task_slots" not in json.loads((bench.results / "r" / "cluster.json").read_text())
    assert "--remote: no other machine has slots; running here only" in capsys.readouterr().out


def test_without_remote_nothing_remote_is_touched(bench, monkeypatch, capsys):
    """The default: no --remote. The loop is the one from before, rows only gain `host`."""
    monkeypatch.setattr(remote, "schedule", lambda *a, **k: pytest.fail("scheduler used without --remote"))
    monkeypatch.setattr(remote, "machines", lambda *a: pytest.fail("slots looked up without --remote"))
    monkeypatch.setattr(remote, "_ssh", lambda *a: pytest.fail("ssh"))
    bench.tasks(*[bench.tiny(n) for n in (1, 2, 3)])
    bench.run("seq")
    bench.run("par", parallel=3)
    assert [r["task"] for r in bench.rows("seq")] == ["tiny:c1", "tiny:c2", "tiny:c3"]
    assert sorted(r["task"] for r in bench.rows("par")) == ["tiny:c1", "tiny:c2", "tiny:c3"]
    assert {r["host"] for r in bench.rows("seq") + bench.rows("par")} == {"desk"}   # big has slots; not asked for
    assert {(r["parallel"], r["local_parallel"]) for r in bench.rows("seq")} == {(1, 1)}   # as before
    assert {(r["parallel"], r["local_parallel"]) for r in bench.rows("par")} == {(3, 3)}
    assert "task_slots" not in json.loads((bench.results / "par" / "cluster.json").read_text())
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "seq: 3 tasks on setup oracle, 1 at a time (0 already done)"
    assert "--remote" not in out and "big" not in out
    monkeypatch.setenv("CLOISTER_CLUSTER", str(bench.root / "missing.toml"))
    bench.run("nofile")
    assert {r["host"] for r in bench.rows("nofile")} == {"local"}   # no cluster file: no machine name


def test_remote_needs_a_cluster_file_and_known_machines(bench, monkeypatch):
    with pytest.raises(SystemExit, match="--remote: machine small has no slots"):
        bench.run(remote_machines=["small"])
    monkeypatch.setenv("CLOISTER_CLUSTER", str(bench.root / "missing.toml"))
    with pytest.raises(SystemExit, match="--remote: no cluster file"):
        bench.run(remote_machines=[])


# --- a machine that fails ------------------------------------------------------------------

@pytest.mark.parametrize("answer, reason", [
    ((255, "", "ssh: connect to host 10.0.0.2 port 22: No route to host\n"), "exit 255 without a result: ssh: connect"),
    ((1, "", "Traceback ...\nRuntimeError: bubblewrap (bwrap) is required\n"), "exit 1 without a result: RuntimeError: bubblewrap"),
    ((0, "Welcome to big!\n{}", ""), "its answer could not be read: no message"),
    ((0, '{"row": {"task": "tiny:other"}, "patch": ""}', ""), "its answer could not be read"),
    ((0, '{"row": {"task": "tiny:c1"}}', ""), "its answer could not be read"),
])
def test_what_counts_as_a_machine_failure(tmp_path, monkeypatch, answer, reason):
    monkeypatch.setattr(remote, "_ssh", lambda *a: answer)
    with pytest.raises(remote.MachineFailed, match=re.escape(reason)):
        remote.send(load(tmp_path), "big", {"task": {"id": "tiny:c1"}})


def test_ssh_that_cannot_start_is_a_machine_failure(tmp_path, monkeypatch):
    def no_ssh(*a):
        raise FileNotFoundError("ssh")
    monkeypatch.setattr(remote, "_ssh", no_ssh)
    with pytest.raises(remote.MachineFailed, match="ssh could not be started"):
        remote.send(load(tmp_path), "big", {"task": {"id": "tiny:c1"}})


def test_an_answer_with_a_nonzero_exit_still_counts(tmp_path, monkeypatch):
    good = {"row": {"task": "tiny:c1", "solved": True}, "patch": ""}
    monkeypatch.setattr(remote, "_ssh", lambda *a: (1, json.dumps(good), "cleanup failed"))
    assert remote.send(load(tmp_path), "big", {"task": {"id": "tiny:c1"}}) == good


def test_machine_failure_puts_the_task_back_and_retires_the_machine(bench, monkeypatch, capsys):
    asked, failed = [], threading.Event()

    def ssh(target, command, stdin):
        asked.append(json.loads(stdin)["task"]["id"])
        failed.set()
        return 255, "", "ssh: connect to host 10.0.0.2 port 22: Connection refused\n"
    monkeypatch.setattr(remote, "_ssh", ssh)
    real = run.run_task

    def after_the_failure(*a, **k):   # the slot here starts only once big has let a task down
        assert failed.wait(20)
        return real(*a, **k)
    monkeypatch.setattr(run, "run_task", after_the_failure)
    bench.tasks(*[bench.tiny(n) for n in range(1, 7)])
    bench.run(remote_machines=["big"], parallel=2)

    rows = bench.rows()
    # tasks at once is what the run started with: 2 here + big's 2, also after big is out
    assert {(r["parallel"], r["local_parallel"]) for r in rows} == {(4, 2)}
    assert sorted(r["task"] for r in rows) == [f"tiny:c{n}" for n in range(1, 7)]   # each once
    assert all(r["host"] == "desk" and r["solved"] and "error" not in r for r in rows)   # no error row
    assert 1 <= len(asked) <= 2 and len(set(asked)) == len(asked)   # big has 2 slots; never asked again
    out = capsys.readouterr().out
    assert out.count("machine big FAILED") == 1
    line = next(x for x in out.splitlines() if "machine big FAILED" in x)
    assert "exit 255 without a result: ssh: connect to host 10.0.0.2 port 22: Connection refused" in line
    assert "not used for the rest of this run" in line
    assert re.search(r"(tiny:c\d) goes back to a slot here", line).group(1) in asked
    assert "STOPPING" not in out and "ERROR" not in out
    assert out.count("SOLVED") == 6 and "[6/6]" in out


def test_task_error_on_another_machine_path_is_still_a_task_error(bench, monkeypatch):
    """Only machine reasons put a task back. An error before the job leaves (here: LAYA)
    is a task error, as it is for a task run here."""
    def broken(cfg, task):
        raise RuntimeError("route = laya but laya is not installed: uv sync")
    monkeypatch.setattr(run, "laya_score", broken)
    monkeypatch.setattr(remote, "_ssh", lambda *a: pytest.fail("the job must not leave"))
    left = threading.Event()
    here = swebench.run_task_swebench
    monkeypatch.setattr(swebench, "run_task_swebench", lambda *a: left.wait(20) and here(*a))
    bench.tasks(swe_task(1), bench.tiny(1))
    real_one_done = run.append_jsonl

    def append(path, row):   # the slot here is let go once the other slot's row is written
        real_one_done(path, row)
        left.set()
    monkeypatch.setattr(run, "append_jsonl", append)
    bench.run(repos_=("SWE-bench-mini", "tiny"), remote_machines=[])
    rows = {r["task"]: r for r in bench.rows()}
    assert rows["tiny:c1"]["error"] == "route = laya but laya is not installed: uv sync"
    assert rows["tiny:c1"]["solved"] is False and rows["tiny:c1"]["host"] == "big"


def test_parallel_zero_with_remote_offloads_every_repo_task(bench, monkeypatch):
    """--parallel 0 with --remote runs zero repo tasks on this machine while remote slots are up."""
    calls = []
    monkeypatch.setattr(remote, "_ssh", worker_over_fake_ssh(calls))
    real_run_task = run.run_task

    def only_via_worker(*a, **k):
        assert "keep_patch" in k, "local slot should not run"
        return real_run_task(*a, **k)
    monkeypatch.setattr(run, "run_task", only_via_worker)
    bench.tasks(*[bench.tiny(n) for n in range(1, 5)])
    bench.run(remote_machines=["big"], parallel=0)
    rows = bench.rows()
    assert len(calls) == 4
    assert sorted(r["task"] for r in rows) == [f"tiny:c{n}" for n in range(1, 5)]
    assert all(r["host"] == "big" and r["solved"] for r in rows)
    assert {(r["parallel"], r["local_parallel"]) for r in rows} == {(2, 0)}
    assert json.loads((bench.results / "r" / "cluster.json").read_text())["task_slots"] == {"desk": 0, "big": 2}


def test_parallel_zero_still_falls_back_locally_if_remote_fails(bench, monkeypatch):
    """If the remote machine dies under --parallel 0, returned tasks are drained locally instead of dropped."""
    monkeypatch.setattr(remote, "_ssh", lambda *a: (255, "", "ssh: Connection refused\n"))
    bench.tasks(*[bench.tiny(n) for n in (1, 2, 3)])
    bench.run(remote_machines=["big"], parallel=0)
    rows = bench.rows()
    assert sorted(r["task"] for r in rows) == ["tiny:c1", "tiny:c2", "tiny:c3"]
    assert all(r["host"] == "desk" and r["solved"] and "error" not in r for r in rows)


def test_parallel_zero_without_remote_slots_is_rejected(bench, monkeypatch):
    bench.tasks(bench.tiny(1))
    with pytest.raises(SystemExit, match="--parallel 0 requires --remote"):
        bench.run(parallel=0)
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(bench.root, CLUSTER.replace(BIG, ""))))
    with pytest.raises(SystemExit, match="--parallel 0 requires --remote"):
        bench.run(remote_machines=[], parallel=0)


# --- the meter's addresses ---------------------------------------------------------------

ROLES_SETUP = ('name = "real"\n[roles.all]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "m"\n'
               '[agent]\ncmd = ["@opencode"]\n[agent.models]\nbuild = "all"\n')


def test_meter_addresses_are_this_machines_cluster_addresses(tmp_path):
    assert remote.meter_addresses(load(tmp_path)) == ["10.0.0.1"]
    two = load(tmp_path, CLUSTER.replace('address = "10.0.0.1"', 'address = ["10.0.0.1", "10.0.1.1"]'))
    assert remote.meter_addresses(two) == ["10.0.0.1", "10.0.1.1"]


TWO_WITH_SLOTS = CLUSTER.replace('address = "10.0.0.3"\n', 'address = "10.0.0.3"\nslots = 5\ndir = "/srv/c"\n')


@pytest.mark.parametrize("remote_machines, cluster, also_on, task_slots", [
    (None, CLUSTER, None, None),                        # no --remote: 127.0.0.1 only
    ([], CLUSTER, ["10.0.0.1"], {"desk": 4, "big": 2}),  # --remote: this machine's cluster address too
    (["big"], CLUSTER, ["10.0.0.1"], {"desk": 4, "big": 2}),
    ([], CLUSTER.replace(BIG, ""), None, None),         # --remote, but no machine has slots
    ([], TWO_WITH_SLOTS, ["10.0.0.1"], {"desk": 4, "big": 2, "small": 5}),
    (["small"], TWO_WITH_SLOTS, ["10.0.0.1"], {"desk": 4, "small": 5}),   # only the machines in use
])
def test_run_gives_the_meter_its_addresses_and_records_the_slots(bench, monkeypatch, remote_machines, cluster,
                                                                 also_on, task_slots):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(bench.root, cluster)))
    started = []

    class Meter:
        def terminate(self): pass
        def wait(self, timeout): pass
    monkeypatch.setattr(run, "_start_proxy", lambda setup, port, variant, roles, also_on=None:
                        started.append(also_on) or Meter())
    monkeypatch.setattr(run, "record_endpoints", lambda cfg, path: None)
    bench.tasks()
    util.write_jsonl(bench.root / "data" / "validated" / "tiny.jsonl", [])
    bench.run(remote_machines=remote_machines, setup=write(bench.root, ROLES_SETUP, "real.toml"), parallel=4)
    assert started == [also_on]
    assert json.loads((bench.results / "r" / "cluster.json").read_text()).get("task_slots") == task_slots


def test_meter_command_line_and_listen_addresses(tmp_path, monkeypatch):
    started = []

    class Popen:
        def __init__(self, cmd, **k):
            started.append(cmd)
    monkeypatch.setattr(run.subprocess, "Popen", Popen)
    monkeypatch.setattr(run.socket, "create_connection", lambda *a, **k: io.BytesIO())
    run._start_proxy(tmp_path / "s.toml", 4321, "B", {})
    run._start_proxy(tmp_path / "s.toml", 4321, None, {}, ["10.0.0.1", "10.0.1.1"])
    assert started[0][3:] == [str(tmp_path / "s.toml"), "4321", "B"]                       # as before
    assert started[1][3:] == [str(tmp_path / "s.toml"), "4321", "", "10.0.0.1", "10.0.1.1"]

    served = []
    monkeypatch.setattr(proxy.web, "run_app", lambda app, **k: served.append(k))
    proxy.serve({}, 4321)
    proxy.serve({}, 4321, [])
    proxy.serve({}, 4321, ["10.0.0.1", "10.0.1.1"])
    assert [k["host"] for k in served] == ["127.0.0.1", "127.0.0.1", ["10.0.0.1", "10.0.1.1", "127.0.0.1"]]


def _answers(host: str, port: int) -> bool:
    try:
        socket.create_connection((host, port), timeout=2).close()
        return True
    except OSError:
        return False


def test_real_meter_listens_where_it_is_told(tmp_path):
    """The real meter process, on loopback addresses only: 127.0.0.2 stands in for a
    cluster address."""
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.2", 0))
        except OSError:
            pytest.skip("127.0.0.2 cannot be bound on this system")
    setup = write(tmp_path, ROLES_SETUP, "real.toml")
    port = run._free_port()
    meter = run._start_proxy(setup, port, None, {})
    try:
        assert _answers("127.0.0.1", port) and not _answers("127.0.0.2", port)   # as before
    finally:
        meter.terminate()
        meter.wait(10)
    port = run._free_port()
    meter = run._start_proxy(setup, port, None, {}, ["127.0.0.2"])
    try:
        assert _answers("127.0.0.1", port) and _answers("127.0.0.2", port)
    finally:
        meter.terminate()
        meter.wait(10)


# --- cloister cluster prepare ------------------------------------------------------------

@pytest.fixture
def prepared(tmp_path, monkeypatch):
    """A checkout in tmp_path with repos.toml and work/mirrors, and the cluster file."""
    root = tmp_path / "checkout"
    (root / "work" / "mirrors").mkdir(parents=True)
    (root / "repos.toml").write_text("")
    monkeypatch.setattr(prepare, "ROOT", root)
    monkeypatch.setattr(prepare, "WORK", root / "work")
    monkeypatch.setenv("CLOISTER_REPOS", str(root / "repos.toml"))
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, CLUSTER)))
    return root


def test_prepare_dry_run_prints_the_commands_and_runs_nothing(prepared, monkeypatch, capsys):
    monkeypatch.setattr(prepare.subprocess, "run", lambda *a, **k: pytest.fail("dry run ran a command"))
    prepare.prepare("big", dry_run=True)
    r = prepared
    assert capsys.readouterr().out.splitlines() == [
        SSH + ''' "bash -lc 'mkdir -p \\$HOME/cloister/work/mirrors'"''',
        f"git -C {r} ls-files -z | {RSYNC} --from0 --files-from=- {r}/ someone@10.0.0.2:cloister/",
        SSH + ''' "bash -lc 'cd \\$HOME/cloister && uv sync'"''',
        f"{RSYNC} {r}/repos.toml someone@10.0.0.2:cloister/repos.toml",
        f"{RSYNC} --exclude='/*/worktrees/' --exclude='/*.lock' {r}/work/mirrors/ someone@10.0.0.2:cloister/work/mirrors/",
        "# then compare what each of these prints there with what it prints here:",
        SSH + ''' "bash -lc 'cd \\$HOME/cloister && bwrap --version'"''',
        SSH + ''' "bash -lc 'cd \\$HOME/cloister && git --version'"''',
        SSH + ''' "bash -lc 'cd \\$HOME/cloister && uv --version'"''',
        SSH + r''' "bash -lc 'cd \$HOME/cloister && \"\$(uv run python -c '\"'\"'from cloister import sandbox; '''
              r'''print(sandbox.opencode())'\"'\"')\" --version'"''',
        SSH + ''' "bash -lc 'cd \\$HOME/cloister && go version'"''',
        SSH + ''' "bash -lc 'cd \\$HOME/cloister && node --version'"''',
        SSH + ''' "bash -lc 'cd \\$HOME/cloister && npm --version'"''',
        SSH + ''' "bash -lc 'cd \\$HOME/cloister && dotnet --version'"''',
    ]
    assert "sudo" not in "".join(c for _, c in prepare.copy_steps(cl.load_cluster(), "big"))


def test_prepare_dry_run_with_an_absolute_dir_and_nothing_to_copy(prepared, monkeypatch, capsys):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(
        prepared.parent, CLUSTER.replace('dir = "~/cloister"', 'dir = "/srv/cloister"'))))
    (prepared / "repos.toml").unlink()
    (prepared / "work" / "mirrors").rmdir()
    prepare.prepare("big", dry_run=True)
    out = capsys.readouterr().out.splitlines()
    assert out[0] == SSH + """ "bash -lc 'mkdir -p /srv/cloister/work/mirrors'\""""
    assert out[1].endswith(" someone@10.0.0.2:/srv/cloister/")
    assert out[3].startswith("# no repos.toml here") and out[4].startswith("# no mirrors here")


def test_prepare_refuses_this_machine_unknown_machines_and_machines_without_dir(prepared):
    for name, message in (("desk", "desk is this machine"), ("nope", "unknown machine 'nope'"),
                          ("small", "machine small has no dir")):
        with pytest.raises(SystemExit, match=message):
            prepare.prepare(name, dry_run=True)


class Done:
    def __init__(self, returncode=0, stdout=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, ""


def test_prepare_runs_the_steps_in_order_then_reports(prepared, monkeypatch, capsys):
    ran = []
    there = {"bwrap --version": "bubblewrap 0.11.0", "git --version": "git version 2.43.0",
             "uv --version": "uv 0.11.0", "go version": "go version go1.23.0 linux/amd64",
             "node --version": "v22.1.0", prepare.OPENCODE_THERE: "opencode v2.3.0"}   # no npm, no dotnet
    here = {"bwrap --version": "bubblewrap 0.11.0", "git --version": "git version 2.43.0",
            "uv --version": "uv 0.11.0", "go version": "go version go1.22.2 linux/amd64",
            "node --version": "v22.1.0", "npm --version": "10.9.9"}                     # no dotnet

    def fake(cmd, **k):
        if cmd[0] == "ssh":   # every ssh call: the options, the machine, a login shell
            assert cmd[:10] == ["ssh", *OPTIONS.split(), "someone@10.0.0.2"] and len(cmd) == 11
            shell, flag, command = shlex.split(cmd[10])
            assert (shell, flag) == ("bash", "-lc")
            cmd = ["ssh", "someone@10.0.0.2", command]
        ran.append(cmd)
        if cmd[0] == "ssh" and k.get("capture_output"):
            found = there.get(cmd[2].removeprefix("cd $HOME/cloister && "))
            return Done(0, found + "\n") if found else Done(127)
        if k.get("shell"):
            return Done(0, here[cmd] + "\n") if cmd in here else Done(127)
        return Done(0)
    monkeypatch.setattr(prepare.subprocess, "run", fake)
    monkeypatch.setattr(prepare, "version_here", lambda name, command, real=prepare.version_here:
                        "opencode v2.3.0" if name == "opencode" else real(name, command))
    with pytest.raises(SystemExit):   # something is missing or different
        prepare.prepare("big")
    steps = [c for c in ran if not (c[0] == "ssh" and c[2].endswith("version")) and not isinstance(c, str)]
    assert steps[0] == ["ssh", "someone@10.0.0.2", "mkdir -p $HOME/cloister/work/mirrors"]
    assert steps[1][:4] == ["bash", "-o", "pipefail", "-c"] and "git -C" in steps[1][4]
    assert f"ls-files -z | {RSYNC} --from0" in steps[1][4]
    assert steps[3][4].startswith(RSYNC + " ") and steps[4][4].startswith(RSYNC + " ")   # rsync's ssh: same options
    assert steps[2] == ["ssh", "someone@10.0.0.2", "cd $HOME/cloister && uv sync"]
    assert steps[3][4].endswith("repos.toml someone@10.0.0.2:cloister/repos.toml")
    assert steps[4][4].endswith("work/mirrors/ someone@10.0.0.2:cloister/work/mirrors/")
    assert not any("sudo" in str(c) for c in ran)
    out = capsys.readouterr().out
    lines = {line.split()[0]: line for line in out.splitlines() if line.startswith("  ")}
    assert lines["bwrap"].endswith("same") and lines["opencode"].endswith("same")
    assert "go1.23.0" in lines["go"] and "here: go version go1.22.2 linux/amd64" in lines["go"]
    assert lines["go"].endswith("DIFFERENT") and lines["npm"].endswith("MISSING")
    assert lines["dotnet"].endswith("on neither machine")
    assert "Missing on big: npm." in out and "Different on big: go." in out
    assert "makes results from the two machines incomparable" in out


def test_prepare_stops_at_a_failed_step(prepared, monkeypatch):
    ran = []
    monkeypatch.setattr(prepare.subprocess, "run", lambda cmd, **k: ran.append(cmd) or Done(1 if len(ran) == 2 else 0))
    with pytest.raises(SystemExit, match="this step failed, nothing after it was done:\n  git -C .* rsync"):
        prepare.prepare("big")
    assert len(ran) == 2


def test_prepare_report_when_all_is_the_same():
    lines, ready = prepare.compare("big", "desk", [("git", "git version 2.43.0", "git version 2.43.0"),
                                                   ("dotnet", None, None)])
    assert ready and lines[-1] == "big has what the tasks need, in the same versions as this machine."


# --- the command line ----------------------------------------------------------------------

@pytest.mark.parametrize("argv, expected", [
    (["run", "s.toml", "--repos", "SWE-bench-mini"], None),
    (["run", "s.toml", "--repos", "SWE-bench-mini", "--remote"], []),
    (["run", "s.toml", "--remote", "big", "small", "--repos", "SWE-bench-mini"], ["big", "small"]),
])
def test_remote_flag(monkeypatch, argv, expected):
    from cloister import cli, setups
    seen = []
    monkeypatch.setattr(sys, "argv", ["cloister", *argv])
    monkeypatch.setattr(setups, "load_setup", lambda path, variant=None: {"name": "s"})
    monkeypatch.setattr(run, "run", lambda *a: seen.append(a))
    cli.main()
    assert seen[0][-1] == expected and seen[0][-2] == 1


def test_cluster_prepare_and_worker_commands(monkeypatch):
    from cloister import cli
    seen = []
    monkeypatch.setattr(prepare, "prepare", lambda machine, dry_run: seen.append((machine, dry_run)))
    monkeypatch.setattr(worker, "main", lambda: seen.append("worker"))
    monkeypatch.setattr(sys, "argv", ["cloister", "cluster", "prepare", "big", "--dry-run"])
    cli.main()
    monkeypatch.setattr(sys, "argv", ["cloister", "worker"])
    cli.main()
    assert seen == [("big", True), "worker"]

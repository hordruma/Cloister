import json
from pathlib import Path

import pytest

from cloister import cluster as cl
from cloister.setups import load_setup

REPO = Path(__file__).resolve().parent.parent
IMAGE = "example.org/llama.cpp@sha256:0000"
DEFAULTS = '''[defaults]
"-c" = 65536
"-np" = 2
"-fa" = "on"
"-ctk" = "q8_0"
"-ctv" = "q8_0"
"--fit" = "on"
"--metrics" = true
'''

# The shape of the cluster the shipped setups s1..s4 were written for, with example addresses.
TWO = f'''image = "{IMAGE}"
{DEFAULTS}
[machines.laptop]
address = "10.0.0.2"
[machines.workstation]
ssh = "someone@10.0.0.1"
address = "10.0.0.1"

[servers.laptop]
machine = "laptop"
gpus = "all"
port = 8090
alias = "laptop"
model = "a/small.gguf"
[servers.writer-moe]
machine = "workstation"
gpus = [0]
port = 8090
alias = "writer"
model = "a/moe.gguf"
[servers.writer-dense]
machine = "workstation"
gpus = [0]
port = 8090
alias = "writer"
model = "a/dense.gguf"
[servers.planner]
machine = "workstation"
gpus = [1]
port = 8091
alias = "planner"
model = "a/big.gguf"
[servers.all-moe]
machine = "workstation"
gpus = [0, 1]
port = 8092
alias = "all"
model = "a/moe.gguf"
args = {{ "-c" = 131072, "-np" = 4 }}
'''

# Three machines: desk is where the benchmark runs, big and small are reached over ssh.
THREE = f'''image = "{IMAGE}"
{DEFAULTS}
[sandbox]
anything = "is left to the sandbox code"

[machines.desk]
address = "10.0.0.1"
hardware = "one 8 GB GPU, 32 GB RAM"
[machines.big]
ssh = "someone@10.0.0.2"
address = "10.0.0.2"
models_dir = "/srv/models"
hardware = {{ gpus = ["24 GB", "24 GB", "24 GB"], ram_gb = 128 }}
[machines.small]
ssh = "other@10.0.0.3"
address = "10.0.0.3"

[servers.desk-a]
machine = "desk"
gpus = [0]
port = 8090
alias = "local"
model = "a/small.gguf"
[servers.big-a]
machine = "big"
gpus = [0]
port = 8090
alias = "writer"
model = "a/w.gguf"
[servers.big-b]
machine = "big"
gpus = [1]
port = 8091
alias = "planner"
model = "a/p.gguf"
[servers.big-both]
machine = "big"
gpus = [0, 1]
port = 8092
alias = "all"
model = "a/w.gguf"
args = {{ "-c" = 131072, "-np" = 4, "--metrics" = false, "--jinja" = true }}
[servers.big-c]
machine = "big"
gpus = [2]
port = 8090
alias = "writer"
model = "a/other.gguf"
[servers.small-all]
machine = "small"
gpus = "all"
port = 8090
alias = "helper"
model = "a/h.gguf"
[servers.small-b]
machine = "small"
gpus = [3]
port = 8095
alias = "second"
model = "a/h2.gguf"
'''


def write(tmp_path, body, name="cluster.toml"):
    p = tmp_path / name
    p.write_text(body)
    return p


@pytest.fixture
def three(tmp_path):
    return cl.load_cluster(write(tmp_path, THREE))


# --- setups resolve to what they held before -------------------------------------------

LOCAL, WS = "http://127.0.0.1", "http://10.0.0.1"   # WS: the fixture's workstation address
BEFORE = {   # setup file -> name, then (role, base_url, model) as written in the files until 3 Dec 2026
    "s1-split": [("simple", f"{LOCAL}:8090/v1", "laptop"), ("hard", f"{WS}:8090/v1", "writer"),
                 ("planreview", f"{WS}:8091/v1", "planner"), ("helpers", f"{LOCAL}:8090/v1", "laptop")],
    "s2-workstation-alone": [("hard", f"{WS}:8090/v1", "writer"), ("planreview", f"{WS}:8091/v1", "planner"),
                             ("helpers", f"{WS}:8090/v1", "writer")],
    "s3-one-model-both-gpus": [("all", f"{WS}:8092/v1", "all")],
    "s4-laptop-alone": [("all", f"{LOCAL}:8090/v1", "laptop")],
}


@pytest.mark.parametrize("setup", BEFORE)
@pytest.mark.parametrize("variant", ["B", "C"])
def test_shipped_setups_resolve_as_before(tmp_path, monkeypatch, setup, variant):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, TWO)))
    cfg = load_setup(REPO / "setups" / f"{setup}.toml", variant)
    assert cfg["name"] == f"{setup}-{variant}"
    assert [(role, r["base_url"], r["model"]) for role, r in cfg["roles"].items()] == BEFORE[setup]


def test_example_file_loads_and_serves_the_shipped_setups(monkeypatch):
    example = REPO / "cluster.example.toml"
    c = cl.load_cluster(example)
    assert [n for n, m in c["machines"].items() if "ssh" not in m] == [c["local"]]
    monkeypatch.setenv("CLOISTER_CLUSTER", str(example))
    for setup in BEFORE:
        load_setup(REPO / "setups" / f"{setup}.toml", "B")


# --- resolution ---------------------------------------------------------------------

def test_resolve_local_is_loopback_remote_is_its_address(three):
    assert three["local"] == "desk"
    assert cl.resolve(three, "local")["base_url"] == "http://127.0.0.1:8090/v1"
    assert cl.resolve(three, "planner") == {"base_url": "http://10.0.0.2:8091/v1", "model": "planner",
                                            "machine": "big", "servers": ["big-b"]}
    assert cl.resolve(three, "helper")["base_url"] == "http://10.0.0.3:8090/v1"


def test_resolve_shared_alias_needs_same_machine_and_port(three, tmp_path):
    # big-a and big-c: alias writer, both on big:8090
    assert cl.resolve(three, "writer")["servers"] == ["big-a", "big-c"]
    for change in ('port = 8090\nalias = "writer"\nmodel = "a/other.gguf"',
                   'port = 8099\nalias = "writer"\nmodel = "a/other.gguf"'), \
                  ('machine = "big"\ngpus = [2]', 'machine = "small"\ngpus = [2]'):
        assert change[0] in THREE
        c = cl.load_cluster(write(tmp_path, THREE.replace(*change)))
        with pytest.raises(cl.ClusterError, match="not on the same machine and port"):
            cl.resolve(c, "writer")


def test_resolve_unknown_alias(three):
    with pytest.raises(cl.ClusterError, match="no server with alias 'nope'"):
        cl.resolve(three, "nope")


def test_cluster_path_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(tmp_path / "mine.toml"))
    assert cl.cluster_path() == tmp_path / "mine.toml"
    monkeypatch.delenv("CLOISTER_CLUSTER")
    assert cl.cluster_path() == REPO / "cluster.toml"


# --- which servers cannot run next to each other ------------------------------------------

@pytest.mark.parametrize("server, expected", [
    ("big-a", ["big-both", "big-c"]),          # big-both shares GPU 0; big-c has the same port
    ("big-b", ["big-both"]),                   # shares GPU 1
    ("big-both", ["big-a", "big-b"]),          # shares a GPU with each; big-c (GPU 2, :8090) stays
    ("big-c", ["big-a"]),                      # same port only
    ("small-all", ["small-b"]),                # "all" shares every GPU
    ("small-b", ["small-all"]),
    ("desk-a", []),                            # GPU 0 and :8090 on another machine are not in the way
])
def test_conflicts(three, server, expected):
    assert cl.conflicts(three, server) == expected


# --- the commands -----------------------------------------------------------------------

COMMON = "-fa on -ctk q8_0 -ctv q8_0 --fit on"


def test_start_remote(three):
    rm, run = cl.start_commands(three, "big-a")
    assert rm == "docker rm -f cluster-big-a cluster-big-both cluster-big-c >/dev/null 2>&1 || true"
    assert run == ("docker run -d --name cluster-big-a --gpus '\"device=0\"' -v /srv/models:/models:ro "
                   f"-p 10.0.0.2:8090:8080 {IMAGE} -m /models/a/w.gguf --host 0.0.0.0 --port 8080 "
                   f"-c 65536 -np 2 {COMMON} --metrics -a writer >/dev/null")
    assert cl.health_url(three, "big-a") == "http://10.0.0.2:8090/health"


def test_start_local_also_publishes_on_loopback(three):
    rm, run = cl.start_commands(three, "desk-a")
    assert rm == "docker rm -f cluster-desk-a >/dev/null 2>&1 || true"
    assert run == ("docker run -d --name cluster-desk-a --gpus '\"device=0\"' -v $HOME/models:/models:ro "
                   f"-p 127.0.0.1:8090:8080 -p 10.0.0.1:8090:8080 {IMAGE} -m /models/a/small.gguf "
                   f"--host 0.0.0.0 --port 8080 -c 65536 -np 2 {COMMON} --metrics -a local >/dev/null")
    assert cl.health_url(three, "desk-a") == "http://127.0.0.1:8090/health"


def test_start_args_override_defaults_in_place(three):
    run = cl.start_commands(three, "big-both")[1]
    assert "--gpus '\"device=0,1\"' " in run
    # -c and -np replaced where they stood, --metrics switched off, the new flag at the end
    assert run.endswith(f"--host 0.0.0.0 --port 8080 -c 131072 -np 4 {COMMON} --jinja -a all >/dev/null")


def test_start_all_gpus(three):
    assert " --gpus all -v $HOME/models:/models:ro -p 10.0.0.3:8090:8080 " in cl.start_commands(three, "small-all")[1]


def test_dry_run_prints_and_runs_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, THREE)))
    monkeypatch.setattr(cl.subprocess, "run", lambda *a, **k: pytest.fail("dry run ran a command"))
    monkeypatch.setattr(cl, "_healthy", lambda url: pytest.fail("dry run asked /health"))
    cl.main("start", "big-a", dry_run=True)
    out = capsys.readouterr().out.splitlines()
    assert out[0] == 'ssh someone@10.0.0.2 "docker rm -f cluster-big-a cluster-big-both cluster-big-c >/dev/null 2>&1 || true"'
    assert out[1].startswith('ssh someone@10.0.0.2 "docker run -d --name cluster-big-a --gpus \'\\"device=0\\"\' -v /srv/models:/models:ro ')
    assert out[2] == "# then wait for http://10.0.0.2:8090/health"
    cl.main("start", "desk-a", dry_run=True)
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "docker rm -f cluster-desk-a >/dev/null 2>&1 || true"
    assert out[1].startswith("docker run -d --name cluster-desk-a ")
    cl.main("stop", "small-b", dry_run=True)
    assert capsys.readouterr().out == 'ssh other@10.0.0.3 "docker rm -f cluster-small-b >/dev/null"\n'
    cl.main("status", dry_run=True)
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 3 and out[0].startswith("docker ps --filter name=cluster- ")
    assert out[1].startswith('ssh someone@10.0.0.2 "docker ps ') and out[2].startswith("ssh other@10.0.0.3 ")
    assert all("nvidia-smi --query-gpu=index,memory.used,memory.total" in line for line in out)


def test_start_runs_on_the_right_machine_and_waits(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, THREE)))
    ran, asked = [], []

    class Done:
        returncode = 0
    monkeypatch.setattr(cl.subprocess, "run", lambda cmd, **k: ran.append((cmd, k)) or Done())
    monkeypatch.setattr(cl, "_healthy", lambda url: asked.append(url) or len(asked) == 2)
    monkeypatch.setattr(cl.time, "sleep", lambda s: None)
    cl.main("start", "big-b")
    assert [c[0][:-1] for c in ran] == [["ssh", *cl.SSH_OPTIONS, "someone@10.0.0.2"]] * 2
    assert ran[0][0][-1] == "docker rm -f cluster-big-b cluster-big-both >/dev/null 2>&1 || true"
    assert ran[1][0][-1] == cl.start_commands(cl.load_cluster(), "big-b")[1]
    assert asked == ["http://10.0.0.2:8091/health"] * 2
    assert capsys.readouterr().out == "big-b ready on :8091\n"
    ran.clear()
    cl.main("stop", "desk-a")
    assert ran == [("docker rm -f cluster-desk-a >/dev/null", {"shell": True})]


def test_unknown_server(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, THREE)))
    with pytest.raises(SystemExit, match="unknown server 'nope'"):
        cl.main("start", "nope", dry_run=True)


# --- validation -----------------------------------------------------------------------

@pytest.mark.parametrize("old, new, message", [
    ('machine = "small"\ngpus = "all"', 'machine = "tiny"\ngpus = "all"', "server small-all: unknown machine 'tiny'"),
    ('port = 8095\n', '', r"server small-b: missing keys \['port'\]"),
    ('gpus = [3]\n', '', r"server small-b: missing keys \['gpus'\]"),
    ('alias = "second"\nmodel = "a/h2.gguf"\n', '', r"server small-b: missing keys \['alias', 'model'\]"),
    ('alias = "second"', 'alias = "second"\nurl = "x"', r"server small-b: unknown keys \['url'\]"),
    ('image = ', 'colour = "red"\nimage = ', r"cluster.toml: unknown keys \['colour'\]"),
    ('hardware = "one 8 GB GPU, 32 GB RAM"', 'gpu = "one"', r"machine desk: unknown keys \['gpu'\]"),
    ('[machines.desk]\naddress = "10.0.0.1"', '[machines.desk]', "machine desk: missing key address"),
    ('ssh = "other@10.0.0.3"\n', '', r"more than one local machine \(desk, small\)"),
    ('[machines.desk]\n', '[machines.desk]\nssh = "me@10.0.0.1"\n', "no local machine"),
    (f'image = "{IMAGE}"\n', '', "image"),
    ('gpus = [3]', 'gpus = "3"', "server small-b: gpus must be"),
    ('gpus = [3]', 'gpus = []', "server small-b: gpus must be"),
    ('port = 8095', 'port = "8095"', "server small-b: port must be"),
    ('model = "a/h2.gguf"', 'model = "/abs/h2.gguf"', "server small-b: model is a path under"),
    ('models_dir = "/srv/models"', 'models_dir = "models"', "machine big: models_dir must start with"),
    ('"-np" = 2\n', '"-np" = 2\n"--port" = 9\n', r"\[defaults\]: --port is set by cloister"),
    ('"-np" = 2\n', '"-np" = 2\nslots = 2\n', r"\[defaults\]: 'slots' is not a flag"),
    ('"--jinja" = true', '"-a" = "x"', "server big-both: args: -a is set by cloister"),
    ('[servers.small-b]', '[servers."small b"]', "name may only have"),
])
def test_validation(tmp_path, old, new, message):
    assert old in THREE
    with pytest.raises(cl.ClusterError, match=message):
        cl.load_cluster(write(tmp_path, THREE.replace(old, new, 1)))


def test_missing_file_says_what_to_do(tmp_path):
    with pytest.raises(cl.ClusterError, match="copy cluster.example.toml"):
        cl.load_cluster(tmp_path / "none.toml")


def test_sandbox_table_is_left_alone(three):
    assert "sandbox" not in three


# --- preflight and the hardware record -----------------------------------------------

def test_needs_health():
    assert cl.needs_health({"server": "writer", "base_url": "http://10.0.0.2:8090/v1"})
    assert cl.needs_health({"base_url": "http://127.0.0.1:11434/v1"})
    assert cl.needs_health({"base_url": "http://localhost:11434/v1"})
    assert cl.needs_health({"base_url": "http://[::1]:8090/v1"})
    assert not cl.needs_health({"base_url": "https://api.example.com/v1"})
    assert not cl.needs_health({"base_url": "http://10.0.0.2:8090/v1"})   # not from cluster.toml: like cloud


def test_describe_roles_has_the_hardware_and_no_ssh(three):
    roles = {"hard": {"server": "writer", "base_url": "http://10.0.0.2:8090/v1", "model": "writer"},
             "simple": {"server": "local", "base_url": "http://127.0.0.1:8090/v1", "model": "local"},
             "cloud": {"base_url": "https://api.example.com/v1", "model": "m", "api_key_env": "KEY"}}
    d = cl.describe_roles(roles, three)
    assert d["roles"] == {
        "hard": {"server": "writer", "base_url": "http://10.0.0.2:8090/v1", "machine": "big",
                 "servers": ["big-a", "big-c"]},
        "simple": {"server": "local", "base_url": "http://127.0.0.1:8090/v1", "machine": "desk",
                   "servers": ["desk-a"]},
        "cloud": {"base_url": "https://api.example.com/v1"}}
    assert d["machines"] == {
        "big": {"address": "10.0.0.2", "models_dir": "/srv/models", "local": False,
                "hardware": {"gpus": ["24 GB", "24 GB", "24 GB"], "ram_gb": 128}},
        "desk": {"address": "10.0.0.1", "models_dir": "~/models", "local": True,
                 "hardware": "one 8 GB GPU, 32 GB RAM"}}
    assert list(d["servers"]) == ["big-a", "big-c", "desk-a"]   # small and the unused servers are not in it
    assert d["servers"]["big-c"] == {"machine": "big", "gpus": [2], "port": 8090, "alias": "writer",
                                     "model": "a/other.gguf", "args": {}}
    assert d["image"] == IMAGE and d["defaults"]["-c"] == 65536
    text = json.dumps(d)
    assert "ssh" not in text and "someone" not in text and "other@" not in text


def test_describe_roles_without_cluster():
    roles = {"all": {"base_url": "https://api.example.com/v1", "model": "m"}}
    assert cl.describe_roles(roles, None) == {"roles": {"all": {"base_url": "https://api.example.com/v1"}},
                                              "machines": {}, "servers": {}}


def test_preflight_wants_health_from_cluster_and_loopback_roles_only(monkeypatch):
    import urllib.request

    from cloister import run

    def refuse(url, timeout=None):
        raise ConnectionRefusedError(url)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    cfg = {"agent": {"cmd": ["@opencode"]}, "roles": {
        "hard": {"server": "writer", "base_url": "http://10.0.0.2:8090/v1", "model": "writer"},
        "simple": {"base_url": "http://127.0.0.1:11434/v1", "model": "m"},
        "cloud": {"base_url": "https://api.example.com/v1", "model": "m"}}}
    with pytest.raises(SystemExit) as e:
        run.preflight(cfg, [])
    text = str(e.value)
    assert "role hard: http://10.0.0.2:8090 is not answering" in text
    assert "role simple: http://127.0.0.1:11434 is not answering" in text
    assert "cloud" not in text


def test_run_records_cluster_json(tmp_path, monkeypatch):
    from cloister import run
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, THREE)))
    setup = write(tmp_path, 'name = "x"\n[roles.all]\nserver = "planner"\n[agent]\ncmd = ["@opencode"]\n', "s.toml")
    run.record_cluster(load_setup(setup), tmp_path / "cluster.json")
    d = json.loads((tmp_path / "cluster.json").read_text())
    assert d["roles"]["all"]["servers"] == ["big-b"] and list(d["machines"]) == ["big"]
    assert "ssh" not in d["machines"]["big"] and d["machines"]["big"]["hardware"]["ram_gb"] == 128
    # a setup without cluster servers needs no cluster file
    monkeypatch.setenv("CLOISTER_CLUSTER", str(tmp_path / "missing.toml"))
    run.record_cluster({"roles": {"all": {"base_url": "https://api.example.com/v1", "model": "m"}}},
                       tmp_path / "cluster.json")
    assert json.loads((tmp_path / "cluster.json").read_text())["roles"] == {
        "all": {"base_url": "https://api.example.com/v1"}}


# --- lanes: several cables to one machine ------------------------------------------------

# desk (where the benchmark runs) has two cables, big has three, small has one.
LANES = f'''image = "{IMAGE}"
{DEFAULTS}
[machines.desk]
address = ["10.0.0.1", "10.0.1.1"]
[machines.big]
ssh = "someone@10.0.0.2"
address = ["10.0.0.2", "10.0.1.2", "10.0.2.2"]
[machines.small]
ssh = "other@10.0.0.3"
address = "10.0.0.3"

[servers.desk-a]
machine = "desk"
gpus = [0]
port = 8090
alias = "local"
model = "a/small.gguf"
[servers.w-moe]
machine = "big"
gpus = [0]
port = 8090
alias = "writer"
model = "a/moe.gguf"
[servers.w-dense]
machine = "big"
gpus = [0]
port = 8090
alias = "writer"
model = "a/dense.gguf"
[servers.plan]
machine = "big"
gpus = [1]
port = 8091
alias = "planner"
model = "a/p.gguf"
[servers.third]
machine = "big"
gpus = [2]
port = 8092
alias = "third"
model = "a/t.gguf"
[servers.fourth]
machine = "big"
gpus = [3]
port = 8093
alias = "fourth"
model = "a/f.gguf"
[servers.help]
machine = "small"
gpus = "all"
port = 8090
alias = "helper"
model = "a/h.gguf"
'''
PLAN = 'port = 8091\n'   # the line a `lane = ` is put after, for server plan


@pytest.fixture
def lanes(tmp_path):
    return cl.load_cluster(write(tmp_path, LANES))


def probes(monkeypatch, up):
    """Stand in for the /health probe: only the addresses in `up` answer. Returns the list
    the asked URLs are added to."""
    asked = []
    monkeypatch.setattr(cl, "_healthy", lambda url: asked.append(url) or url.split("/")[2].split(":")[0] in up)
    return asked


def test_address_is_one_or_a_list_in_lane_order(lanes):
    assert cl.addresses(lanes["machines"]["big"]) == ["10.0.0.2", "10.0.1.2", "10.0.2.2"]
    assert cl.addresses(lanes["machines"]["small"]) == ["10.0.0.3"]
    assert lanes["machines"]["small"]["address"] == "10.0.0.3"   # kept as written


@pytest.mark.parametrize("old, new, message", [
    ('address = ["10.0.0.1", "10.0.1.1"]', 'address = []', "machine desk: address must be one address, or a list"),
    ('address = ["10.0.0.1", "10.0.1.1"]', 'address = ["10.0.0.1", "10.0.0.1"]', "machine desk: address lists the same address twice"),
    ('address = ["10.0.0.1", "10.0.1.1"]', 'address = ["10.0.0.1", ""]', "machine desk: address must be"),
    ('address = ["10.0.0.1", "10.0.1.1"]', 'address = ["10.0.0.1", 7]', "machine desk: address must be"),
    ('address = "10.0.0.3"', 'address = 7', "machine small: address must be"),
    ('address = "10.0.0.3"', '', "machine small: missing key address"),
])
def test_address_validation(tmp_path, old, new, message):
    assert old in LANES
    with pytest.raises(cl.ClusterError, match=message):
        cl.load_cluster(write(tmp_path, LANES.replace(old, new)))


def test_servers_are_published_on_every_lane(lanes):
    run = cl.start_commands(lanes, "plan")[1]
    assert " -p 10.0.0.2:8091:8080 -p 10.0.1.2:8091:8080 -p 10.0.2.2:8091:8080 example.org/" in run
    assert run.count(" -p ") == 3
    run = cl.start_commands(lanes, "desk-a")[1]   # this machine: loopback first, as before
    assert " -p 127.0.0.1:8090:8080 -p 10.0.0.1:8090:8080 -p 10.0.1.1:8090:8080 example.org/" in run
    assert cl.start_commands(lanes, "help")[1].count(" -p ") == 1


def test_ports_are_spread_over_the_lanes_in_file_order(lanes):
    # big: 8090 (both writers), 8091, 8092, 8093 over three lanes; the fourth port wraps round
    assert lanes["lanes"] == {"desk": {8090: 0}, "big": {8090: 0, 8091: 1, 8092: 2, 8093: 0}, "small": {8090: 0}}
    assert [cl.lane_address(lanes, "big", p) for p in (8090, 8091, 8092, 8093)] == \
        ["10.0.0.2", "10.0.1.2", "10.0.2.2", "10.0.0.2"]


def test_lane_key_overrides_and_servers_sharing_a_port_share_it(tmp_path):
    c = cl.load_cluster(write(tmp_path, LANES.replace(PLAN, PLAN + "lane = 2\n")))
    assert c["lanes"]["big"] == {8090: 0, 8091: 2, 8092: 2, 8093: 0}   # the others keep their turn
    # one of the two writers names the lane: both use it
    c = cl.load_cluster(write(tmp_path, LANES.replace('model = "a/dense.gguf"', 'model = "a/dense.gguf"\nlane = 1')))
    assert c["lanes"]["big"][8090] == 1 and cl.resolve(c, "writer")["base_url"] == "http://10.0.1.2:8090/v1"
    both = LANES.replace('model = "a/moe.gguf"', 'model = "a/moe.gguf"\nlane = 1') \
                .replace('model = "a/dense.gguf"', 'model = "a/dense.gguf"\nlane = 1')
    assert cl.load_cluster(write(tmp_path, both))["lanes"]["big"][8090] == 1
    with pytest.raises(cl.ClusterError, match="server w-dense: lane 2 but server w-moe has lane 1; servers sharing a port"):
        cl.load_cluster(write(tmp_path, both.replace('"a/dense.gguf"\nlane = 1', '"a/dense.gguf"\nlane = 2')))
    # a machine with one address has lane 0 only
    one = 'alias = "helper"\n'
    assert cl.load_cluster(write(tmp_path, LANES.replace(one, one + "lane = 0\n")))["lanes"]["small"] == {8090: 0}
    with pytest.raises(cl.ClusterError, match="server help: lane 1 is out of range: machine small has 1 address, so lane 0 only"):
        cl.load_cluster(write(tmp_path, LANES.replace(one, one + "lane = 1\n")))


@pytest.mark.parametrize("lane", ["3", "-1", '"1"', "true", "1.0"])
def test_lane_out_of_range(tmp_path, lane):
    with pytest.raises(cl.ClusterError, match="server plan: lane .* is out of range: machine big has 3 addresses, so lane 0 to 2"):
        cl.load_cluster(write(tmp_path, LANES.replace(PLAN, PLAN + f"lane = {lane}\n")))


def test_resolve_uses_the_lane_address(lanes):
    assert cl.resolve(lanes, "writer") == {"base_url": "http://10.0.0.2:8090/v1", "model": "writer",
                                           "machine": "big", "servers": ["w-moe", "w-dense"]}
    assert cl.resolve(lanes, "planner")["base_url"] == "http://10.0.1.2:8091/v1"
    assert cl.resolve(lanes, "third")["base_url"] == "http://10.0.2.2:8092/v1"
    assert cl.resolve(lanes, "fourth")["base_url"] == "http://10.0.0.2:8093/v1"
    assert cl.resolve(lanes, "helper")["base_url"] == "http://10.0.0.3:8090/v1"
    assert cl.resolve(lanes, "local")["base_url"] == "http://127.0.0.1:8090/v1"   # this machine: loopback
    assert cl.health_url(lanes, "plan") == "http://10.0.1.2:8091/health"
    assert cl.health_url(lanes, "desk-a") == "http://127.0.0.1:8090/health"


def test_live_lane_up_is_used_and_nothing_else_is_asked(lanes, monkeypatch):
    asked = probes(monkeypatch, up={"10.0.0.2", "10.0.1.2", "10.0.2.2"})
    assert cl.resolve_live(lanes, "planner") == cl.resolve(lanes, "planner")
    assert asked == ["http://10.0.1.2:8091/health"]


def test_live_lane_down_takes_the_first_other_address_that_answers(lanes, monkeypatch):
    asked = probes(monkeypatch, up={"10.0.0.2", "10.0.2.2"})
    found = cl.resolve_live(lanes, "planner")
    assert found == {**cl.resolve(lanes, "planner"), "base_url": "http://10.0.0.2:8091/v1"}
    assert asked == ["http://10.0.1.2:8091/health", "http://10.0.0.2:8091/health"]
    asked = probes(monkeypatch, up={"10.0.2.2"})   # own lane first, then the others in list order
    assert cl.resolve_live(lanes, "planner")["base_url"] == "http://10.0.2.2:8091/v1"
    assert asked == [f"http://{a}:8091/health" for a in ("10.0.1.2", "10.0.0.2", "10.0.2.2")]
    asked = probes(monkeypatch, up={"10.0.1.2", "10.0.2.2"})   # lane 0 down: next in order is lane 1
    assert cl.resolve_live(lanes, "writer")["base_url"] == "http://10.0.1.2:8090/v1"
    assert asked == ["http://10.0.0.2:8090/health", "http://10.0.1.2:8090/health"]


def test_live_all_down_keeps_the_lane_address(lanes, monkeypatch):
    asked = probes(monkeypatch, up=set())
    assert cl.resolve_live(lanes, "planner") == cl.resolve(lanes, "planner")
    assert asked == [f"http://{a}:8091/health" for a in ("10.0.1.2", "10.0.0.2", "10.0.2.2")]


def test_live_one_address_or_this_machine_is_never_probed(lanes, three, monkeypatch):
    monkeypatch.setattr(cl, "_healthy", lambda url: pytest.fail(f"probed {url}"))
    assert cl.resolve_live(lanes, "helper") == cl.resolve(lanes, "helper")     # small: one address
    assert cl.resolve_live(lanes, "local") == cl.resolve(lanes, "local")       # desk: two, but local
    for alias in ("local", "writer", "planner", "all", "helper", "second"):    # every machine has one address
        assert cl.resolve_live(three, alias) == cl.resolve(three, alias)


LANE_SETUP = '''name = "x"
[roles.hard]
server = "writer"
[roles.planreview]
server = "planner"
[roles.helpers]
server = "writer"
[roles.simple]
server = "local"
[roles.far]
server = "helper"
[roles.cloud]
base_url = "https://api.example.com/v1"
model = "m"
[agent]
cmd = ["@opencode"]
'''


def test_load_setup_falls_back_once_per_server_and_the_same_way_each_time(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, LANES)))
    setup = write(tmp_path, LANE_SETUP, "s.toml")
    asked = probes(monkeypatch, up={"10.0.0.2"})   # lane 1 of big is dead
    cfg = load_setup(setup)
    assert {role: r["base_url"] for role, r in cfg["roles"].items()} == {
        "hard": "http://10.0.0.2:8090/v1", "planreview": "http://10.0.0.2:8091/v1",
        "helpers": "http://10.0.0.2:8090/v1", "simple": "http://127.0.0.1:8090/v1",
        "far": "http://10.0.0.3:8090/v1", "cloud": "https://api.example.com/v1"}
    # writer asked once though two roles use it; small (one address) and this machine not asked
    assert asked == ["http://10.0.0.2:8090/health", "http://10.0.1.2:8091/health", "http://10.0.0.2:8091/health"]
    # the token meter loads the setup again, through the same function: same answer
    assert load_setup(setup)["roles"] == cfg["roles"]


def test_cluster_json_shows_lane_address_and_fallback(tmp_path, monkeypatch):
    from cloister import run
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, LANES)))
    probes(monkeypatch, up={"10.0.0.2"})   # lane 1 of big is dead
    cfg = load_setup(write(tmp_path, LANE_SETUP, "s.toml"))
    monkeypatch.setattr(cl, "_healthy", lambda url: pytest.fail("the record must not probe again"))
    run.record_cluster(cfg, tmp_path / "cluster.json")
    d = json.loads((tmp_path / "cluster.json").read_text())
    assert d["roles"] == {
        "hard": {"server": "writer", "base_url": "http://10.0.0.2:8090/v1", "machine": "big",
                 "servers": ["w-moe", "w-dense"], "lane": 0, "address": "10.0.0.2", "fallback": False},
        "planreview": {"server": "planner", "base_url": "http://10.0.0.2:8091/v1", "machine": "big",
                       "servers": ["plan"], "lane": 1, "address": "10.0.0.2", "fallback": True},
        "helpers": {"server": "writer", "base_url": "http://10.0.0.2:8090/v1", "machine": "big",
                    "servers": ["w-moe", "w-dense"], "lane": 0, "address": "10.0.0.2", "fallback": False},
        # this machine (loopback) and a machine with one address: as before, no lane keys
        "simple": {"server": "local", "base_url": "http://127.0.0.1:8090/v1", "machine": "desk",
                   "servers": ["desk-a"]},
        "far": {"server": "helper", "base_url": "http://10.0.0.3:8090/v1", "machine": "small",
                "servers": ["help"]},
        "cloud": {"base_url": "https://api.example.com/v1"}}
    assert d["machines"]["big"]["address"] == ["10.0.0.2", "10.0.1.2", "10.0.2.2"]   # the lanes, in order
    assert d["machines"]["small"]["address"] == "10.0.0.3"
    assert "ssh" not in json.dumps(d) and "someone" not in json.dumps(d)


def test_status_lists_lanes_and_their_ports(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, LANES.replace(PLAN, PLAN + "lane = 0\n"))))
    ran = []

    class Done:
        returncode = 0
    monkeypatch.setattr(cl.subprocess, "run", lambda cmd, **k: ran.append(cmd) or Done())
    cl.main("status")
    assert capsys.readouterr().out.splitlines() == [
        "desk:",
        "  lane 0  10.0.0.1  ports 8090 (desk-a)",
        "  lane 1  10.0.1.1  no server ports",
        "big:",
        "  lane 0  10.0.0.2  ports 8090 (w-moe, w-dense), 8091 (plan), 8093 (fourth)",
        "  lane 1  10.0.1.2  no server ports",
        "  lane 2  10.0.2.2  ports 8092 (third)",
        "small:",
        "  lane 0  10.0.0.3  ports 8090 (help)",
    ]
    assert ran == [cl.STATUS_COMMAND, ["ssh", *cl.SSH_OPTIONS, "someone@10.0.0.2", cl.STATUS_COMMAND],
                   ["ssh", *cl.SSH_OPTIONS, "other@10.0.0.3", cl.STATUS_COMMAND]]


def test_start_waits_on_the_lane_address(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(write(tmp_path, LANES)))
    monkeypatch.setattr(cl.subprocess, "run", lambda *a, **k: pytest.fail("dry run ran a command"))
    cl.main("start", "plan", dry_run=True)
    out = capsys.readouterr().out.splitlines()
    assert " -p 10.0.0.2:8091:8080 -p 10.0.1.2:8091:8080 -p 10.0.2.2:8091:8080 " in out[1]
    assert out[2] == "# then wait for http://10.0.1.2:8091/health"

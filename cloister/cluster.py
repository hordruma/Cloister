"""The machines and the model servers on them, described in one file: cluster.toml.

cluster.toml (repo root, git-ignored; another path with CLOISTER_CLUSTER) lists the
machines, and which llama.cpp server runs on which machine and GPUs.
cluster.example.toml explains every key. From that one file come:

  - the server commands:    cloister cluster start <server> | stop <server> | status
  - the setups' endpoints:  a role with `server = "<alias>"` (see setups.py)
  - the hardware record:    results/<run>/cluster.json (see run.py)
  - the task slots:         cloister run --remote, cloister cluster prepare <machine>
                            (a machine's `slots` and `dir`; see remote.py, prepare.py)

Servers are llama.cpp in Docker, one container per server, named cluster-<server>.

Lanes: a machine linked by several cables lists one address per cable, in order: lane 0,
lane 1, ... Its servers listen on every lane, and each server port is given one lane, so
the traffic of different servers travels over different cables (see `lanes` below).
"""
from __future__ import annotations

import ipaddress
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

from .util import ROOT

TOP_KEYS = {"image", "defaults", "machines", "servers", "sandbox"}   # [sandbox]: read by sandbox code, not here
MACHINE_KEYS = {"ssh", "address", "models_dir", "hardware", "slots", "dir"}
NOT_RECORDED = {"ssh", "slots", "dir"}   # machine keys that stay out of results/<run>/cluster.json
SERVER_KEYS = {"machine", "gpus", "port", "alias", "model", "args", "lane"}
SERVER_REQUIRED = ("machine", "gpus", "port", "alias", "model")
# llama-server flags the start command sets itself; not allowed in [defaults] or args
RESERVED_FLAGS = {"-m", "--model", "-a", "--alias", "--host", "--port"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")   # goes into the container name
CONTAINER_PORT = 8080
HEALTH_TRIES, HEALTH_PAUSE = 200, 3   # as the workstation script: up to 10 minutes


class ClusterError(ValueError):
    pass


def cluster_path() -> Path:
    return Path(os.environ.get("CLOISTER_CLUSTER") or ROOT / "cluster.toml")


def _check_args(where: str, args) -> dict:
    if not isinstance(args, dict):
        raise ClusterError(f"{where}: must be a table of llama-server flags, e.g. \"-c\" = 65536")
    for flag, value in args.items():
        if not flag.startswith("-"):
            raise ClusterError(f"{where}: {flag!r} is not a flag; write it as llama-server takes it, e.g. \"-c\"")
        if flag in RESERVED_FLAGS:
            raise ClusterError(f"{where}: {flag} is set by cloister (from model, alias and port)")
        if not isinstance(value, (bool, int, float, str)):
            raise ClusterError(f"{where}: {flag} must be a number, a string, or true/false")
    return dict(args)


def load_cluster(path: Path | None = None) -> dict:
    """Read and check cluster.toml. Returns image, defaults, machines, servers, plus
    `local` (the name of the machine without `ssh`) and `path`."""
    path = Path(path) if path else cluster_path()
    if not path.exists():
        raise ClusterError(f"no cluster file at {path}: copy cluster.example.toml to cluster.toml "
                           f"and describe your machines (or set CLOISTER_CLUSTER)")
    raw = tomllib.loads(path.read_text())
    unknown = set(raw) - TOP_KEYS
    if unknown:
        raise ClusterError(f"{path}: unknown keys {sorted(unknown)}")
    image = raw.get("image")
    if not isinstance(image, str) or not image:
        raise ClusterError(f"{path}: image (the llama.cpp Docker image) is not set")
    defaults = _check_args(f"{path}: [defaults]", raw.get("defaults", {}))

    machines = {}
    if not isinstance(raw.get("machines"), dict) or not raw["machines"]:
        raise ClusterError(f"{path}: no [machines.<name>] described")
    for name, m in raw["machines"].items():
        where = f"{path}: machine {name}"
        if not isinstance(m, dict):
            raise ClusterError(f"{where}: must be a table")
        unknown = set(m) - MACHINE_KEYS
        if unknown:
            raise ClusterError(f"{where}: unknown keys {sorted(unknown)}")
        if "address" not in m or m["address"] == "":
            raise ClusterError(f"{where}: missing key address")
        listed = addresses(m)
        if not listed or not all(isinstance(a, str) and a for a in listed):
            raise ClusterError(f"{where}: address must be one address, or a list of addresses, one per "
                               f"cable: [\"10.10.10.1\", \"10.10.11.1\"]")
        if len(set(listed)) != len(listed):
            raise ClusterError(f"{where}: address lists the same address twice")
        if "ssh" in m and (not isinstance(m["ssh"], str) or not m["ssh"]):
            raise ClusterError(f"{where}: ssh must be like \"user@host\"; leave it out for the machine "
                               f"the benchmark runs on")
        models_dir = m.get("models_dir", "~/models")
        if not isinstance(models_dir, str) or not (models_dir.startswith("/") or models_dir.startswith("~/")):
            raise ClusterError(f"{where}: models_dir must start with / or ~/")
        # Task slots for `cloister run --remote` (remote.py). On the machine without ssh
        # `slots` is not used: its slots are the run's --parallel.
        if type(m.get("slots", 0)) is not int or m.get("slots", 0) < 0:
            raise ClusterError(f"{where}: slots must be a whole number, 0 or more: how many tasks "
                               f"it runs at once for `cloister run --remote`")
        if "dir" in m and (not isinstance(m["dir"], str) or not m["dir"].startswith(("/", "~/"))
                           or m["dir"].rstrip("/") in ("", "~")):
            raise ClusterError(f"{where}: dir (where Cloister is checked out on it) must be a folder "
                               f"starting with / or ~/, e.g. \"~/cloister\"")
        if m.get("slots") and "ssh" in m and "dir" not in m:
            raise ClusterError(f"{where}: has slots, so it needs dir too: where Cloister is checked "
                               f"out on it, e.g. dir = \"~/cloister\"")
        machines[name] = {**m, "models_dir": models_dir}
    local = [name for name, m in machines.items() if "ssh" not in m]
    if not local:
        raise ClusterError(f"{path}: no local machine: exactly one machine must have no ssh "
                           f"(the one the benchmark runs on)")
    if len(local) > 1:
        raise ClusterError(f"{path}: more than one local machine ({', '.join(local)}): exactly one "
                           f"machine may lack ssh; give the others ssh = \"user@host\"")

    servers = {}
    lanes: dict = {name: {} for name in machines}   # machine -> {port: lane index}
    chosen: dict = {}                               # (machine, port) -> (lane, server) from `lane = `
    if not isinstance(raw.get("servers", {}), dict):
        raise ClusterError(f"{path}: servers must be tables, [servers.<name>]")
    for name, s in raw.get("servers", {}).items():
        where = f"{path}: server {name}"
        if not NAME.fullmatch(name):
            raise ClusterError(f"{where}: name may only have letters, digits, _ . -")
        if not isinstance(s, dict):
            raise ClusterError(f"{where}: must be a table")
        unknown = set(s) - SERVER_KEYS
        if unknown:
            raise ClusterError(f"{where}: unknown keys {sorted(unknown)}")
        missing = [k for k in SERVER_REQUIRED if k not in s]
        if missing:
            raise ClusterError(f"{where}: missing keys {missing}")
        if s["machine"] not in machines:
            raise ClusterError(f"{where}: unknown machine {s['machine']!r}; have {', '.join(machines)}")
        gpus = s["gpus"]
        if gpus != "all" and not (isinstance(gpus, list) and gpus and len(set(gpus)) == len(gpus)
                                  and all(type(g) is int and g >= 0 for g in gpus)):
            raise ClusterError(f"{where}: gpus must be a list of GPU indexes like [0] or [0, 1], or \"all\"")
        if type(s["port"]) is not int or not 0 < s["port"] < 65536:
            raise ClusterError(f"{where}: port must be a port number")
        for key in ("alias", "model"):
            if not isinstance(s[key], str) or not s[key]:
                raise ClusterError(f"{where}: {key} must be a non-empty string")
        if s["model"].startswith(("/", "~")):
            raise ClusterError(f"{where}: model is a path under the machine's models_dir, not an absolute path")
        count = len(addresses(machines[s["machine"]]))
        if "lane" in s:
            if type(s["lane"]) is not int or not 0 <= s["lane"] < count:
                raise ClusterError(f"{where}: lane {s['lane']!r} is out of range: machine {s['machine']} has "
                                   f"{count} address{'es' if count > 1 else ''}, so lane 0"
                                   f"{f' to {count - 1}' if count > 1 else ' only'}")
            lane, other = chosen.setdefault((s["machine"], s["port"]), (s["lane"], name))
            if lane != s["lane"]:
                raise ClusterError(f"{where}: lane {s['lane']} but server {other} has lane {lane}; servers "
                                   f"sharing a port on a machine share its lane")
        # the i-th distinct port of a machine, in file order, takes lane i mod (number of lanes)
        lanes[s["machine"]].setdefault(s["port"], len(lanes[s["machine"]]) % count)
        servers[name] = {**s, "args": _check_args(f"{where}: args", s.get("args", {}))}
    for (machine, port), (lane, _) in chosen.items():
        lanes[machine][port] = lane
    return {"path": str(path), "image": image, "defaults": defaults, "machines": machines,
            "servers": servers, "local": local[0], "lanes": lanes}


def addresses(machine: dict) -> list:
    """A machine's addresses in lane order; `address` is one address or a list of them."""
    a = machine["address"]
    return list(a) if isinstance(a, list) else [a]


def lane_address(cluster: dict, machine: str, port: int) -> str:
    """The address of the lane that a server port of a machine was given."""
    return addresses(cluster["machines"][machine])[cluster["lanes"][machine][port]]


def _server(cluster: dict, name: str) -> dict:
    if name not in cluster["servers"]:
        raise ClusterError(f"unknown server {name!r}; {cluster['path']} has "
                           f"{', '.join(cluster['servers']) or 'none'}")
    return cluster["servers"][name]


def is_local(cluster: dict, machine: str) -> bool:
    return machine == cluster["local"]


def slots(cluster: dict, machine: str) -> int:
    """How many tasks a machine runs at once for `cloister run --remote`; 0 = none."""
    return cluster["machines"][machine].get("slots", 0)


def shell_dir(cluster: dict, machine: str) -> str:
    """The machine's `dir` as a word for its shell (~/ becomes $HOME/)."""
    d = cluster["machines"][machine]["dir"].rstrip("/")
    return "$HOME" + shlex.quote(d[1:]) if d.startswith("~/") else shlex.quote(d)


# --- what setups and runs need -------------------------------------------------------

def resolve(cluster: dict, alias: str) -> dict:
    """The endpoint behind a served model name, as the file gives it: on this machine
    127.0.0.1, on another machine the address of the server's lane. Several servers may
    share an alias (two models for one role, started one at a time) if they are on the
    same machine and port."""
    names = [n for n, s in cluster["servers"].items() if s["alias"] == alias]
    if not names:
        have = sorted({s["alias"] for s in cluster["servers"].values()})
        raise ClusterError(f"no server with alias {alias!r} in {cluster['path']}; have {', '.join(have) or 'none'}")
    places = {(cluster["servers"][n]["machine"], cluster["servers"][n]["port"]) for n in names}
    if len(places) > 1:
        raise ClusterError(f"servers {', '.join(names)} all serve alias {alias!r} but not on the same "
                           f"machine and port; give them different aliases")
    machine, port = places.pop()
    host = "127.0.0.1" if is_local(cluster, machine) else lane_address(cluster, machine, port)
    return {"base_url": f"http://{host}:{port}/v1", "model": alias, "machine": machine, "servers": names}


def resolve_live(cluster: dict, alias: str) -> dict:
    """resolve(), for the start of a run (the run and the token meter both load the setup
    through this). Only for a server on another machine that has several lanes: if its
    lane does not answer /health, the machine's other addresses are tried in order and
    the first that answers is used; if none answers, the lane's own address stays (and
    preflight reports it). A machine with one address is never probed."""
    found = resolve(cluster, alias)
    machine = found["machine"]
    listed = addresses(cluster["machines"][machine])
    if is_local(cluster, machine) or len(listed) < 2:
        return found
    port = cluster["servers"][found["servers"][0]]["port"]
    own = lane_address(cluster, machine, port)
    for address in [own] + [a for a in listed if a != own]:
        if _healthy(f"http://{address}:{port}/health"):
            return {**found, "base_url": f"http://{address}:{port}/v1"}
    return found


def needs_health(role: dict) -> bool:
    """Preflight: a role served from the cluster, or from this machine, must answer /health.
    Other endpoints (cloud) have no /health."""
    if "server" in role:
        return True
    host = urllib.parse.urlsplit(role["base_url"]).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def describe_roles(roles: dict, cluster: dict | None) -> dict:
    """For results/<run>/cluster.json: the machines and servers behind a run's roles, as
    cluster.toml describes them, without the ssh values (no usernames in results). A role
    served from another machine that has several lanes also gets `lane` (the lane its
    server port was given), `address` (the one the run used) and `fallback` (true when
    that is not the lane's own address: see resolve_live)."""
    out: dict = {"roles": {}, "machines": {}, "servers": {}}
    for role, r in roles.items():
        if "server" not in r:
            out["roles"][role] = {"base_url": r["base_url"]}
            continue
        found = resolve(cluster, r["server"])
        out["roles"][role] = {"server": r["server"], "base_url": r["base_url"],
                              "machine": found["machine"], "servers": found["servers"]}
        m = cluster["machines"][found["machine"]]
        if not is_local(cluster, found["machine"]) and len(addresses(m)) > 1:
            port = cluster["servers"][found["servers"][0]]["port"]
            used = urllib.parse.urlsplit(r["base_url"]).hostname
            out["roles"][role].update(lane=cluster["lanes"][found["machine"]][port], address=used,
                                      fallback=used != lane_address(cluster, found["machine"], port))
        out["machines"][found["machine"]] = {**{k: v for k, v in m.items() if k not in NOT_RECORDED},
                                             "local": is_local(cluster, found["machine"])}
        for n in found["servers"]:
            out["servers"][n] = cluster["servers"][n]
    if out["servers"]:
        out["image"] = cluster["image"]
        out["defaults"] = cluster["defaults"]
    return out


# --- the server commands -------------------------------------------------------------

def server_args(cluster: dict, name: str) -> list[str]:
    """[defaults] with the server's own args laid over them, as command-line words."""
    words = []
    for flag, value in {**cluster["defaults"], **_server(cluster, name)["args"]}.items():
        if value is False:
            continue
        words.append(flag)
        if value is not True:
            words.append(str(value))
    return words


def conflicts(cluster: dict, name: str) -> list[str]:
    """The other servers that cannot run next to this one: same machine, and a shared GPU
    or the same port."""
    s = _server(cluster, name)
    out = []
    for other, o in cluster["servers"].items():
        if other == name or o["machine"] != s["machine"]:
            continue
        shared_gpu = s["gpus"] == "all" or o["gpus"] == "all" or set(s["gpus"]) & set(o["gpus"])
        if shared_gpu or o["port"] == s["port"]:
            out.append(other)
    return out


def start_commands(cluster: dict, name: str) -> list[str]:
    """Shell commands, to run on the server's machine: clear what is in the way, then start."""
    s = _server(cluster, name)
    m = cluster["machines"][s["machine"]]
    remove = " ".join(shlex.quote(f"cluster-{n}") for n in [name, *conflicts(cluster, name)])
    gpus = "all" if s["gpus"] == "all" else shlex.quote('"device=%s"' % ",".join(map(str, s["gpus"])))
    d = m["models_dir"]
    models = "$HOME" + shlex.quote(d[1:]) if d.startswith("~/") else shlex.quote(d)
    publish = [f"-p {shlex.quote(a)}:{s['port']}:{CONTAINER_PORT}" for a in addresses(m)]   # every lane
    if is_local(cluster, s["machine"]):
        publish.insert(0, f"-p 127.0.0.1:{s['port']}:{CONTAINER_PORT}")
    words = ["docker run -d", "--name", shlex.quote(f"cluster-{name}"), "--gpus", gpus,
             "-v", f"{models}:/models:ro", *publish, shlex.quote(cluster["image"]),
             "-m", shlex.quote("/models/" + s["model"]), "--host 0.0.0.0", f"--port {CONTAINER_PORT}",
             *map(shlex.quote, server_args(cluster, name)), "-a", shlex.quote(s["alias"])]
    return [f"docker rm -f {remove} >/dev/null 2>&1 || true", " ".join(words) + " >/dev/null"]


def stop_command(name: str) -> str:
    return f"docker rm -f {shlex.quote(f'cluster-{name}')} >/dev/null"


STATUS_COMMAND = ('docker ps --filter name=cluster- --format "{{.Names}}  {{.Status}}  {{.Ports}}"; '
                  "nvidia-smi --query-gpu=index,memory.used,memory.total --format=csv,noheader")


def lane_lines(cluster: dict, machine: str) -> list[str]:
    """For `status`: the machine's lanes, and which server ports (and servers) use which."""
    def on(port: int) -> str:
        return ", ".join(n for n, s in cluster["servers"].items() if (s["machine"], s["port"]) == (machine, port))
    lines = []
    for i, address in enumerate(addresses(cluster["machines"][machine])):
        ports = [f"{port} ({on(port)})" for port, lane in cluster["lanes"][machine].items() if lane == i]
        lines.append(f"  lane {i}  {address}  " + (f"ports {', '.join(ports)}" if ports else "no server ports"))
    return lines


def health_url(cluster: dict, name: str) -> str:
    s = _server(cluster, name)
    host = "127.0.0.1" if is_local(cluster, s["machine"]) else lane_address(cluster, s["machine"], s["port"])
    return f"http://{host}:{s['port']}/health"


def command_line(cluster: dict, machine: str, command: str) -> str:
    """The command as typed on the benchmark machine: as it is, or through ssh."""
    if is_local(cluster, machine):
        return command
    escaped = re.sub(r'([\\"$`])', r"\\\1", command)
    return f'ssh {shlex.quote(cluster["machines"][machine]["ssh"])} "{escaped}"'


SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]


def _run(cluster: dict, machine: str, command: str) -> int:
    if is_local(cluster, machine):
        return subprocess.run(command, shell=True).returncode
    return subprocess.run(["ssh", *SSH_OPTIONS, cluster["machines"][machine]["ssh"], command]).returncode


def _healthy(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            return b'"ok"' in resp.read()
    except Exception:
        return False


def main(action: str, server: str | None = None, dry_run: bool = False) -> None:
    try:
        cluster = load_cluster()
        machine = _server(cluster, server)["machine"] if action in ("start", "stop") else None
        if action == "start":
            commands = start_commands(cluster, server)
            url = health_url(cluster, server)
            if dry_run:
                for c in commands:
                    print(command_line(cluster, machine, c))
                print(f"# then wait for {url}")
                return
            for c in commands:
                if _run(cluster, machine, c) != 0:
                    raise SystemExit(f"{server} did not start: {command_line(cluster, machine, c)}")
            for _ in range(HEALTH_TRIES):
                if _healthy(url):
                    print(f"{server} ready on :{cluster['servers'][server]['port']}")
                    return
                time.sleep(HEALTH_PAUSE)
            raise SystemExit(f"{server} did not become ready; docker logs cluster-{server}")
        if action == "stop":
            c = stop_command(server)
            if dry_run:
                print(command_line(cluster, machine, c))
            elif _run(cluster, machine, c) == 0:
                print(f"stopped {server}")
            else:
                raise SystemExit(1)
            return
        failed = False
        for machine in cluster["machines"]:
            if dry_run:
                print(command_line(cluster, machine, STATUS_COMMAND))
                continue
            print(f"{machine}:")
            print("\n".join(lane_lines(cluster, machine)), flush=True)
            if _run(cluster, machine, STATUS_COMMAND) != 0:
                print(f"  (status of {machine} failed)", file=sys.stderr)
                failed = True
        if failed:
            raise SystemExit(1)
    except ClusterError as e:
        raise SystemExit(f"cluster: {e}")

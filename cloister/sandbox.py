"""Sandbox for everything that runs model-written code.

Every agent (OpenCode and every shell command it runs) and the tests run on its
code are wrapped in bubblewrap:

  * the whole system is read-only; only the given paths and the build caches are
    writable
  * setuid is ignored (bubblewrap sets no_new_privs), so sudo cannot elevate
  * the Docker socket is hidden
  * the home directory is hidden, except the toolchains and caches it needs, so
    ~/.ssh, credentials and other projects are not readable
  * the network stays on (model servers, Go module downloads)

Where a machine keeps its toolchains and OpenCode differs: the optional [sandbox]
table of cluster.toml (repo root, git-ignored; another path with CLOISTER_CLUSTER)
sets `read_only` (more home-directory paths to show read-only, on top of READ_ONLY
below) and `opencode`. Without it the defaults below apply.
"""
from __future__ import annotations

import os
import shutil
import tomllib
from pathlib import Path

from .util import ROOT

HOME = Path.home()
# Toolchains the tasks need, read-only (node lives under ~/.local/opt, dotnet under ~/.dotnet).
# Always shown; [sandbox] read_only adds to them. Paths that don't exist are skipped.
READ_ONLY = [HOME / ".local" / "opt", HOME / ".dotnet", HOME / ".local" / "bin"]
# Shared build caches, writable so modules and packages are not re-downloaded per task.
CACHES = {
    "GOPATH": HOME / "go",
    "GOMODCACHE": HOME / "go" / "pkg" / "mod",
    "GOCACHE": HOME / ".cache" / "go-build",
    "npm_config_cache": HOME / ".npm",
    "NUGET_PACKAGES": HOME / ".nuget" / "packages",
}
SNAP_OPENCODE = "/snap/opencode/current/bin/opencode"  # the real binary, not the snap launcher


def cluster_file() -> Path:
    return Path(os.environ.get("CLOISTER_CLUSTER") or ROOT / "cluster.toml")


def settings(path: Path | None = None) -> dict:
    """The [sandbox] table of cluster.toml; {} when the file or the table is missing."""
    path = path or cluster_file()
    if not path.exists():
        return {}
    try:
        table = tomllib.loads(path.read_text()).get("sandbox", {})
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{path}: not valid TOML: {e}") from None
    if not isinstance(table, dict):
        raise ValueError(f"{path}: sandbox must be a table: [sandbox]")
    return table


def read_only_paths(path: Path | None = None) -> list[Path]:
    """Home-directory paths every sandbox sees read-only: READ_ONLY, then the extra
    ones from [sandbox] read_only."""
    path = path or cluster_file()
    value = settings(path).get("read_only", [])
    if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
        raise ValueError(f"{path}: [sandbox] read_only: must be a list of paths, not {value!r}")
    return list(READ_ONLY) + [Path(p).expanduser() for p in value]


def opencode(path: Path | None = None) -> str:
    """The real OpenCode binary: [sandbox] opencode, else the snap's binary if it is
    there, else `opencode` on PATH. Raises only here, when an agent run needs it."""
    path = path or cluster_file()
    value = settings(path).get("opencode")
    if value is not None:
        if not isinstance(value, str):
            raise ValueError(f"{path}: [sandbox] opencode: must be a path, not {value!r}")
        binary = os.path.expanduser(value)
        if not os.path.exists(binary):
            raise RuntimeError(f"{path}: [sandbox] opencode: {binary} does not exist")
        return binary
    if os.path.exists(SNAP_OPENCODE):
        return SNAP_OPENCODE
    found = shutil.which("opencode")
    if found:
        return found
    raise RuntimeError(f"OpenCode not found: install it, or set opencode under [sandbox] in {path} "
                       "(see cluster.example.toml)")


def available() -> bool:
    return shutil.which("bwrap") is not None


def cache_env() -> dict[str, str]:
    env = {k: os.environ.get(k, str(v)) for k, v in CACHES.items()}
    # XDG_RUNTIME_DIR: on Linux .NET opens $XDG_RUNTIME_DIR/.dotnet/shm for named
    # mutexes (NuGet-Migrations). If that dir already exists on the host under
    # /run/user/<uid>, the read-only root bind makes mkdirat("session1") fail EROFS.
    env.update(DOTNET_CLI_HOME="/tmp/dotnet-home", DOTNET_NOLOGO="1",
               DOTNET_SKIP_FIRST_TIME_EXPERIENCE="1", DOTNET_CLI_TELEMETRY_OPTOUT="1",
               DOTNET_ROOT=str(HOME / ".dotnet"), XDG_RUNTIME_DIR="/tmp")
    return env


def wrap(cmd: list[str], writable: list[Path], cwd: Path | str,
         read_only: list[Path] | None = None) -> list[str]:
    if not available():
        raise RuntimeError("bubblewrap (bwrap) is required to run model-written code")
    args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--tmpfs", str(HOME)]
    for p in read_only_paths() + list(read_only or []):
        if Path(p).exists():
            args += ["--ro-bind", str(p), str(p)]
    for p in [*CACHES.values(), *writable]:
        Path(p).mkdir(parents=True, exist_ok=True)
        args += ["--bind", str(p), str(p)]
    socks = {os.path.realpath(s) for s in ("/run/docker.sock", "/var/run/docker.sock",
                                           "/run/containerd/containerd.sock") if os.path.exists(s)}
    for sock in sorted(socks):  # /var/run is a link to /run: hide each socket once
        args += ["--ro-bind", "/dev/null", sock]
    args += ["--unshare-pid", "--die-with-parent", "--new-session", "--chdir", str(cwd)]
    return args + list(cmd)

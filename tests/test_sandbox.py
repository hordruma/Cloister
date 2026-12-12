"""Machine-specific sandbox paths come from [sandbox] in cluster.toml. Fixture files only."""
from pathlib import Path

import pytest

from cloister import sandbox


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    """Point CLOISTER_CLUSTER at a fixture file; returns a function that writes it."""
    path = tmp_path / "cluster.toml"
    monkeypatch.setenv("CLOISTER_CLUSTER", str(path))

    def write(body: str) -> Path:
        path.write_text(body)
        return path
    return write


def ro_binds(args: list[str]) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == "--ro-bind" and args[i + 1] not in ("/", "/dev/null")]


def test_path_from_env(cluster, monkeypatch, tmp_path):
    assert sandbox.cluster_file() == tmp_path / "cluster.toml"
    monkeypatch.delenv("CLOISTER_CLUSTER")
    assert sandbox.cluster_file() == sandbox.ROOT / "cluster.toml"


def test_no_file_or_no_table_means_defaults(cluster):
    assert sandbox.settings() == {}
    assert sandbox.read_only_paths() == sandbox.READ_ONLY
    cluster('[machines.laptop]\nhost = "127.0.0.1"\n')  # the rest of the file is not ours
    assert sandbox.settings() == {}
    assert sandbox.read_only_paths() == sandbox.READ_ONLY


def test_default_read_only_is_the_three_toolchain_paths():
    home = Path.home()
    assert sandbox.READ_ONLY == [home / ".local" / "opt", home / ".dotnet", home / ".local" / "bin"]


def test_cache_env_redirects_xdg_runtime_dir_into_writable_tmp():
    """On Linux .NET opens $XDG_RUNTIME_DIR/.dotnet/shm for named mutexes (NuGet-Migrations);
    if /run/user/<uid>/.dotnet/shm exists on the host it is read-only inside bwrap."""
    env = sandbox.cache_env()
    assert env["XDG_RUNTIME_DIR"] == "/tmp"
    assert env["DOTNET_CLI_HOME"] == "/tmp/dotnet-home"


def test_read_only_adds_to_the_defaults_and_expands_home(cluster, tmp_path):
    cluster(f'[sandbox]\nread_only = ["~/.cargo", "{tmp_path}/tools"]\n')
    assert sandbox.read_only_paths() == [*sandbox.READ_ONLY, Path.home() / ".cargo", tmp_path / "tools"]
    cluster("[sandbox]\nread_only = []\n")
    assert sandbox.read_only_paths() == sandbox.READ_ONLY


def test_wrap_binds_configured_paths_that_exist(cluster, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: True)
    monkeypatch.setattr(sandbox, "CACHES", {})
    monkeypatch.setattr(sandbox, "READ_ONLY", [tmp_path / "default", tmp_path / "default-gone"])
    (tmp_path / "default").mkdir()
    (tmp_path / "tools").mkdir()
    (tmp_path / "npm").mkdir()
    wt = tmp_path / "wt"
    cluster(f'[sandbox]\nread_only = ["{tmp_path}/tools", "{tmp_path}/absent"]\n')
    args = sandbox.wrap(["true"], [wt], wt, read_only=[tmp_path / "npm"])
    # defaults first, then the configured extras, then the caller's; absent ones skipped
    assert ro_binds(args) == [str(tmp_path / "default"), str(tmp_path / "tools"), str(tmp_path / "npm")]
    assert args[:12] == ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                         "--tmpfs", "/tmp", "--tmpfs", str(Path.home())]
    assert args[-6:] == ["--unshare-pid", "--die-with-parent", "--new-session", "--chdir", str(wt), "true"]


def test_wrap_without_table_binds_the_defaults(cluster, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: True)
    monkeypatch.setattr(sandbox, "CACHES", {})
    monkeypatch.setattr(sandbox, "READ_ONLY", [tmp_path / "a", tmp_path / "gone", tmp_path / "b"])
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    wt = tmp_path / "wt"
    assert ro_binds(sandbox.wrap(["true"], [wt], wt)) == [str(tmp_path / "a"), str(tmp_path / "b")]


def test_opencode_from_table_wins(cluster, tmp_path, monkeypatch):
    binary = tmp_path / "opencode"
    binary.write_text("")
    snap = tmp_path / "snap-opencode"
    snap.write_text("")
    monkeypatch.setattr(sandbox, "SNAP_OPENCODE", str(snap))
    cluster(f'[sandbox]\nopencode = "{binary}"\n')
    assert sandbox.opencode() == str(binary)


def test_opencode_from_table_expands_home(cluster, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "opencode").write_text("")
    cluster('[sandbox]\nopencode = "~/opencode"\n')
    assert sandbox.opencode() == str(tmp_path / "opencode")


def test_opencode_from_table_must_exist(cluster, tmp_path):
    cluster(f'[sandbox]\nopencode = "{tmp_path}/nope"\n')
    with pytest.raises(RuntimeError, match=r"\[sandbox\] opencode: .*nope does not exist"):
        sandbox.opencode()


def test_opencode_falls_back_to_snap_then_path(cluster, tmp_path, monkeypatch):
    snap = tmp_path / "snap-opencode"
    monkeypatch.setattr(sandbox, "SNAP_OPENCODE", str(snap))
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: f"/on/path/{name}")
    assert sandbox.opencode() == "/on/path/opencode"  # no snap binary: PATH
    snap.write_text("")
    assert sandbox.opencode() == str(snap)  # snap binary there: it comes before PATH


def test_no_opencode_is_an_error_only_when_asked_for(cluster, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "SNAP_OPENCODE", str(tmp_path / "nope"))
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    import importlib
    import cloister.opencode_agent as agent
    importlib.reload(agent)  # importing the agent needs no OpenCode
    with pytest.raises(RuntimeError, match=r"OpenCode not found.*\[sandbox\]"):
        sandbox.opencode()


@pytest.mark.parametrize("body, key", [
    ('[sandbox]\nread_only = "~/.cargo"\n', "read_only"),
    ("[sandbox]\nread_only = [1]\n", "read_only"),
    ("[sandbox]\nopencode = 3\n", "opencode"),
])
def test_wrong_types_name_the_key(cluster, body, key):
    cluster(body)
    with pytest.raises(ValueError, match=rf"\[sandbox\] {key}: "):
        sandbox.read_only_paths() if key == "read_only" else sandbox.opencode()

import pytest

from cloister.setups import load_setup


def write(tmp_path, body):
    p = tmp_path / "s.toml"
    p.write_text(body)
    return p


BASE = '''name = "x"
[roles.all]
base_url = "http://h/v1"
model = "m"
[agent]
cmd = ["@opencode"]
[agent.models]
build = "all"
[agent.variants]
B = ["plan", "build", "test", "build"]
C = ["plan", "build", "test", "build", "review", "build"]
'''


def test_variant_picks_steps_and_name(tmp_path):
    cfg = load_setup(write(tmp_path, BASE), "C")
    assert cfg["agent"]["steps"][-2:] == ["review", "build"]
    assert cfg["name"] == "x-C" and cfg["variant"] == "C"


def test_variant_required(tmp_path):
    with pytest.raises(ValueError, match="--variant"):
        load_setup(write(tmp_path, BASE))


def test_unknown_step_rejected(tmp_path):
    with pytest.raises(ValueError, match="unknown steps"):
        load_setup(write(tmp_path, BASE.replace('"test"', '"tset"')), "B")


CLUSTER = '''image = "example.org/llama.cpp@sha256:0000"
[machines.here]
address = "10.0.0.1"
[machines.there]
ssh = "someone@10.0.0.2"
address = "10.0.0.2"
[servers.big]
machine = "there"
gpus = [0]
port = 8090
alias = "writer"
model = "a/w.gguf"
'''
SERVER_ROLE = BASE.replace('base_url = "http://h/v1"\nmodel = "m"\n', 'server = "writer"\n')


def test_server_role_resolves_to_base_url_and_model(tmp_path, monkeypatch):
    (tmp_path / "cluster.toml").write_text(CLUSTER)
    monkeypatch.setenv("CLOISTER_CLUSTER", str(tmp_path / "cluster.toml"))
    role = load_setup(write(tmp_path, SERVER_ROLE), "B")["roles"]["all"]
    assert role == {"server": "writer", "base_url": "http://10.0.0.2:8090/v1", "model": "writer"}


def test_server_role_errors_name_the_role(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(tmp_path / "cluster.toml"))
    with pytest.raises(ValueError, match="role all: no cluster file at .*copy cluster.example.toml"):
        load_setup(write(tmp_path, SERVER_ROLE), "B")
    (tmp_path / "cluster.toml").write_text(CLUSTER)
    with pytest.raises(ValueError, match="role all: no server with alias 'planner'"):
        load_setup(write(tmp_path, SERVER_ROLE.replace('"writer"', '"planner"')), "B")


@pytest.mark.parametrize("extra", ['base_url = "http://h/v1"\n', 'model = "m"\n'])
def test_role_has_server_or_base_url_not_both(tmp_path, monkeypatch, extra):
    (tmp_path / "cluster.toml").write_text(CLUSTER)
    monkeypatch.setenv("CLOISTER_CLUSTER", str(tmp_path / "cluster.toml"))
    with pytest.raises(ValueError, match="either server or base_url"):
        load_setup(write(tmp_path, SERVER_ROLE.replace('server = "writer"\n', 'server = "writer"\n' + extra)), "B")


def test_base_url_setups_need_no_cluster_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOISTER_CLUSTER", str(tmp_path / "missing.toml"))
    assert load_setup(write(tmp_path, BASE), "B")["roles"]["all"]["base_url"] == "http://h/v1"
    with pytest.raises(ValueError, match="base_url not set yet"):
        load_setup(write(tmp_path, BASE.replace('base_url = "http://h/v1"\n', '')), "B")


def test_role_api(tmp_path):
    """A role may use Anthropic's own API instead of an OpenAI-compatible one."""
    import pytest

    from cloister.opencode_agent import _config
    from cloister.setups import load_setup

    def setup(api):
        p = tmp_path / f"s-{api}.toml"
        p.write_text(f'[roles.all]\nbase_url = "https://example.invalid/v1"\nmodel = "m"\napi = "{api}"\n'
                     '[agent]\ncmd = ["@opencode"]\n[agent.models]\nbuild = "all"\n')
        return load_setup(p)

    conf = _config(setup("anthropic"), {"CLOISTER_URL_ALL": "http://127.0.0.1:1/t/r/t/all/v1"})
    assert conf["provider"]["cloister_all"]["npm"] == "@ai-sdk/anthropic"
    conf = _config(setup("openai"), {"CLOISTER_URL_ALL": "http://127.0.0.1:1/t/r/t/all/v1"})
    assert conf["provider"]["cloister_all"]["npm"] == "@ai-sdk/openai-compatible"
    with pytest.raises(ValueError, match="api must be one of"):
        setup("grpc")

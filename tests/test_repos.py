"""Repos come from a local file. These tests use fixture files only, never the real repos.toml."""
import re
import subprocess
from pathlib import Path

import pytest

from cloister import mine, report, repos, swebench, testers, validate
from cloister.repos import RepoSpec, load_repos, runner_for

EXAMPLE = Path(__file__).resolve().parent.parent / "repos.example.toml"

ONE = '''[svc]
github = "your-org/svc"
source = "prs"
test_file = '_test\\.go$'
runners = [['^e2e/', "skip"], ['_test\\.go$', "go"]]
'''


def write(tmp_path, body):
    p = tmp_path / "repos.toml"
    p.write_text(body)
    return p


def test_example_file_loads_and_shows_every_option():
    got = load_repos(EXAMPLE)
    assert all(spec.name == name and spec.github.startswith("your-") for name, spec in got.items())
    assert {s.source for s in got.values()} == {"prs", "commits"}
    assert {k for s in got.values() for _, k in s.runners} == set(repos.RUNNER_KINDS)
    assert {s.node_modules for s in got.values()} == {True, False}
    default = RepoSpec.__dataclass_fields__["ignore"].default
    assert {s.ignore == default for s in got.values()} == {True, False}
    # the default the example quotes in its comments is the real one
    assert f"'{default.pattern}'" in EXAMPLE.read_text()


def test_fields_defaults_and_runner_order(tmp_path):
    got = load_repos(write(tmp_path, ONE))
    assert list(got) == ["svc"]
    spec = got["svc"]
    assert (spec.name, spec.github, spec.source) == ("svc", "your-org/svc", "prs")
    assert spec.test_file == re.compile(r"_test\.go$")
    assert spec.runners == ((re.compile(r"^e2e/"), "skip"), (re.compile(r"_test\.go$"), "go"))
    assert spec.ignore == RepoSpec.__dataclass_fields__["ignore"].default
    assert spec.node_modules is False
    assert runner_for(spec, "e2e/a_test.go") is None  # first match wins, skip = not run
    assert runner_for(spec, "pkg/a_test.go") == "go"


def test_optional_keys_and_file_order(tmp_path):
    body = ONE.replace("[svc]", "[zeta]") + ONE.replace("[svc]", "[alpha]") + "ignore = '^gen/'\nnode_modules = true\n"
    got = load_repos(write(tmp_path, body))
    assert list(got) == ["zeta", "alpha"]
    assert got["alpha"].ignore == re.compile("^gen/") and got["alpha"].node_modules is True


def test_missing_file_means_no_repos(tmp_path):
    assert load_repos(tmp_path / "nope.toml") == {}


def test_path_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOISTER_REPOS", str(tmp_path / "mine.toml"))
    assert repos.repos_file() == tmp_path / "mine.toml"
    monkeypatch.delenv("CLOISTER_REPOS")
    assert repos.repos_file() == repos.ROOT / "repos.toml"


@pytest.mark.parametrize("body, key, why", [
    (ONE + 'colour = "red"\n', "colour", "unknown key"),
    (ONE.replace("'_test\\.go$'\nrunners", "'_test(\\.go$'\nrunners"), "test_file", "bad regex"),
    (ONE.replace("'^e2e/'", "'^e2e/['"), "runners[0]", "bad regex"),
    (ONE + "ignore = '*'\n", "ignore", "bad regex"),
    (ONE.replace('"go"]', '"gotest"]'), "runners[1]", "unknown runner kind 'gotest'"),
    (ONE.replace('"prs"', '"issues"'), "source", "unknown source 'issues'"),
    (ONE.replace('github = "your-org/svc"\n', ""), "github", "missing"),
    (ONE.replace("runners = [['^e2e/', \"skip\"], ", "runners = ['^e2e/', "), "runners[0]", "pair"),
    (ONE + 'node_modules = "yes"\n', "node_modules", "true or false"),
])
def test_bad_file_names_repo_and_key(tmp_path, body, key, why):
    with pytest.raises(ValueError) as e:
        load_repos(write(tmp_path, body))
    assert f"[svc] {key}: " in str(e.value) and why in str(e.value)


def test_top_level_value_is_not_a_repo(tmp_path):
    with pytest.raises(ValueError, match="github: must be a table"):
        load_repos(write(tmp_path, 'github = "your-org/svc"\n'))


def test_node_modules_flag_decides(tmp_path, monkeypatch):
    monkeypatch.setattr(repos, "REPOS", load_repos(EXAMPLE))
    assert repos.wants_node_modules("your-web-app")
    assert not repos.wants_node_modules("your-go-service")
    assert not repos.wants_node_modules("SWE-bench-mini")  # not in repos.toml: never


@pytest.mark.parametrize("command", [lambda: mine.mine([]), lambda: validate.validate([], None, 7)])
def test_commands_that_need_a_repo_say_the_file_is_missing(tmp_path, monkeypatch, command):
    monkeypatch.setenv("CLOISTER_REPOS", str(tmp_path / "repos.toml"))
    with pytest.raises(SystemExit) as e:
        command()
    assert "repos.toml is missing" in str(e.value) and "repos.example.toml" in str(e.value)
    (tmp_path / "repos.toml").write_text("")
    with pytest.raises(SystemExit, match="lists none"):
        command()


@pytest.mark.parametrize("name, why", [
    ("my:repo", "':'"), ('"org/repo"', "'/'"), ("my__repo", "'__'"), ("SWE-bench-mini", "taken by the SWE-bench tasks"),
])
def test_repo_names_that_collide_are_rejected(tmp_path, name, why):
    header = name if name.startswith('"') else f'"{name}"'
    with pytest.raises(ValueError) as e:
        load_repos(write(tmp_path, ONE.replace("[svc]", f"[{header}]")))
    assert f"[{name.strip(chr(34))}]: " in str(e.value) and why in str(e.value)
    assert swebench.REPO_NAME == "SWE-bench-mini"  # the name the loader refuses


DOTNET = ONE.replace('"go"]]', '"dotnet"]]')


@pytest.mark.parametrize("missing", ["dotnet_project", "dotnet_dir"])
def test_dotnet_runner_needs_project_and_dir(tmp_path, missing):
    keys = {"dotnet_project": 'dotnet_project = "engine/tests/T.csproj"\n', "dotnet_dir": 'dotnet_dir = "engine"\n'}
    got = load_repos(write(tmp_path, DOTNET + "".join(keys.values())))["svc"]
    assert (got.dotnet_project, got.dotnet_dir) == ("engine/tests/T.csproj", "engine")
    del keys[missing]
    with pytest.raises(ValueError, match=rf"\[svc\] {missing}: missing .*dotnet runner"):
        load_repos(write(tmp_path, DOTNET + "".join(keys.values())))
    with pytest.raises(ValueError, match=rf"\[svc\] {missing}: must be a path"):
        load_repos(write(tmp_path, DOTNET + "".join(keys.values()) + f"{missing} = 3\n"))


def test_dotnet_keys_not_needed_without_a_dotnet_runner(tmp_path):
    got = load_repos(write(tmp_path, ONE))["svc"]
    assert got.dotnet_project is None and got.dotnet_dir is None


# --- the agent's test step: commands follow from the repo's runner kinds ----------------

SPECS = r"""
[go-svc]
github = "your-org/go-svc"
source = "prs"
test_file = '_test\.go$'
runners = [['_test\.go$', "go"]]

[web]
github = "your-org/web"
source = "prs"
test_file = '^e2e/|\.test\.tsx?$'
runners = [['^e2e/', "skip"], ['\.test\.tsx?$', "jest"]]

[desktop]
github = "your-org/desktop"
source = "commits"
test_file = '^engine/tests/|\.test\.ts$'
runners = [['^engine/tests/.*\.cs$', "dotnet"], ['\.test\.ts$', "vitest"]]
dotnet_project = "engine/tests/Engine.Tests.csproj"
dotnet_dir = "engine"
"""
RELATED_ENV = {"CI": "1", "GOTOOLCHAIN": "auto", "GOFLAGS": "-buildvcs=false", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}


@pytest.fixture
def specs(tmp_path):
    return load_repos(write(tmp_path, SPECS))


@pytest.fixture
def calls(monkeypatch):
    """Nothing really runs: every command and node_modules set-up is recorded, in order."""
    log = []

    def sh(cmd, cwd=None, timeout=None, env=None, check=True, wt=None):
        log.append((cmd, cwd, {"timeout": timeout, "env": env, "check": check, "wt": wt}))
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
    monkeypatch.setattr(testers, "sh", sh)
    monkeypatch.setattr(testers, "node_modules", lambda wt: log.append(("node_modules", wt)))
    return log


def tree(wt, files):
    for f in files:
        (wt / f).parent.mkdir(parents=True, exist_ok=True)
        (wt / f).touch()
    return files


def test_related_go_module_in_a_subfolder(specs, calls, tmp_path):
    wt = tmp_path / "wt"
    files = tree(wt, ["svc/go.mod", "svc/main.go", "svc/internal/a/a.go", "svc/internal/a/b.go",
                      "tools/gen.go", "web/app.ts", "docs/x.md"])
    res = testers.related_tests(specs["go-svc"], wt, files)
    opts = {"timeout": testers.RELATED_TIMEOUT, "env": RELATED_ENV, "check": False, "wt": wt}
    assert calls == [  # one per package, run from the module's folder; tools/ has no go.mod above it
        (["go", "test", "-count=1", "."], wt / "svc", opts),
        (["go", "test", "-count=1", "./internal/a"], wt / "svc", opts),
    ]
    assert res["ran"] and res["passed"]


def test_related_jest_repo_with_a_skip_runner(specs, calls, tmp_path):
    wt = tmp_path / "wt"
    files = tree(wt, ["src/a.ts", "src/a.test.tsx", "e2e/x.spec.ts", "engine/n.ts", "README.md", "x.go"])
    res = testers.related_tests(specs["web"], wt, files)
    opts = {"timeout": testers.RELATED_TIMEOUT, "env": RELATED_ENV, "check": False, "wt": wt}
    assert calls == [  # skip is not a kind to run; no go although a .go file changed
        ("node_modules", wt),
        (["npx", "--no-install", "jest", "--ci", "--coverage=false", "--passWithNoTests", "--findRelatedTests",
          "src/a.ts", "src/a.test.tsx", "e2e/x.spec.ts", "engine/n.ts"], wt, opts),
    ]
    assert res["ran"] and res["passed"]
    calls.clear()
    assert testers.related_tests(specs["web"], wt, ["README.md", "x.go"])["ran"] is False
    assert calls == []


def test_related_vitest_and_dotnet_inside_and_outside_dotnet_dir(specs, calls, tmp_path):
    wt = tmp_path / "wt"
    files = tree(wt, ["src/a.ts", "engine/ui/b.ts", "engine/src/C.cs", "other/D.cs", "enginex/e.ts"])
    testers.related_tests(specs["desktop"], wt, files)
    opts = {"timeout": testers.RELATED_TIMEOUT, "env": RELATED_ENV, "check": False, "wt": wt}
    vitest = (["npx", "--no-install", "vitest", "related", "--run", "--passWithNoTests",
               "src/a.ts", "enginex/e.ts"], wt, opts)  # engine/ui/b.ts is under dotnet_dir: left out
    dotnet = (["dotnet", "test", "engine/tests/Engine.Tests.csproj", "--nologo"], wt, opts)
    assert calls == [("node_modules", wt), vitest, dotnet]
    for changed, expected in [
        (["engine/src/C.cs"], [dotnet]),                    # .cs under dotnet_dir: the test project
        (["other/D.cs"], []),                               # .cs elsewhere: nothing
        (["engine/ui/b.ts"], []),                           # JS under dotnet_dir: nothing
        (["src/a.ts", "enginex/e.ts", "other/D.cs"], [("node_modules", wt), vitest]),
    ]:
        calls.clear()
        res = testers.related_tests(specs["desktop"], wt, changed)
        assert calls == expected and res["ran"] is bool(expected)


def test_related_without_a_spec_runs_nothing(calls, tmp_path):
    res = testers.related_tests(None, tmp_path, ["a.go", "b.ts", "c.cs"])
    assert res == {"ran": False, "passed": True, "output": "no tests relate to the changed files"} and calls == []


def test_scoring_dotnet_uses_the_repos_test_project(specs, calls, tmp_path):
    wt = tmp_path / "wt"
    tree(wt, ["engine/tests/Engine.Tests.csproj", "engine/tests/FooTests.cs"])
    res = testers.run_units(specs["desktop"], wt, {"dotnet": ["engine/tests/FooTests.cs", "engine/tests/Gone.cs"]})
    assert [(cmd, cwd) for cmd, cwd, _ in calls] == [
        (["dotnet", "test", str(wt / "engine/tests/Engine.Tests.csproj"), "--nologo",
          "--filter", "FullyQualifiedName~FooTests"], wt)]
    assert res["engine/tests/FooTests.cs"]["passed"] and not res["engine/tests/Gone.cs"]["passed"]


def test_report_on_a_fresh_clone_says_there_are_no_results(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "RESULTS", tmp_path / "results")
    assert report.report(None).startswith("No results yet")
    assert report.report(["some-run"]).startswith("No results yet")
    assert not (tmp_path / "results").exists()

# Cloister

[![Status: Experimental Alpha](https://img.shields.io/badge/status-experimental%20alpha-amber)](CHANGELOG.md)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)
[![CI](https://github.com/hordruma/Cloister/actions/workflows/ci.yml/badge.svg)](https://github.com/hordruma/Cloister/actions/workflows/ci.yml)

> [!IMPORTANT]
> **Experimental Release (`v0.1.0-alpha.1`)** — Cloister is under active experimentation. Core multi-machine home-cluster management, bubblewrap sandboxing, remote SSH task slots, LAYA difficulty routing, and token metering have been validated on a two-machine Linux Thunderbolt 4 setup, while **additional heterogeneous mixed-model coding solve-rate runs and `> 2` machine topologies are still pending** (see [Home Cluster Architectures & Benchmarks](docs/benchmarks.md)). CLI flags and setup schemas may evolve between alpha releases.

Turn the machines on your desk—a workstation, a laptop, or more, linked by
Thunderbolt—into a **home multi-GPU LLM coding cluster**, and empirically
measure what every machine, model, and role split actually adds on real code.

Cloister is built to be two things together:

1. **A practical home LLM cluster over Thunderbolt (`cloister cluster`, [docs/thunderbolt.md](docs/thunderbolt.md)):**
   - Declares your machines, GPUs, Thunderbolt cable lanes, and pinned `llama.cpp`
     Docker model servers in one `cluster.toml` (`cloister cluster start | stop | status`),
     with zero `sudo` on remote machines.
   - Splits coding-agent roles across GPUs (**Planner & Reviewer**, **Coder / Writer**,
     **Helper / Explorer**, plus LAYA difficulty routing) on independent per-machine
     servers—so **unplugging your laptop never crashes a workstation server**, and
     switching to workstation-alone or laptop-alone is a single flag.
   - Pools CPU cores across machines (`cloister cluster prepare`, `cloister run --remote`)
     to run sandboxed coding tasks and test suites in parallel across every box on the link.
2. **An empirical harness to tune that cluster on real repo work (`cloister mine | validate | run | report`):**
   - Takes accepted PRs or commits from your own repos, has each cluster layout redo them
     from scratch inside a `bubblewrap` sandbox, and compares **solve rate, tokens, and
     wall-clock tasks/hour**—so you can test your own home cluster instead of guessing from
     synthetic token benchmarks.

![Turning a Desktop + Laptop Into a 3-GPU Home LLM Cluster Over Thunderbolt 4](docs/assets/cloister_shareable.png)

Built and tested on a two-GPU desktop workstation (`2× RTX 5070 Ti 32 GB + 125 GB DDR5`)
plus a laptop (`RTX 5060 8 GB + 62 GB DDR5`) over a single `40 Gb/s` Thunderbolt 4 cable;
that layout ships as the reference setup (full 3-way cluster data:
[docs/benchmarks.md](docs/benchmarks.md)).

Task sources:
- **Your own repos**, listed in `repos.toml` (git-ignored, so private repo names stay
  out of this repo). Copy `repos.example.toml`. Supported test runners: Go (`go test`),
  Jest, Vitest, and .NET (`dotnet test`).
- **SWE-bench Verified mini**: the published 50-task subset of SWE-bench Verified
  (25 Django, 25 Sphinx), scored by the official SWE-bench harness in Docker, as a public
  reference point.

## Requirements

- **Linux** with Python 3.12+, [`uv`](https://docs.astral.sh/uv/), `git`, and
  **bubblewrap** (`bwrap`) for sandboxing agents and tests.
- **Docker** (accessible without `sudo`) for running `llama.cpp` model servers and
  SWE-bench evaluations.
- [**OpenCode**](https://opencode.ai/) for running `@opencode` setups, plus the language
  toolchains your repos need (`go`, `node`/`npm`, `dotnet`).
- **GitHub CLI (`gh`)** logged in if you mine tasks from your own GitHub repos.
- **Passwordless SSH** (key login) and `rsync` if you use multiple machines.

## Your own machines

1. **Link the machines.** [docs/thunderbolt.md](docs/thunderbolt.md) is a manual guide
   for two or more machines. Only the two-machine case has been tested.
2. **Describe them.** Copy `cluster.example.toml` to `cluster.toml` (git-ignored) and
   list your machines, their GPUs, and which model server runs where. Any number of
   machines and servers.
3. **Start servers.** `uv run cloister cluster start <server>`; add `--dry-run` to see
   the Docker commands first. Remote machines are reached over ssh as an ordinary
   user who can run Docker; no sudo.
4. **List your repos.** Copy `repos.example.toml` to `repos.toml`. Or skip this and
   use only the public SWE-bench tasks.
5. **Write setups for your layout.** A setup (`setups/*.toml`) says which server
   plays which role. `s1`–`s4` are the example layout; copy and change them.
6. **Run and compare.** Every run records the machines and models it ran on in
   `results/<run>/cluster.json` (without usernames) and what each server actually
   served in `results/<run>/endpoints.json`, so results from different machines and
   configs can be told apart and compared.

### Using other machines' CPUs

The agent and the tests of every task run on the machine `cloister run` is started on,
so that machine's CPU limits how many tasks fit at once. With `--remote`, the other
machines in `cluster.toml` run tasks too. The machine the run starts on stays in charge:
it keeps the task queue, the LAYA score, the token meter, the API keys and the results.
Another machine adds **task slots**. A slot runs one task's agent and tests on that
machine, in the same sandbox, and sends the result back.

1. **`slots` and `dir`.** In `cluster.toml`, give the machine `slots = 8` (how many tasks
   it runs at once) and `dir = "~/cloister"` (where Cloister goes on it).
2. **`uv run cloister cluster prepare <machine>`** (`--dry-run` prints the commands).
   Over ssh and rsync, never sudo: it copies the code (the files git tracks) to `dir`,
   runs `uv sync` there, and copies `repos.toml` and the repo mirrors (`work/mirrors`).
   Then it lists `bwrap`, `git`, `uv`, OpenCode, `go`, `node`, `npm` and `dotnet` on that
   machine next to this machine's versions and flags every difference. It installs
   nothing else: what is missing you install yourself, where a login shell on that
   machine finds it (the `PATH` its `~/.profile` sets). A different OpenCode or toolchain
   version makes the two machines' results incomparable. Run it again after the code,
   `repos.toml` or the mirrors change here.
3. **`uv run cloister run <setup> --parallel 8 --remote`** uses every other machine that
   has slots; `--remote workstation` uses only the named ones. `--parallel` stays the
   number of tasks on this machine (pass `--parallel 0` with `--remote` to offload every
   repo task to the remote machines and keep this machine's CPU free). Without `--remote`
   nothing runs anywhere else.

- **Which machine orchestrates:** Cloister is symmetric—whichever machine omits `ssh` in
  its `cluster.toml` is the orchestrator (owns the queue, token meter, API keys, SWE-bench
  Docker images and `results/`). Running from the workstation avoids unplugging the
  orchestrator during long runs and avoids hairpin traffic to workstation models; running
  from the laptop keeps all private repos and results on the laptop and treats the
  workstation as a GPU + worker box.
- **What crosses Thunderbolt:** Cloister does *not* split one model's weights or tensors
  across machines. Each model server runs on one machine; only OpenAI/Anthropic HTTP/JSON
  requests, SSE token streams, SSH job JSON and `rsync` mirrors cross the link. When a
  remote task calls a model on its own machine, the call still hops through the
  orchestrator's token meter (negligible on a sub-millisecond Thunderbolt link) so one
  meter counts every token and cloud API keys never leave the orchestrator.
- **Task slots vs GPU server slots (`-np`):** Coding agents spend a noticeable share of
  each task running tools and tests rather than decoding tokens. Oversubscribing CPU task
  slots above your model server's `-np` (for example, `slots = 8` on a 20-core workstation
  feeding a 4–6 slot `llama-server`) keeps the GPUs saturated; just keep `-np × context`
  within VRAM so `llama.cpp` does not spill layers into system RAM.
- **SWE-bench tasks stay on the machine the run starts on**: their Docker images are
  only there. Only tasks of the repos in `repos.toml` go to another machine.
- Every result row says where the task ran (`host`). Machines with different CPUs give
  different **times** for the same task, not different **tokens**: every model call,
  from any machine, is counted by the one meter.
- Every command on another machine runs over ssh in a login shell
  (`ssh ... <machine> "bash -lc '<command>'"`), so tools under `~/.local/bin` are found.
  ssh never asks for a password (key login is required) and gives up on a dead link
  after about a minute.
- A machine that lets a task down (ssh fails, its worker ends without a result, it
  cannot reach the token meter) is not used for the rest of the run. The task goes back
  to this machine (even with `--parallel 0`, as a local fallback) and no error is counted.
- **With `--remote` the token meter can be reached from the other machines.** For the
  length of the run it listens on this machine's cluster address(es), not only on
  127.0.0.1. Anything on those machines can then use the run's model endpoints, and the
  API keys behind them, through the meter. Without `--remote` it listens on 127.0.0.1
  only.
- A machine with slots uses the sandbox defaults, unless the Cloister folder on it has a
  `cluster.toml` of its own with a `[sandbox]` table.
- "Tasks at once" counts the other machines' slots: each row's `parallel` is `--parallel`
  plus the slots of the machines in use when the run started, and `local_parallel` keeps
  `--parallel`. `results/<run>/cluster.json` records how many slots each machine gave
  (`task_slots`).
- **Tested on real two-machine hardware** (laptop + two-GPU workstation over Thunderbolt:
  `cluster prepare`, `oracle`/`noop` calibration, and end-to-end metered LLM runs).
  Multi-machine (`> 2`) remains untested.

## How a task works

1. **Mine.** Every merged PR (`source = "prs"`) or accepted commit
   (`source = "commits"`) that changed both code and tests becomes a candidate. The task text is the
   PR title and body, or the commit message.
2. **Validate.** The accepted tests are run on the code from *before* the change
   (they should fail) and on the accepted code (they should pass). Tests that go
   from fail to pass become the task's scoring tests. Tests that pass both times
   are regression checks. Tasks with no fail-to-pass test are dropped.
3. **Run.** A fresh copy of the repo at the before-change point goes to the
   setup's agent, with the accepted tests held back. Afterwards the tests are
   put back. **Solved** means every scoring test passes and no regression test
   broke.
4. **Meter.** Every model call goes through a local proxy that records tokens
   in and out per run, task and role, counted the same way for local and cloud
   models.
5. **Report.** One table per setup, repo and size: solved, median time, tokens
   per task, and tokens per solved task. A speed table follows it: measured tasks per hour,
   solved tasks per hour and output tokens per second, per number of tasks run at
   once, so each setup can be run at its own full power and compared on what its
   machines add. There is no combined score.

## Commands

```bash
uv sync
uv run cloister cluster status               # the model servers described in cluster.toml
uv run cloister cluster start writer-moe     # start one (stop <server> to stop it)
uv run cloister mine                         # candidates -> data/candidates/
uv run cloister validate --per-size 10       # sample 10 small/medium/large per repo -> data/validated/
uv run cloister run setups/oracle.toml       # calibration: must be ~100%
uv run cloister run setups/noop.toml         # calibration: must be 0%
uv run cloister run setups/s2-workstation-alone.toml --variant B             # a real setup (once filled in)
uv run cloister run setups/s2-workstation-alone.toml --variant C --parallel 4 --name s2-C-p4   # busy day
uv run cloister swebench-tasks               # the 50 SWE-bench Verified mini tasks
uv run cloister run setups/s4-laptop-alone.toml --variant B --repos SWE-bench-mini your-repo
uv run cloister rescore <run>                # re-score saved SWE-bench patches, fill LAYA scores, drop errored results
uv run cloister report                       # -> results/report.md
```

`laya`, `swebench` and `pyarrow` are regular dependencies on purpose: `uv run`
reinstalls the project *without* optional extras, which would otherwise silently remove
them mid-run.

**Safety checks.** Before a run starts, Cloister checks that the packages it needs
are installed and that every role's model server answers, and refuses to start
otherwise. During a run, it stops after 3 tasks in a row end in an error.

Size buckets count changed non-test lines: small < 60, medium < 400, large ≥ 400.
Accepted changes over **5,000 lines** are whole-app rewrites rather than tickets
and are left out.

**Round 1 leaves out slow-test tasks.** A task whose tests take over **5 minutes** is
switched off for runs and reports. It stays recorded as `slow`, so a later round can
bring it back with the one-hour limit (`ROUND1_MAX_TEST_SECONDS` in `cloister/repos.py`;
set `CLOISTER_TEST_TIMEOUT=300` when validating for round 1).

## Setups (`setups/`)

The files below are the example layout: a laptop with one GPU and a workstation with two.

| File | Setup |
|---|---|
| `s1-split.toml` | Laptop takes simple tasks; workstation GPU0 writes hard tasks; GPU1 (+RAM) plans and reviews |
| `s2-workstation-alone.toml` | Laptop unplugged (the fall-back path) |
| `s3-one-model-both-gpus.toml` | One model across both workstation GPUs, every role |
| `s4-laptop-alone.toml` | Laptop only |
| `s5-cloud.toml` | Cloud reference (shipped example: Claude Haiku 5.5 on Anthropic's API) |

Each role names a server from `cluster.toml` by its alias (`server = "writer"`). An
endpoint outside the cluster (cloud, Ollama) is given as an OpenAI-compatible
`base_url` and `model` instead. `api = "anthropic"` on a role makes the agent use
Anthropic's own Messages API there (prompt caching works); the key is read from the
environment variable named by `api_key_env`, by the token meter only, and is taken out
of the environment the agent and the tests run in.

**Agent: OpenCode**, configured as `cmd = ["@opencode"]`.
`[agent.models]` maps each OpenCode agent (`build`, `plan`, `review`) to a role.
Steps run in order in one OpenCode session. Each setup ships with two
**step variants**, chosen with `--variant`:

- **B:** plan with 1–5 acceptance criteria → build → test → one fix if the tests fail.
- **C:** B, then review against the criteria → fix.

`test` is run by Cloister, not a model. It runs the repo's own tests **related to
the changed files** (Go packages, `jest --findRelatedTests`, `vitest related`,
the repo's .NET tests), not the hidden scoring tests. If they pass, the fix step is
skipped. All steps share one time budget per task (`agent.timeout`).

**Helpers:** OpenCode's helper agents (`explore`, `general`,
`compaction`, `title`, `summary`) use the `helpers` role. In S1 that's the
laptop GPU. In S2 (laptop unplugged) it's the workstation. They keep their own
read-only permissions.

**`--parallel N`** runs N tasks at once (the busy-day test). Give such runs their
own `--name` so the report compares them. Each
task gets its own OpenCode config, data and cache under `work/opencode/`, so
your own OpenCode setup and history are never used or touched. Web fetch and
search are denied, and so is anything outside the repo copy.

`setups/smoke-opencode.toml` is a plumbing check using the laptop's tiny Ollama
model. It isn't a benchmark setup.

A setup with blank endpoints refuses to run.

## LAYA gate (S1)

`uv sync` installs [LAYA](https://huggingface.co/convaiinnovations/laya)
(Apache 2.0, package `laya==0.5.11`). It's loaded directly, not through
`laya.Router`: English checkpoint, pinned to revision `f2a26447`, `vegaml` off so
no second model is fetched, on the orchestrator GPU (about 30–120 ms per task after an
~9 s load, 843 MB). The only network use is downloading weights from Hugging Face, with
no telemetry.

Every real run records LAYA's `difficulty` score for every task (0 trivial to
3 hard, from `laya.router_questions()`). In S1, a task scoring below
`agent.simple_below` is written by the `simple` role (laptop), and anything else
by `hard` (GPU0). Out of the box LAYA scores almost all coding tasks between 1.6
and 2.3 with low confidence, so the cut-off matters. It's left unset on purpose:
run S4 (laptop alone), then pick the cut-off from the "LAYA cut-off check" table
in `cloister report`. S1 refuses to run until `agent.simple_below` is set.

**Gotcha:** Ollama cuts the context at its default length (often 2,048–4,096 tokens).
Any local setup served by Ollama needs `OLLAMA_CONTEXT_LENGTH` raised,
or the agent loses most of the repo and task.

## The cluster (`cluster.toml`)

Model servers are llama.cpp in Docker, with the same image digest on every machine.
`cluster.toml` describes the machines and the servers; `cloister cluster start |
stop <server>` and `cloister cluster status` run them. Starting a server first
removes the other servers in the file that share a GPU or a port with it on that
machine. Containers are named `cluster-<server>`; nothing else is touched.

The example layout (`cluster.example.toml`):

| Server | Alias and port | Where | Model |
|---|---|---|---|
| `laptop` | `laptop` :8090 | laptop GPU | Qwen3.5-4B Q4_K_M |
| `writer-moe` | `writer` :8090 | workstation GPU0 | Qwen3.6-35B-A3B UD-Q4_K_M (MoE) |
| `writer-dense` | `writer` :8090 | workstation GPU0 | Qwen3.6-27B IQ4_XS (dense) |
| `planner` | `planner` :8091 | workstation GPU1 + RAM | Qwen3.5-122B-A10B Q4_K_M |
| `all-moe` | `all` :8092 | both workstation GPUs (S3) | Qwen3.6-35B-A3B, 4 streams |

Two servers may share an alias and port (the two writers): one setup file then runs
against whichever is started, and `endpoints.json` records which it was.

**Several cables to one machine (lanes).** A machine's `address` is one address, or a
list with one address per cable: lane 0, lane 1, and so on. Its servers listen on every
address. Each server port gets one lane, in the order the ports appear in the file
(`lane = <index>` on a server overrides it), and a setup role reaches its server on that
lane's address. With two cables to the two-GPU workstation, the writer's requests take
one cable and the planner's the other. At the start of a run, a lane that does not
answer is replaced by the first other address of that machine that does;
`results/<run>/cluster.json` records the lane, the address used and whether it was a
fall-back. `cloister cluster status` lists the lanes and the ports on them.

- **Untested on real hardware.** It was built and unit-tested with a single cable
  connected. With one address per machine nothing changes.
- A cable pulled in the middle of a run is not handled.
- Don't expect faster inference from it. Requests and replies are small text, far
  below what one cable carries. What it gives is separate streams and a spare path at
  the start of a run. See [docs/thunderbolt.md](docs/thunderbolt.md), sections 4 and 7.

## Sandbox

Everything that runs model-written code runs in **bubblewrap** (`cloister/sandbox.py`):
the agent (OpenCode and every shell command it runs), every test on its code, and
npm installs. The system is read-only, only the repo copy, the task's own folder and
the build caches are writable, `sudo` can't raise privileges (no_new_privs), the Docker
socket is hidden, and the home directory is hidden apart from the toolchains. This was
added on 3 Dec 2026, after an unsandboxed agent used passwordless `sudo` to install
system packages and started a Docker container on the host. Each repo copy gets its
own `node_modules` folder linking the cached packages, so tools can write temp files
while the shared packages stay read-only.

Where your machine keeps its toolchains and OpenCode can be set in the optional
`[sandbox]` table of `cluster.toml` (see `cluster.example.toml`).

## Privacy

`data/`, `work/` and `results/` hold text and code from private repos. They are
git-ignored and stay on this machine. So do `repos.toml` (your repo names) and
`cluster.toml` (your usernames and addresses). The one exception is a machine you give
task slots: `cloister cluster prepare` copies `repos.toml` and the mirrors to it, and a
run with `--remote` sends it the tasks it runs. The repos are mirrored into `work/mirrors/`,
so your own working repo clones are never touched.

## License

Licensed under the [Apache License 2.0](LICENSE).

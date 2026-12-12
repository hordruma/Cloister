# Changelog

## 0.1.0a1 — Experimental Alpha (2026-12-12)

Initial public **experimental** preview of Cloister — a system for building and running a home multi-machine LLM coding cluster over Thunderbolt, and benchmarking/tuning it on real repository tasks.

> **Status note:** Core home-cluster server management, sandboxing, remote SSH task slots, LAYA routing, token metering, and 3-GPU throughput/KV benchmarks are validated on a two-machine Linux Thunderbolt 4 cluster, while **additional heterogeneous mixed-model coding solve-rate runs and `> 2` machine topologies are still pending**.

### Highlights
- **Task mining & validation (`cloister mine`, `cloister validate`):** Turns merged PRs or commits from repositories configured in local git-ignored `repos.toml` into reproducible fail-to-pass tasks (Go, Jest, Vitest, and .NET test runners), alongside **SWE-bench Verified mini** (`cloister swebench-tasks`).
- **Multi-machine cluster & remote CPU task slots (`cloister cluster`, `cloister run --remote`):** Manages pinned `llama.cpp` Docker containers across machines described in `cluster.toml`, supports multi-cable lane assignment, prepares remote worker checkouts via `rsync`/SSH without `sudo`, and schedules tasks across local and remote CPU slots with automatic local fallback.
- **Bubblewrap sandboxing (`cloister/sandbox.py`):** Wraps OpenCode agent steps, npm installs, related-test checks, and hidden scoring tests in a read-only root filesystem with hidden `$HOME`, masked container sockets, and `no_new_privs`.
- **Isolated repo copies (`cloister/workspace.py`):** Gives every task a standalone `.git` repository truncated strictly at the base commit so git tools work inside the sandbox without leaking future commits or touching working clones.
- **Unified token metering & reporting (`cloister/proxy.py`, `cloister report`):** Proxies OpenAI-compatible and native Anthropic Messages API streams (stripping API keys from agent/test environments) and reports quality, measured tasks/hour speed, and LAYA difficulty cut-off tables.
- **Documentation:** Step-by-step Linux Thunderbolt networking guide ([docs/thunderbolt.md](docs/thunderbolt.md)) and preliminary 2-node cluster throughput benchmarks ([docs/benchmarks.md](docs/benchmarks.md)).

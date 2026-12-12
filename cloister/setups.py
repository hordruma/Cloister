"""Load a setup file (setups/*.toml).

A setup = which model endpoint serves each role, plus the agent command that
does the work. See the README.

A role names its endpoint in one of two ways:
  server = "<alias>"       a model server of your cluster (cluster.toml), by served name
  base_url + model         any other OpenAI-compatible endpoint (cloud, Ollama)
After loading, every role has base_url and model either way. A server on a machine with
several cables is reached over its own lane, or at the start of a run over another one
if that lane does not answer (cluster.resolve_live).
"""
from __future__ import annotations

import tomllib
from pathlib import Path

from .cluster import ClusterError, load_cluster, resolve_live

ROLE_KEYS = {"server", "base_url", "model", "api_key_env", "auth", "where", "api"}


STEP_NAMES = {"plan", "build", "test", "review"}
# How the agent talks to a role's endpoint: OpenAI-compatible (default) or Anthropic's
# own Messages API (prompt caching works there; an OpenAI-compatible shim would lose it).
ROLE_APIS = {"openai", "anthropic"}


def load_setup(path: Path, variant: str | None = None) -> dict:
    """`variant` picks a step list from [agent.variants] (e.g. B or C)."""
    cfg = tomllib.loads(path.read_text())
    cfg.setdefault("name", path.stem)
    cfg.setdefault("roles", {})
    cfg.setdefault("agent", {})
    cluster = None   # cluster.toml is only read when a role refers to a server
    found_for: dict = {}   # alias -> endpoint: roles on the same server get the same answer
    for role, r in cfg["roles"].items():
        unknown = set(r) - ROLE_KEYS
        if unknown:
            raise ValueError(f"{path}: role {role}: unknown keys {sorted(unknown)}")
        if r.get("api", "openai") not in ROLE_APIS:
            raise ValueError(f"{path}: role {role}: api must be one of {sorted(ROLE_APIS)}")
        if "server" in r:
            if "base_url" in r or "model" in r:
                raise ValueError(f"{path}: role {role}: has server, so base_url and model must go "
                                 f"(a role has either server or base_url + model)")
            try:
                cluster = cluster or load_cluster()
                if r["server"] not in found_for:
                    found_for[r["server"]] = resolve_live(cluster, r["server"])
                found = found_for[r["server"]]
            except ClusterError as e:
                raise ValueError(f"{path}: role {role}: {e}") from None
            r["base_url"], r["model"] = found["base_url"], found["model"]
        elif not r.get("base_url"):
            raise ValueError(f"{path}: role {role}: base_url not set yet")
    cmd = cfg["agent"].get("cmd")
    if not cmd:
        raise ValueError(f"{path}: agent.cmd is not set - no agent has been chosen for this setup yet")
    if cmd[0] not in ("@oracle", "@noop") and not cfg["roles"]:
        raise ValueError(f"{path}: a real agent needs at least one role")
    variants = cfg["agent"].get("variants", {})
    if variants:
        if variant is None:
            raise ValueError(f"{path}: choose a step variant with --variant ({', '.join(variants)})")
        if variant not in variants:
            raise ValueError(f"{path}: unknown variant {variant!r}; have {', '.join(variants)}")
        cfg["agent"]["steps"] = variants[variant]
        cfg["variant"] = variant
        cfg["name"] = f"{cfg['name']}-{variant}"
    elif variant:
        raise ValueError(f"{path}: has no [agent.variants]")
    bad = set(cfg["agent"].get("steps", [])) - STEP_NAMES
    if bad:
        raise ValueError(f"{path}: unknown steps {sorted(bad)}")
    cfg["agent"].setdefault("timeout", 3600)
    return cfg

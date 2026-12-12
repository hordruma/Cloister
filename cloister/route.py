"""LAYA gate: scores how hard a task is on the orchestrator machine.

Uses the English LAYA checkpoint directly (not laya.Router), pinned to a reviewed
revision with vegaml off so no second model is fetched. The `difficulty` answer of
laya.router_questions() is a score from 0 (trivial) to 3 (hard).

Every non-calibration run records this score for every task, so the S1 cut-off
(`agent.simple_below`) can be chosen from real results: run S4 (laptop alone),
see which scores the laptop solves, then set the cut-off.
"""
from __future__ import annotations

import threading
import time

LAYA_REPO = "convaiinnovations/laya"
LAYA_REVISION = "f2a2644799bd06e89079b984c1a91fc23f0cb96e"

_agent = None
_lock = threading.Lock()


def available() -> bool:
    try:
        import laya  # noqa: F401
        return True
    except ImportError:
        return False


def _load():
    global _agent
    with _lock:
        return _load_locked()


def _load_locked():
    global _agent
    if _agent is None:
        import laya
        import torch
        _agent = laya.load(LAYA_REPO, revision=LAYA_REVISION, vegaml=False,
                           device="cuda" if torch.cuda.is_available() else "cpu")
    return _agent


def score(task_text: str) -> dict:
    import laya
    agent = _load()
    t0 = time.monotonic()
    with _lock:  # one forward pass at a time on the laptop GPU
        r = agent.system_one({"request": task_text}, laya.router_questions())
    a = r["answers"]
    return {
        "difficulty": a["difficulty"]["score"],
        "confidence": a["difficulty"].get("confidence"),
        "domain": a["domain"]["choice"],
        "ms": round((time.monotonic() - t0) * 1000, 1),
        "tokens_in": r.get("usage", {}).get("input_tokens", 0),
        "revision": LAYA_REVISION,
    }

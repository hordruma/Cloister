import pytest

from cloister.opencode_agent import route_build_role


def cfg(**agent):
    return {"agent": {"models": {"build": "hard"}, **agent}}


def test_no_route_uses_build_role():
    assert route_build_role(cfg(), None) == "hard"


def test_laya_cutoff_splits():
    c = cfg(route="laya", simple_below=1.8)
    assert route_build_role(c, {"difficulty": 1.79}) == "simple"
    assert route_build_role(c, {"difficulty": 1.8}) == "hard"


def test_cutoff_must_be_chosen():
    with pytest.raises(ValueError, match="simple_below"):
        route_build_role(cfg(route="laya"), {"difficulty": 1.0})


def test_slow_tasks_switched_off_in_round_1():
    from cloister.repos import in_scope
    base = {"code_lines": 100}
    assert in_scope({**base, "test_seconds": {"base": 20, "head": 40}})
    assert not in_scope({**base, "test_seconds": {"base": 20, "head": 2046}})
    assert not in_scope({**base, "slow": True})
    assert in_scope(base)  # SWE-bench tasks carry no test_seconds

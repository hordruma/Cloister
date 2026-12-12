"""The report shows speed next to quality."""
import json

from cloister import report, util


def test_speed_table(tmp_path, monkeypatch):
    monkeypatch.setattr(util, "RESULTS", tmp_path)
    monkeypatch.setattr(report, "RESULTS", tmp_path)
    run = tmp_path / "r1"
    run.mkdir()
    rows = [  # ts = when the task ended
        {"task": "a:1", "solved": True, "agent_seconds": 100, "test_seconds": 20, "parallel": 2, "ts": 1120},
        {"task": "a:2", "solved": False, "agent_seconds": 200, "test_seconds": 40, "parallel": 2, "ts": 1240},
        # a pause of an hour, then one more task at 8 at once
        {"task": "a:3", "solved": True, "agent_seconds": 50, "test_seconds": 10, "parallel": 8, "ts": 5060},
        {"task": "a:4", "solved": True, "agent_seconds": 999, "test_seconds": 1, "parallel": 8, "ts": 9000},  # not in scope
        {"task": "a:5", "solved": False, "agent_seconds": None, "parallel": 8, "ts": 9000},  # errored: no time
    ]
    (run / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    calls = [{"tokens_out": 400, "seconds": 4.0}, {"tokens_out": 600, "seconds": 2.0},
             {"tokens_out": 10, "seconds": 0.1}]  # too small to time: left out
    (run / "usage.jsonl").write_text("".join(json.dumps(c) + "\n" for c in calls))
    lines = report.speed(["r1"], {"a:1", "a:2", "a:3", "a:5"})
    table = [line for line in lines if line.startswith("| r1")]
    # 2 at once: both tasks ran side by side from t=1000 to t=1240 = 240 s -> 30 tasks/hour, half solved
    assert table[0] == "| r1 | 2 | 2 | 180 | 0.07 | 30.0 | 15.0 | 200 |"
    # 8 at once: one task of 60 s -> 60 tasks/hour (seven slots sat idle, and that shows)
    assert table[1] == "| r1 | 8 | 1 | 60 | 0.02 | 60.0 | 60.0 | 200 |"
    assert len(table) == 2
    assert report.speed(["missing"], set()) == []


def test_busy_hours_skips_pauses():
    rows = [{"ts": 3600, "agent_seconds": 3000, "test_seconds": 600},      # 0 .. 3600
            {"ts": 5400, "agent_seconds": 1800, "test_seconds": 1800},     # 1800 .. 5400 (overlaps)
            {"ts": 90000, "agent_seconds": 1800, "test_seconds": 0}]       # a day later: 0.5 h
    assert report._busy_hours(rows) == 2.0

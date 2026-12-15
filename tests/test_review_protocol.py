"""Protocol regressions, no historical scores or parameter search."""
import sqlite3
from contextlib import closing
import pytest

from scripts.eval_direction_accuracy import (
    deduplicate_event_clusters, evaluate_prospective_promotion_gates, summarize_prospective_ledger,
)


@pytest.mark.parametrize("patch,base", [
    ({"manski_lower": None}, {}), ({}, {"manski_upper": None}), ({"precision": 0.8999999}, {}),
    ({"paired_precision_diff_ci_low": float("inf")}, {}), ({"median_delay_delta_days": -float("inf")}, {}),
    ({}, {"precision": None}), ({"independent_clusters": 10.5}, {}),
])
def test_missing_or_invalid_measurements_cannot_pass(patch, base):
    candidate = dict(precision=0.90, manski_lower=0.88, paired_precision_diff_ci_low=0.01,
                     independent_clusters=10, recall_diff_ci_low=-0.05, median_delay_delta_days=1)
    baseline = dict(precision=0.85, manski_upper=0.86)
    assert evaluate_prospective_promotion_gates(candidate, baseline)["passed_all_gates"]
    assert not evaluate_prospective_promotion_gates(candidate | patch, baseline | base)["passed_all_gates"]


def test_action_late_in_cluster_cannot_be_counted_twice():
    rows = [
        dict(trade_date="2026-03-02", side=1),
        dict(trade_date="2026-03-03", side=1, policy_action_id="A"),
        dict(trade_date="2026-04-08", side=-1),
        dict(trade_date="2026-04-09", side=-1, policy_action_id="A"),
    ]
    groups = deduplicate_event_clusters(rows[::-1])
    assert len(groups) == 1 and groups[0]["events"] == rows


def test_nonoverlapping_windows_same_anchor():
    rows = [dict(trade_date="2026-06-30", window_start="2026-04-01", side=-1, anchor_report_date="2025-12-31"),
            dict(trade_date="2026-09-30", window_start="2026-07-01", side=-1, anchor_report_date="2025-12-31")]
    assert len(deduplicate_event_clusters(rows)) == 2
    rows[1]["window_start"] = "2026-06-30"
    assert len(deduplicate_event_clusters(rows)) == 1


def test_replay_after_cutover_is_never_prospective(tmp_path):
    path = tmp_path / "example.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE shadow_evidence_ledger(trade_date, module_name, record_kind)")
        db.executemany("INSERT INTO shadow_evidence_ledger VALUES ('2026-12-16','test',?)",
                       [("prospective_frozen",), ("historical_replay",), ("other",)])
    result = summarize_prospective_ledger(path)
    assert result["total_rows"] == 3
    assert result["prospective_by_module"] == {"test": {"prospective_frozen": 1}}

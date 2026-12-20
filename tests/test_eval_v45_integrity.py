"""离线对照组与折算样本门禁，测试不需要 Git 历史或生产数据库。"""
import subprocess

import pandas as pd
import pytest

from scripts import eval_v45_is_oos as ev


def test_nt_quarter_filter_counts_only_non_split_unique_rows():
    rows = pd.DataFrame({
        "code": ["510050", "510500", "159845", "159629"],
        "match_status": ["NT_UNIQUE_MATCH", "NT_UNIQUE_MATCH", "UNMATCHED", "NON_NT_UNIQUE_MATCH"],
        "has_split_in_q": [False, True, True, False],
        "purchase_yi": [0, 2.513, 1, 1],
    })
    eligible = ev._eligible_nt_rows(rows)
    assert eligible.code.tolist() == ["510050"]
    assert eligible.purchase_yi.sum() == 0


@pytest.mark.parametrize("flag", [None, ["False"], [0], pd.array([pd.NA], dtype="boolean")])
def test_reject_missing_or_ambiguous_split_metadata(flag):
    rows = pd.DataFrame({"match_status": ["NT_UNIQUE_MATCH"]})
    if flag is not None:
        rows["has_split_in_q"] = flag
    with pytest.raises(ValueError, match="has_split_in_q"):
        ev._eligible_nt_rows(rows)


def test_reject_empty_eligible_sample():
    rows = pd.DataFrame({"match_status": ["NT_UNIQUE_MATCH"], "has_split_in_q": [True]})
    with pytest.raises(ValueError, match="未折算"):
        ev._eligible_nt_rows(rows)


@pytest.mark.parametrize("status,kind", [(128, ""), (0, "tree"), (0, "commit\n")])
def test_historical_baseline_is_pinned_and_never_falls_back_to_head(monkeypatch, status, kind):
    def check_object(args, **kwargs):
        assert args == ["git", "--no-replace-objects", "cat-file", "-t",
                        "8a26565dde4b88ff5111b5bac6de1fa1163e6e4b"]
        return subprocess.CompletedProcess(args, status, stdout=kind)

    monkeypatch.setattr(subprocess, "run", check_object)
    if status == 0 and kind.strip() == "commit":
        assert ev._resolve_baseline_git_ref() == ev.PRE_M1_COMMIT
    else:
        with pytest.raises(RuntimeError, match="缺少 v4.4.0"):
            ev._resolve_baseline_git_ref()


def test_missing_git_stops_baseline_reconstruction(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(RuntimeError, match="Git"):
        ev._resolve_baseline_git_ref()

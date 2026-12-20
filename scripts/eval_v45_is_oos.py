"""
GJDJK v4.5.0 M1 严格时间切分（IS <=2024 / OOS 2025 / OOS 2026）改动前后隔离对比评估脚本：
  - 全程只读 data/gjdjk.db 与 data/backtest_5y.db，在 tempfile.TemporaryDirectory() 隔离副本上运行真实引擎；
  - Snapshot 1 (before_v4.4.0) 通过 `git archive --format=tar <pre-M1 ref> src config` 在隔离临时目录中
    提取 M1 改前代码（固定 v4.4.0 提交 8a26565）并于独立 Python 子进程重算。缺失该对象时停止评估。
  - 对比 Before (pre-M1 v4.4.0) 与 After (v4.5 F1-F5 修复版) 及 v4_locked 的 IS/OOS 指标、
    季频实名归属链精确率、零动作季误报、2026-06-30 cyrjg 约束、Lamp 5 一致性、守恒零违约与关键历史案例。
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.eval_direction_accuracy import build_quarterly_identity_chain
from src.analyzer import NationalTeamAnalyzer
from src.db import Database
from src.fetchers.holdings_ann import load_policy_events_seed

PROD_DB = ROOT / "data" / "gjdjk.db"
BT_DB = ROOT / "data" / "backtest_5y.db"
OUT_JSON = ROOT / "data" / "v4_backtest_out" / "v45_m1_is_oos_comparison.json"

BUY_CODES = {"STRONG_BUY", "MODERATE_BUY"}
SELL_CODES = {"STRONG_SELL", "MODERATE_SELL"}


def _date_to_q(d_s: str) -> str:
    yr, mm = d_s[:4], int(d_s[5:7])
    return (
        f"{yr}-03-31"
        if mm <= 3
        else (f"{yr}-06-30" if mm <= 6 else (f"{yr}-09-30" if mm <= 9 else f"{yr}-12-31"))
    )


def _extract_pos60(vt: str) -> float | None:
    m = re.search(r"60日分位\s*(\d+(?:\.\d+)?)%", vt or "")
    return float(m.group(1)) if m else None


def _load_logs_and_inv(db_path: Path) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]], int]:
    db = Database(db_path)
    all_logs = db.get_daily_logs(limit=3000)
    logs = {x["trade_date"]: x for x in all_logs if x.get("data_stage") == "VERIFIED"}
    with db.connect() as conn:
        inv_rows = conn.execute(
            "SELECT trade_date, code, h_est_yi, h_low_yi, h_high_yi, nt_dH_yi, nt_dF_yi FROM etf_inventory_daily"
        ).fetchall()
        bad_inv = conn.execute(
            """
            SELECT COUNT(*) FROM etf_inventory_daily i
            JOIN etf_daily d ON d.trade_date = i.trade_date AND d.code = i.code
            WHERE d.total_shares IS NOT NULL AND d.total_shares > 0
              AND (i.h_low_yi < -1e-4 OR i.h_est_yi < i.h_low_yi - 1e-4
                   OR i.h_high_yi < i.h_est_yi - 1e-4 OR i.h_high_yi > d.total_shares / 1e8 + 1e-3)
            """
        ).fetchone()[0]
    inv_map = {(r["trade_date"], r["code"]): dict(r) for r in inv_rows}
    return logs, inv_map, int(bad_inv)


def _split_metrics(
    logs: dict[str, dict[str, Any]],
    dates_sub: list[str],
    q_nt_truth: dict[str, dict[str, Any]],
    strict_zero_qs: set[str],
) -> dict[str, Any]:
    buy_days = [d for d in dates_sub if logs[d]["verdict_code"] in BUY_CODES]
    sell_days = [d for d in dates_sub if logs[d]["verdict_code"] in SELL_CODES]
    conf_days = [d for d in dates_sub if logs[d]["verdict_code"] in ("CONFLICT", "UNCERTAIN")]
    iso_days = [d for d in dates_sub if logs[d]["verdict_code"] == "ISOLATED_FLOW"]
    pb_days = [d for d in dates_sub if logs[d]["verdict_code"] == "WAVE_PULLBACK"]
    rot_days = [d for d in dates_sub if logs[d]["verdict_code"] == "ROTATION"]
    quiet_days = [d for d in dates_sub if logs[d]["verdict_code"] == "QUIET"]

    # Non-overlap directional episodes (gap <= 3 trading days within dates_sub)
    episodes: list[dict[str, Any]] = []
    for idx_d, d in enumerate(dates_sub):
        vc = logs[d]["verdict_code"]
        cur_d = 1 if vc in BUY_CODES else (-1 if vc in SELL_CODES else 0)
        if cur_d == 0:
            continue
        if episodes and episodes[-1]["dir"] == cur_d and idx_d - episodes[-1]["end_idx"] <= 3:
            episodes[-1]["end_idx"] = idx_d
            episodes[-1]["dates"].append(d)
        else:
            episodes.append(
                {"dir": cur_d, "start_idx": idx_d, "end_idx": idx_d, "start_date": d, "dates": [d]}
            )

    # Wave regime episodes (by episode_id)
    wr_eps: dict[str, list[str]] = defaultdict(list)
    for d in dates_sub:
        wr = (logs[d].get("meta") or {}).get("wave_regime") or {}
        ep_id = wr.get("episode_id")
        if ep_id:
            wr_eps[str(ep_id)].append(d)
    wr_short_eps = [k for k, ds in wr_eps.items() if len(ds) <= 2]

    # Opposite-sign BUY/SELL days (F1)
    opp_bs_days: list[str] = []
    for d in dates_sub:
        vc = logs[d]["verdict_code"]
        mid = logs[d].get("nt_est_mid_yi")
        if mid is None:
            continue
        if vc in BUY_CODES and float(mid) < 0.0:
            opp_bs_days.append(d)
        elif vc in SELL_CODES and float(mid) > 0.0:
            opp_bs_days.append(d)

    # Opposite-sign episodes
    opp_eps = sum(
        1 for ep in episodes if any(d in opp_bs_days for d in ep["dates"])
    )

    # Negative-R_ff HIGH_EVIDENCE_CORE days (F4)
    bad_hec_days: list[str] = []
    for d in dates_sub:
        m = logs[d].get("meta") or {}
        ev_tier = m.get("evidence_tier")
        w5 = (m.get("wave_regime") or {}).get("window_5") or {}
        rff_cum = w5.get("rff_cum_yi")
        vc = logs[d]["verdict_code"]
        if (
            ev_tier == "HIGH_EVIDENCE_CORE"
            and w5.get("rff_sufficient")
            and rff_cum is not None
        ):
            if (vc in BUY_CODES and float(rff_cum) <= 0.0) or (vc in SELL_CODES and float(rff_cum) >= 0.0):
                bad_hec_days.append(d)

    # Lamp 5 contradictions (F5)
    lamp5_bad: list[str] = []
    for d in dates_sub:
        l5 = next((l for l in (logs[d].get("lamps") or []) if l.get("id") == "counter_cyclical_context"), None)
        if not l5:
            continue
        vt = l5.get("value_text") or ""
        pos = _extract_pos60(vt)
        if pos is None:
            continue
        if ("高位" in vt and pos < 75.0) or ("低位" in vt and "反弹" not in vt and pos > 40.0):
            lamp5_bad.append(f"{d}:{vt}")

    # Audited quarterly precision & zero-action false positives (<= 2025-12-31)
    aud_dates = [d for d in dates_sub if "2021-10-01" <= d <= "2025-12-31" and _date_to_q(d) in q_nt_truth]
    q_buy_days = [d for d in aud_dates if logs[d]["verdict_code"] in BUY_CODES]
    q_buy_true = [d for d in q_buy_days if q_nt_truth[_date_to_q(d)]["label"] == "BUY"]
    buy_prec_pct = round(len(q_buy_true) / len(q_buy_days) * 100.0, 2) if q_buy_days else None

    zero_q_days = [d for d in aud_dates if _date_to_q(d) in strict_zero_qs]
    zero_q_fp_days = sum(1 for d in zero_q_days if logs[d]["verdict_code"] in (BUY_CODES | SELL_CODES))
    zero_q_fp_eps = sum(
        1
        for ep in episodes
        if ep["start_date"] in aud_dates and _date_to_q(ep["start_date"]) in strict_zero_qs
    )

    return {
        "n_verified": len(dates_sub),
        "buy_days": len(buy_days),
        "sell_days": len(sell_days),
        "conflict_or_uncertain_days": len(conf_days),
        "isolated_days": len(iso_days),
        "pullback_days": len(pb_days),
        "rotation_days": len(rot_days),
        "quiet_days": len(quiet_days),
        "non_overlap_episodes": len(episodes),
        "opp_episodes": opp_eps,
        "wave_regime_episodes": len(wr_eps),
        "wave_regime_len_le_2": wr_short_eps,
        "opp_bs_days": len(opp_bs_days),
        "opp_bs_dates": opp_bs_days,
        "bad_hec_days": len(bad_hec_days),
        "bad_hec_dates": bad_hec_days,
        "lamp5_mislabel_count": len(lamp5_bad),
        "lamp5_mislabels_sample": lamp5_bad[:5],
        "audited_q_buy_days": len(q_buy_days),
        "audited_q_buy_true_days": len(q_buy_true),
        "audited_q_buy_precision_pct": buy_prec_pct,
        "zero_action_q_fp_days": zero_q_fp_days,
        "zero_action_q_fp_episodes": zero_q_fp_eps,
    }


def _evaluate_model_snapshot(
    label: str,
    db_path: Path,
    q_nt_truth: dict[str, dict[str, Any]],
    strict_zero_qs: set[str],
) -> dict[str, Any]:
    logs, inv_map, bad_inv = _load_logs_and_inv(db_path)
    dates_all = sorted(logs.keys())

    splits = {
        "IS_le_2024": [d for d in dates_all if d <= "2024-12-31"],
        "OOS_2025": [d for d in dates_all if "2025-01-01" <= d <= "2025-12-31"],
        "OOS_2026": [d for d in dates_all if "2026-01-01" <= d <= "2026-11-30"],
        "ALL_5Y": dates_all,
    }
    split_res = {
        sp_name: _split_metrics(logs, ds, q_nt_truth, strict_zero_qs)
        for sp_name, ds in splits.items()
    }

    # Fixed external events recall & latencies
    fixed_external_events = [
        ("2023_10_huijin", "2023-10-23", "2023-10-31", "BUY"),
        ("2024_01_rescue", "2024-01-16", "2024-02-08", "BUY"),
        ("2024_07_rescue", "2024-07-17", "2024-07-26", "BUY"),
        ("2025_04_tariff", "2025-04-07", "2025-04-15", "BUY"),
        ("2026_01_sell", "2026-01-15", "2026-01-30", "SELL"),
        ("2026_10_buy_turn", "2026-10-09", "2026-10-23", "BUY"),
    ]
    ext_lat: dict[str, int | None] = {}
    ext_hits = 0
    for ev_k, s_d, e_d, want in fixed_external_events:
        si = next((i for i, dt in enumerate(dates_all) if dt >= s_d), None)
        ei = max((i for i, dt in enumerate(dates_all) if dt <= e_d), default=None)
        hit = None
        if si is not None and ei is not None and si <= ei:
            for k in range(si, ei + 1):
                lg = logs[dates_all[k]]
                vc = lg["verdict_code"]
                de = ((lg.get("meta") or {}).get("decision") or {}).get("daily_event") or {}
                de_dir = str(de.get("direction") or "NEUTRAL") if de.get("active") else "NEUTRAL"
                if (want == "BUY" and vc in BUY_CODES) or (want == "SELL" and vc in SELL_CODES) or de_dir == want:
                    hit = k - si
                    break
        ext_lat[ev_k] = hit
        if hit is not None:
            ext_hits += 1

    # 924 frenzy & 2024Q4 unwind & H_est trajectory
    def _sum_h(dt_str: str) -> float:
        return round(
            sum(v["h_est_yi"] for (td_s, _), v in inv_map.items() if td_s == dt_str and v["h_est_yi"] is not None),
            2,
        )

    q4_24_dates = [d for d in dates_all if "2024-10-14" <= d <= "2024-11-04"]
    q4_24_sum_mid = round(sum(float(logs[d]["nt_est_mid_yi"] or 0.0) for d in q4_24_dates), 2)
    q4_24_neg_tm = sum(
        1
        for d in q4_24_dates
        if (logs[d].get("nt_est_mid_yi") or 0.0) <= -float((logs[d].get("scale") or {}).get("T_m") or 40.0)
    )
    q4_24_sell_days = sum(1 for d in q4_24_dates if logs[d]["verdict_code"] in SELL_CODES)

    # 2025-04-07..08 rescue
    rescue_2504 = round(
        sum(float(logs[d]["nt_est_mid_yi"] or 0.0) for d in ("2025-04-07", "2025-04-08") if d in logs),
        2,
    )
    # 2025H2 false sells
    h2_25_sells = sum(
        1 for d in dates_all if "2025-07-01" <= d <= "2025-12-31" and logs[d]["verdict_code"] in SELL_CODES
    )
    # 2026H1 false buys & 2026 Oct-Nov false sells
    h1_26_buys = sum(
        1 for d in dates_all if "2026-01-01" <= d <= "2026-06-30" and logs[d]["verdict_code"] in BUY_CODES
    )
    oct_nov_26_sells = sum(
        1 for d in dates_all if "2026-10-01" <= d <= "2026-11-30" and logs[d]["verdict_code"] in SELL_CODES
    )

    # 2026-06-30 cyrjg institutional bound check
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cyrjg_rows = conn.execute(
            "SELECT code, direct_inst_shares, wide_inst_shares, inst_includes_internal, reconciled_ok FROM etf_holder_structure WHERE report_date = '2026-06-30'"
        ).fetchall()
    finally:
        conn.close()
    within_wide = 0
    wide_viol_yi = 0.0
    wide_viol_codes: list[str] = []
    direct_viol_yi = 0.0
    direct_viol_codes: list[str] = []
    for cr in cyrjg_rows:
        c = cr["code"]
        h_est = inv_map.get(("2026-06-30", c), {}).get("h_est_yi")
        if h_est is None:
            continue
        w_yi = (float(cr["wide_inst_shares"]) / 1e8) if cr["wide_inst_shares"] is not None else None
        d_yi = (float(cr["direct_inst_shares"]) / 1e8) if cr["direct_inst_shares"] is not None else None
        if w_yi is not None and float(h_est) <= float(w_yi) + 0.5:
            within_wide += 1
        elif w_yi is not None:
            wide_viol_yi += float(h_est) - float(w_yi)
            wide_viol_codes.append(f"{c}({h_est:.2f}>{float(w_yi):.2f})")
        if cr["inst_includes_internal"] in (0, 1) and int(cr["reconciled_ok"] or 1) == 1 and d_yi is not None:
            if float(h_est) > float(d_yi) + 0.5:
                direct_viol_yi += float(h_est) - float(d_yi)
                direct_viol_codes.append(f"{c}({h_est:.2f}>{float(d_yi):.2f})")

    # Key case inspection
    key_dates = [
        "2022-12-23",
        "2023-02-07",
        "2023-02-09",
        "2023-02-28",
        "2023-12-25",
        "2023-12-29",
        "2024-01-05",
        "2024-08-05",
        "2024-09-30",
        "2024-10-08",
        "2024-10-09",
        "2024-11-14",
        "2024-11-15",
        "2025-04-07",
        "2025-04-08",
        "2025-04-10",
        "2026-06-08",
        "2026-08-25",
        "2026-11-10",
        "2026-11-11",
        "2026-11-13",
        "2026-11-30",
    ]
    key_cases: dict[str, dict[str, Any]] = {}
    for kd in key_dates:
        lg = logs.get(kd)
        if not lg:
            continue
        m = lg.get("meta") or {}
        wr = m.get("wave_regime") or {}
        l5 = next((l for l in (lg.get("lamps") or []) if l.get("id") == "counter_cyclical_context"), {})
        key_cases[kd] = {
            "verdict_code": lg["verdict_code"],
            "evidence_tier": m.get("evidence_tier"),
            "nt_mid_yi": lg.get("nt_est_mid_yi"),
            "r_ff_yi": m.get("r_ff_yi"),
            "r_ff_pct": m.get("r_ff_pct"),
            "wave_transition": wr.get("wave_transition"),
            "regime_code": wr.get("regime_code"),
            "episode_id": wr.get("episode_id"),
            "w5_rff_cum_yi": (wr.get("window_5") or {}).get("rff_cum_yi"),
            "sum_h_est_yi": _sum_h(kd),
            "lamp5": l5.get("value_text"),
        }

    return {
        "label": label,
        "conservation_violations": bad_inv,
        "splits": split_res,
        "fixed_external_events_hit": f"{ext_hits}/{len(fixed_external_events)}",
        "fixed_event_latencies_td": ext_lat,
        "frenzy_924_intercept_pct": round(
            sum(1 for fd in ("2024-09-30", "2024-10-08") if logs.get(fd, {}).get("verdict_code") not in BUY_CODES)
            / 2.0
            * 100.0,
            1,
        ),
        "h_est_2024_09_27": _sum_h("2024-09-27"),
        "h_est_2024_10_09": _sum_h("2024-10-09"),
        "h_est_2024_11_04": _sum_h("2024-11-04"),
        "h_est_2024_12_31": _sum_h("2024-12-31"),
        "q4_2024_unwind_sum_mid_yi": q4_24_sum_mid,
        "q4_2024_unwind_neg_tm_days": q4_24_neg_tm,
        "q4_2024_unwind_sell_days": q4_24_sell_days,
        "rescue_2025_04_07_08_mid_yi": rescue_2504,
        "false_sell_2025h2": h2_25_sells,
        "false_buy_2026h1": h1_26_buys,
        "false_sell_2026_oct_nov": oct_nov_26_sells,
        "cyrjg_2026_06_30": {
            "total_etfs": len(cyrjg_rows),
            "within_wide_inst": within_wide,
            "wide_viol_yi": round(wide_viol_yi, 2),
            "wide_viol_codes": wide_viol_codes,
            "direct_viol_yi": round(direct_viol_yi, 2),
            "direct_viol_codes": direct_viol_codes,
        },
        "key_cases": key_cases,
    }


PRE_M1_COMMIT = "8a26565dde4b88ff5111b5bac6de1fa1163e6e4b"


def _copy_sqlite_readonly(src: Path, dst: Path) -> None:
    """Safely snapshot a SQLite DB (including WAL) via read-only URI backup."""
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _resolve_baseline_git_ref() -> str:
    """必须实际拥有 v4.4.0 提交。浅克隆的 HEAD 无法替代历史比较组。"""
    try:
        chk = subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "-t", PRE_M1_COMMIT],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise RuntimeError("重建 v4.4.0 基线需要可执行的 Git 和完整项目历史") from exc
    if chk.returncode != 0 or chk.stdout.strip() != "commit":
        raise RuntimeError(
            f"缺少 v4.4.0 基线提交 {PRE_M1_COMMIT}，请在含该提交的完整仓库中重试。"
            "浅克隆请先补齐历史，单独的源码 ZIP 无法重建对照组。"
        )
    return PRE_M1_COMMIT


def _reconstruct_before_v440_snapshot(before_db: Path, scratch_dir: Path) -> None:
    """Reconstruct pre-M1 v4.4.0 daily_logs/inventory in an isolated subprocess."""
    git_ref = _resolve_baseline_git_ref()
    head_dir = scratch_dir / "head_v440"
    head_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "--no-replace-objects", "archive", "--format=tar", git_ref, "src", "config"],
        cwd=str(ROOT),
        capture_output=True,
        check=True,
    )
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        tf.extractall(head_dir, filter="data")

    _copy_sqlite_readonly(PROD_DB, before_db)
    conn = sqlite3.connect(str(before_db))
    try:
        conn.execute("DELETE FROM daily_logs")
        conn.execute("DELETE FROM etf_inventory_daily")
        conn.commit()
    finally:
        conn.close()

    sub_code = f"""
import sys
from pathlib import Path
head_root = r"{head_dir}"
sys.path = [head_root] + [p for p in sys.path if Path(p or ".").resolve() != Path(r"{ROOT}").resolve()]
import src.analyzer as az
import src.config as cfg
assert str(Path(head_root).resolve()) in str(Path(az.__file__).resolve()), az.__file__
assert str(Path(head_root).resolve()) in str(Path(cfg.CONFIG_PATH).resolve()), cfg.CONFIG_PATH
from src.db import Database
from src.analyzer import NationalTeamAnalyzer
from src.fetchers.holdings_ann import load_policy_events_seed
db = Database(Path(r"{before_db}"))
db.upsert_announcements(load_policy_events_seed())
NationalTeamAnalyzer(db).recompute_all(min_log_date="2021-10-11", enable_wave_regime=True)
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(head_dir)
    subprocess.run(
        [sys.executable, "-c", sub_code],
        cwd=str(head_dir),
        env=env,
        check=True,
    )


def _eligible_nt_rows(chain: pd.DataFrame) -> pd.DataFrame:
    """仅接受原始身份链构造器产生的明确布尔折算标记，禁止将缺失值当作未折算。"""
    if chain.empty or "match_status" not in chain:
        raise ValueError("季度身份链为空或缺少匹配状态")
    nt = chain.loc[chain["match_status"] == "NT_UNIQUE_MATCH"]
    flags = nt.get("has_split_in_q")
    if flags is None or not pd.api.types.is_bool_dtype(flags.dtype) or flags.isna().any():
        raise ValueError("季度身份链缺少有效的布尔折算标记 has_split_in_q")
    eligible = nt.loc[~flags].copy()
    if eligible.empty:
        raise ValueError("没有可核验的未折算国家队样本")
    return eligible


def main() -> None:
    if not PROD_DB.is_file():
        raise FileNotFoundError(f"缺少生产快照，无法核验季内折算 {PROD_DB}")
    nt_eval = _eligible_nt_rows(build_quarterly_identity_chain(BT_DB))
    q_nt_truth: dict[str, dict[str, Any]] = {}
    if not nt_eval.empty:
        for rd, grp in nt_eval.groupby("report_date"):
            net_sh = float(grp["net_shares_yi"].sum())
            q_nt_truth[str(rd)] = {
                "report_date": str(rd),
                "net_shares_yi": round(net_sh, 2),
                "purchase_yi": round(float(grp["purchase_yi"].sum()), 2),
                "redemption_yi": round(float(grp["redemption_yi"].sum()), 2),
                "label": "BUY" if net_sh >= 5.0 else ("SELL" if net_sh <= -5.0 else "FLAT"),
            }
    strict_zero_qs = {
        rd
        for rd, info in q_nt_truth.items()
        if info["purchase_yi"] == 0.0 and info["redemption_yi"] == 0.0
    }

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        td_p = Path(td)
        before_db = td_p / "before_v440.db"
        v4locked_db = td_p / "v4locked.db"
        after_db = td_p / "after_v450.db"

        # Snapshot 1: Reconstruct genuine pre-M1 v4.4.0 baseline from git archive in isolated subprocess
        _reconstruct_before_v440_snapshot(before_db, td_p)
        before_res = _evaluate_model_snapshot("before_v4.4.0", before_db, q_nt_truth, strict_zero_qs)

        # Snapshot 2: spec_mode="v4_locked" (with F1+F4+F5 Layer 2/Lamp5)
        _copy_sqlite_readonly(PROD_DB, v4locked_db)
        db_lock = Database(v4locked_db)
        db_lock.upsert_announcements(load_policy_events_seed())
        NationalTeamAnalyzer(db_lock).recompute_all(
            min_log_date="2021-10-11", enable_wave_regime=True, spec_mode="v4_locked"
        )

        # Snapshot 3: Full M1 v4.5.0 (spec_mode="v4.5", F1-F5)
        _copy_sqlite_readonly(PROD_DB, after_db)
        db_after = Database(after_db)
        db_after.upsert_announcements(load_policy_events_seed())
        NationalTeamAnalyzer(db_after).recompute_all(
            min_log_date="2021-10-11", enable_wave_regime=True, spec_mode="v4.5"
        )
        after_res = _evaluate_model_snapshot("after_v4.5.0", after_db, q_nt_truth, strict_zero_qs)

        # Correlation check between v4_locked and v4.5 (>= 2022-04-01 VERIFIED)
        logs_lock, _, _ = _load_logs_and_inv(v4locked_db)
        logs_aft, _, _ = _load_logs_and_inv(after_db)
        common_post = sorted(d for d in (set(logs_lock) & set(logs_aft)) if d >= "2022-04-01")
        s_lock = pd.Series([float(logs_lock[d]["nt_est_mid_yi"] or 0.0) for d in common_post])
        s_aft = pd.Series([float(logs_aft[d]["nt_est_mid_yi"] or 0.0) for d in common_post])
        corr_vs_v4_locked = round(float(s_lock.corr(s_aft)), 5)

        # Also correlation vs before_v4.4.0
        logs_bef, _, _ = _load_logs_and_inv(before_db)
        common_bef = sorted(d for d in (set(logs_bef) & set(logs_aft)) if d >= "2022-04-01")
        s_bef = pd.Series([float(logs_bef[d]["nt_est_mid_yi"] or 0.0) for d in common_bef])
        s_aft2 = pd.Series([float(logs_aft[d]["nt_est_mid_yi"] or 0.0) for d in common_bef])
        corr_vs_before = round(float(s_bef.corr(s_aft2)), 5)

    out = {
        "baseline_git_commit": PRE_M1_COMMIT,
        "corr_v45_vs_v4_locked_post_202204": corr_vs_v4_locked,
        "corr_v45_vs_before_v440_post_202204": corr_vs_before,
        "before": before_res,
        "after": after_res,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

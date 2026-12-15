"""同步写审计与 API 只读投影共用差异口径。"""

from typing import Any


def build_revision_diff(frozen_entry: dict[str, Any], recomputed_mod: dict[str, Any]) -> dict[str, Any] | None:
    """对比不可变定格记录与当前重算结果；若有实质差异则返回 revision_diff 附件（绝不覆写定格主视图）."""
    f_state = str(frozen_entry.get("state") or "")
    f_side = frozen_entry.get("side")
    r_state = str(recomputed_mod.get("strict_replay_state") or "")
    r_side = recomputed_mod.get("side")
    f_payload = frozen_entry.get("payload") if isinstance(frozen_entry.get("payload"), dict) else {}

    metric_diffs: dict[str, dict[str, Any]] = {}
    for mk in ("third_ratio", "total_ratio", "net_lb_10_yi", "net_lb_20_yi",
               "nt_est_low_yi", "nt_est_mid_yi", "nt_est_high_yi", "total_net_flow_yi", "nt_confidence"):
        fv = f_payload.get(mk)
        rv = recomputed_mod.get(mk)
        if isinstance(fv, (int, float)) and isinstance(rv, (int, float)):
            if abs(float(fv) - float(rv)) > 1e-4:
                metric_diffs[mk] = {"frozen": fv, "recomputed": rv}

    if f_state == r_state and f_side == r_side and not metric_diffs:
        return None

    return {
        "detected": True,
        "frozen_state": f_state,
        "frozen_side": f_side,
        "frozen_recorded_at": frozen_entry.get("recorded_at"),
        "frozen_record_kind": frozen_entry.get("record_kind"),
        "recomputed_state": r_state,
        "recomputed_side": r_side,
        "metric_diffs": metric_diffs,
        "last_revised_at": recomputed_mod.get("last_revised_at"),
    }

"""项目路径、监控标的池与默认配置加载（兼容源码运行与 PyInstaller 独立便携版）."""

from __future__ import annotations

import sys
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any
import yaml

IS_FROZEN = bool(getattr(sys, "frozen", False))
# 可写运行根目录：便携版为 .exe 所在目录（让 data/gjdjk.db 落在解压目录旁边），源码版为仓库根目录
ROOT_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent.parent
# 只读内置资源目录：PyInstaller 6 --onedir 放在 _internal/（sys._MEIPASS）下
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", ROOT_DIR)) if IS_FROZEN else ROOT_DIR

_EXTERNAL_CONFIG = ROOT_DIR / "config" / "watchlist.yaml"
_BUNDLED_CONFIG = BUNDLE_DIR / "config" / "watchlist.yaml"
CONFIG_PATH = _EXTERNAL_CONFIG if _EXTERNAL_CONFIG.exists() else _BUNDLED_CONFIG

_EXTERNAL_EVENTS_SEED = ROOT_DIR / "config" / "policy_events_seed.yaml"
_BUNDLED_EVENTS_SEED = BUNDLE_DIR / "config" / "policy_events_seed.yaml"
POLICY_EVENTS_SEED_PATH = (
    _EXTERNAL_EVENTS_SEED if _EXTERNAL_EVENTS_SEED.exists() else _BUNDLED_EVENTS_SEED
)

_EXTERNAL_HOLIDAYS = ROOT_DIR / "config" / "a_share_holidays.yaml"
_BUNDLED_HOLIDAYS = BUNDLE_DIR / "config" / "a_share_holidays.yaml"
A_SHARE_HOLIDAYS_PATH = (
    _EXTERNAL_HOLIDAYS if _EXTERNAL_HOLIDAYS.exists() else _BUNDLED_HOLIDAYS
)

# v4.6.1 正式盲测时点分界日（早于此日且无真实首次到达时间的存量记录永不补造当前时间戳）
PROVENANCE_CUTOVER_DATE = "2026-12-15"

DATA_DIR = ROOT_DIR / "data"
DB_PATH = DATA_DIR / "gjdjk.db"
# 便携版只加载同一次构建的 Web 资源；配置文件仍允许由安装目录覆盖。
WEB_DIR = BUNDLE_DIR / "web"

DEFAULT_SETTINGS: dict[str, Any] = {
    # 通知开关
    "notify_win_toast": True,
    "notify_daily_summary": False,      # False=仅异动提醒（防打扰），True=每日核实后必发精简日报
    "notify_wave_daily_repeat": False,  # False=仅波段状态变化时弹窗（启动/10日确认/反转/1日急报），True=波段内每日大额继续弹窗
    "notify_announcements": True,       # 新官宣增持公告立刻高优推送
    "notify_health_alerts": True,       # 连续缺数/同步报错等数据源故障时自动弹出醒目预警
    "notify_maintenance_reminders": True,  # 年度休市日历、半年度体检与突发非整数折算维护窗口自动弹窗提醒（每周期仅1次）
    "maintenance_completed_cycles": {},    # 已完成的维护周期记录 {cycle_id: {completed_at, note}}
    # 飞书机器人 Webhook
    "feishu_enabled": False,
    "feishu_webhook": "",
    "feishu_secret": "",
    # 企业微信机器人 Webhook
    "wecom_enabled": False,
    "wecom_webhook": "",
    # 个人微信（Server酱 Turbo / PushPlus）
    "personal_wechat_enabled": False,
    "personal_wechat_provider": "serverchan",  # serverchan | pushplus
    "personal_wechat_key": "",
    # 自定义通用 Webhook（POST JSON）
    "custom_webhook_enabled": False,
    "custom_webhook_url": "",
    # 告警阈值与双锚标尺灵敏度（v4.0 锁定默认 b_s = 0.65%，可切 0.60% / 0.65% / 0.70%）
    "auto_calibrate_thresholds": True,  # True=按 t-1 总规模与近120日稳健MAD双锚自动校准，False=固定使用下方手动数值
    "scale_bs_pct": 0.65,               # 双锚强信号灵敏度档位（百分比）：0.60 | 0.65(默认) | 0.70
    "alert_flow_yi": 150.0,
    # 自动同步与桌面行为（默认每日晚间 22:30 盘后份额公布后定时巡检，错过自动开机补跑）
    "auto_start_enabled": True,
    "auto_schedule_time": "22:30",
    "holdings_last_check_at": "",
    "backfill_days": 1250,
    "server_port": 18688,
}

_KNOWN_ISSUERS = (
    "华泰柏瑞", "易方达", "华夏", "嘉实", "广发", "华安", "工银", "南方",
    "富国", "天弘", "国泰", "汇添富", "鹏华", "东财", "招商", "博时",
    "平安", "国联安", "银华", "景顺长城", "摩根", "兴业", "中金", "泰康",
)


def extract_etf_issuer(name: str, fallback: str = "") -> str:
    """从 ETF 名称或显式配置提取基金公司发行人简称（用于跨发行人同步新通道判定）."""
    if fallback:
        return fallback
    nm = (name or "").strip()
    for iss in _KNOWN_ISSUERS:
        if nm.startswith(iss) or iss in nm:
            return iss
    return nm[:2] if len(nm) >= 2 else nm


@lru_cache(maxsize=2)
def _parse_watchlist(raw: bytes) -> dict[str, Any]:
    """按内容缓存解析结果。覆盖文件时即使大小和修改时间相同也会失效。"""
    cfg = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError("监控池配置必须为映射")
    return cfg


def load_watchlist() -> dict[str, Any]:
    """读取 config/watchlist.yaml（便携版优先读取 .exe 旁的外部配置，便于用户增补新宽基）."""
    path = _EXTERNAL_CONFIG if _EXTERNAL_CONFIG.exists() else _BUNDLED_CONFIG
    # 每位调用者获得独立对象，运行时补充字段不会污染下一次读取。
    return deepcopy(_parse_watchlist(path.read_bytes()))


def get_etf_map(cfg: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    cfg = cfg if cfg is not None else load_watchlist()
    out: dict[str, dict[str, Any]] = {}
    for item in cfg.get("etfs", []):
        enriched = dict(item)
        enriched["issuer"] = extract_etf_issuer(
            str(item.get("name", "")), str(item.get("issuer") or "")
        )
        out[item["code"]] = enriched
    return out


def get_control_etf_map(cfg: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    cfg_use = cfg if cfg is not None else load_watchlist()
    out: dict[str, dict[str, Any]] = {}
    for item in cfg_use.get("control_etfs", []):
        enriched = dict(item)
        enriched["issuer"] = extract_etf_issuer(
            str(item.get("name", "")), str(item.get("issuer") or "")
        )
        out[item["code"]] = enriched
    return out


def get_group_map() -> dict[str, dict[str, Any]]:
    cfg = load_watchlist()
    return {item["id"]: item for item in cfg.get("groups", [])}

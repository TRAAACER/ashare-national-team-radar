"""多通道通知推送引擎：Win11 大号置顶弹窗 + 飞书 + 企业微信 + 个人微信(Server酱/PushPlus HTTPS) + 自定义Webhook."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Any
from urllib.parse import quote, urlparse

import requests

logger = logging.getLogger(__name__)


def validate_webhook_url(url: str) -> tuple[bool, str]:
    """校验 Webhook URL 协议（仅允许 http/https 且必须含有效主机名；允许局域网内网地址）."""
    u = (url or "").strip()
    if not u:
        return False, "未填写 Webhook 地址"
    try:
        parsed = urlparse(u)
        valid = (
            parsed.scheme in ("http", "https")
            and bool(parsed.hostname)
            and parsed.port != 0
            and parsed.username is None
            and not any(c.isspace() or ord(c) < 32 or c in ("\\", "\x7f") for c in u)
        )
    except ValueError:
        valid = False
    if not valid:
        return False, "Webhook 地址必须以 http:// 或 https:// 开头且包含有效主机"
    return True, u


def _send_win_toast(
    title: str,
    body: str,
    launch_url: str = "",
    extra: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """弹出大号、置顶、必须手动关闭的 Win11 桌面提醒卡片."""
    try:
        from src.alert_dialog import show_large_alert_dialog

        ex = extra or {}
        return show_large_alert_dialog(
            title=title,
            body=body,
            verdict_code=str(ex.get("verdict_code", "STRONG_BUY")),
            verdict_label=str(ex.get("verdict_label") or ex.get("verdict") or "国家队动向提醒"),
            trade_date=str(ex.get("trade_date", "")),
            total_net_flow_yi=ex.get("total_net_flow_yi"),
            nt_est_low_yi=ex.get("nt_est_low_yi"),
            nt_est_mid_yi=ex.get("nt_est_mid_yi"),
            nt_est_high_yi=ex.get("nt_est_high_yi"),
            confidence=ex.get("confidence"),
            group_blocks=ex.get("group_blocks"),
        )
    except Exception as e:
        logger.warning("Win11 alert dialog failed: %s", type(e).__name__)
        return False, f"桌面提醒失败（{type(e).__name__}）"


def _notification_response(response: requests.Response) -> Any:
    """只接收小型业务回执，按解压后的字节数限流。"""
    if not hasattr(response, "iter_content"):
        return response.json()
    data = bytearray()
    for chunk in response.iter_content(chunk_size=4096):
        if len(data) + len(chunk) > 65536:
            raise ValueError("推送服务响应过大")
        data.extend(chunk)
    return json.loads(data)


def _post_notification(
    url: str,
    payload: dict[str, Any],
    *,
    codes: tuple[str, ...] = (),
    expected: int = 0,
    form: bool = False,
) -> tuple[bool, str]:
    """单次投递。重试由 outbox 管理，禁止重定向转发正文或密钥。

    错误会写入通知历史，故只输出状态码、业务码或异常类型，绝不回显网址/响应原文。
    """
    response = None
    try:
        kwargs = {"data" if form else "json": payload}
        response = requests.post(url, **kwargs, timeout=(5, 10), allow_redirects=False, stream=True)
        status = response.status_code
        if not 200 <= status < 300 or (codes and status != 200):
            return False, f"HTTP {status}"
        if codes:
            obj = _notification_response(response)
            if not isinstance(obj, dict):
                return False, "推送服务响应格式异常"
            values = [obj[k] for k in codes if k in obj]
            if not values or any(type(code) is not int for code in values):
                return False, "推送服务未返回有效业务码"
            for code in values:
                if code != expected:
                    return False, f"推送服务拒绝请求（业务码 {code}）"
        return True, "ok"
    except Exception as exc:
        return False, f"推送失败（{type(exc).__name__}）"
    finally:
        if response is not None and hasattr(response, "close"):
            try:
                response.close()
            except Exception:
                # 服务已确认成功时，清理失败不能触发重复投递。
                logger.warning("关闭推送响应失败")


def _send_feishu(webhook: str, secret: str, title: str, body: str) -> tuple[bool, str]:
    ok_u, u_or_err = validate_webhook_url(webhook)
    if not ok_u:
        return False, f"飞书 {u_or_err}"
    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": "blue",
            },
            "elements": [
                {"tag": "markdown", "content": body},
            ],
        },
    }
    if secret.strip():
        ts = str(int(time.time()))
        string_to_sign = f"{ts}\n{secret.strip()}"
        hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        payload["timestamp"] = ts
        payload["sign"] = base64.b64encode(hmac_code).decode("utf-8")
    return _post_notification(u_or_err, payload, codes=("code", "StatusCode"))


def _send_wecom(webhook: str, title: str, body: str) -> tuple[bool, str]:
    ok_u, u_or_err = validate_webhook_url(webhook)
    if not ok_u:
        return False, f"企业微信 {u_or_err}"
    payload = {
        "msgtype": "markdown",
        "markdown": {
            "content": f"### {title}\n{body}",
        },
    }
    return _post_notification(u_or_err, payload, codes=("errcode",))


def _send_personal_wechat(provider: str, key: str, title: str, body: str) -> tuple[bool, str]:
    key = key.strip()
    if not key:
        return False, "未填写个人微信推送 SendKey / Token"
    if provider == "pushplus":
        return _post_notification(
            "https://www.pushplus.plus/send",
            {"token": key, "title": title, "content": body, "template": "markdown"},
            codes=("code",), expected=200,
        )
    return _post_notification(
        f"https://sctapi.ftqq.com/{quote(key, safe='')}.send",
        {"title": title, "desp": body},
        codes=("code",), form=True,
    )


def _send_custom_webhook(url: str, title: str, body: str, extra: dict[str, Any] | None = None) -> tuple[bool, str]:
    ok_u, u_or_err = validate_webhook_url(url)
    if not ok_u:
        return False, f"自定义 {u_or_err}"
    payload = {
        "app": "GJDJK",
        "title": title,
        "body": body,
        "timestamp": int(time.time()),
        **(extra or {}),
    }
    return _post_notification(u_or_err, payload)


def get_enabled_channels(settings: dict[str, Any]) -> list[str]:
    """返回当前配置中已启用且凭据完整的通道名称列表."""
    channels: list[str] = []
    if settings.get("notify_win_toast", True):
        channels.append("win_toast")
    if settings.get("feishu_enabled") and str(settings.get("feishu_webhook") or "").strip():
        channels.append("feishu")
    if settings.get("wecom_enabled") and str(settings.get("wecom_webhook") or "").strip():
        channels.append("wecom")
    if settings.get("personal_wechat_enabled") and str(settings.get("personal_wechat_key") or "").strip():
        channels.append("personal_wechat")
    if settings.get("custom_webhook_enabled") and str(settings.get("custom_webhook_url") or "").strip():
        channels.append("custom_webhook")
    return channels


def send_single_channel(
    channel: str,
    settings: dict[str, Any],
    title: str,
    body: str,
    *,
    launch_url: str = "",
    extra: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    if channel == "win_toast":
        return _send_win_toast(title, body, launch_url=launch_url, extra=extra)
    if channel == "feishu":
        return _send_feishu(
            str(settings.get("feishu_webhook") or ""),
            str(settings.get("feishu_secret") or ""),
            title,
            body,
        )
    if channel == "wecom":
        return _send_wecom(str(settings.get("wecom_webhook") or ""), title, body)
    if channel == "personal_wechat":
        return _send_personal_wechat(
            str(settings.get("personal_wechat_provider") or "serverchan"),
            str(settings.get("personal_wechat_key") or ""),
            title,
            body,
        )
    if channel == "custom_webhook":
        return _send_custom_webhook(str(settings.get("custom_webhook_url") or ""), title, body, extra=extra)
    return False, f"未知通知通道: {channel}"


def dispatch_notification(
    settings: dict[str, Any],
    title: str,
    body: str,
    *,
    launch_url: str = "",
    extra: dict[str, Any] | None = None,
    channels: list[str] | None = None,
) -> dict[str, tuple[bool, str]]:
    """根据当前配置（或指定的待发通道子集）分发通知."""
    target_channels = channels if channels is not None else get_enabled_channels(settings)
    results: dict[str, tuple[bool, str]] = {}
    for ch in dict.fromkeys(target_channels):
        try:
            results[ch] = send_single_channel(ch, settings, title, body, launch_url=launch_url, extra=extra)
        except Exception as exc:
            # 单通道异常不丢失前面通道的成功回执，后续通道继续。
            results[ch] = False, f"推送失败（{type(exc).__name__}）"
    return results


def send_test_channel(channel: str, settings: dict[str, Any], port: int = 18688) -> tuple[bool, str]:
    """设置页一键测试指定通知通道."""
    title = "测试提醒：疑似国家队大额买入"
    body = "这是一条来自 GJDJK 的桌面提醒预览。实际使用时，仅在监测到国家队异动或新官方公告时才会弹出。"
    url = f"http://127.0.0.1:{port}"
    if channel == "win_toast":
        return _send_win_toast(
            title,
            body,
            launch_url=url,
            extra={
                "verdict_code": "STRONG_BUY",
                "verdict_label": "疑似大额护盘买入（预览）",
                "trade_date": "演示样本",
                "total_net_flow_yi": 186.5,
                "nt_est_low_yi": 122.4,
                "nt_est_mid_yi": 141.8,
                "nt_est_high_yi": 156.2,
                "confidence": 86,
                "group_blocks": [
                    {"group_name": "沪深300", "net_flow_yi": 112.4, "nt_est_low_yi": 76.0, "nt_est_mid_yi": 88.2, "nt_est_high_yi": 96.0},
                    {"group_name": "中证1000", "net_flow_yi": 46.2, "nt_est_low_yi": 31.0, "nt_est_mid_yi": 36.4, "nt_est_high_yi": 40.5},
                    {"group_name": "上证50/180", "net_flow_yi": 27.9, "nt_est_low_yi": 15.4, "nt_est_mid_yi": 17.2, "nt_est_high_yi": 19.7},
                ],
            },
        )
    if channel in ("feishu", "wecom", "personal_wechat", "custom_webhook"):
        return send_single_channel(channel, settings, title, body, launch_url=url)
    return False, f"未知通知通道: {channel}"

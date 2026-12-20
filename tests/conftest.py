"""离线测试不得向外部站点发送真实业务请求。仅拦截到达真实 HTTP 适配器的请求。"""

from urllib.parse import urlsplit

import pytest
import requests


@pytest.fixture(autouse=True)
def offline_http(monkeypatch):
    send = requests.adapters.HTTPAdapter.send

    def loopback_only(adapter, request, *args, **kwargs):
        if urlsplit(request.url).hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise requests.exceptions.InvalidURL("离线测试禁止外联，请显式模拟采集数据")
        return send(adapter, request, *args, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", loopback_only)

"""
Unit tests for the ZCash balance fallback: when Blockchair is rate limited or
failing, get_address_info() reads the balance from ZecBlock instead of giving
up. All HTTP is mocked: no network.
"""

import asyncio
import os
import sys

import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

pytestmark = pytest.mark.usefixtures("offline_stubs")

ADDR = "t1JWm9xJLM9qcJyPgLfg1bHbZDUd4PKpqXb"


class FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.text = str(self._json)

    def json(self):
        return self._json


class FakeClient:
    def __init__(self, routes):
        self.routes = routes
        self.urls = []

    async def get(self, url, params=None, **kwargs):
        self.urls.append(url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp
        raise AssertionError(f"unexpected url {url}")


def _service(monkeypatch, routes):
    from services import zcash

    client = FakeClient(routes)
    monkeypatch.setattr(zcash, "get_client", lambda *a, **k: client)
    return zcash.ZCashService(), client


def test_blockchair_answer_is_used_first(monkeypatch):
    svc, client = _service(monkeypatch, {
        "https://api.blockchair.com/zcash/": FakeResponse(200, {
            "data": {ADDR: {"address": {"balance": 150000000, "transaction_count": 3}}}
        }),
    })
    info = asyncio.run(svc.get_address_info(ADDR))
    assert info["source"] == "blockchair"
    assert info["balance_zec"] == "1.50000000"
    assert len(client.urls) == 1


def test_rate_limited_blockchair_falls_back_to_zecblock(monkeypatch):
    svc, client = _service(monkeypatch, {
        "https://api.blockchair.com/zcash/": FakeResponse(429, {}),
        "https://api.zecblock.com/v1/addresses/": FakeResponse(200, {
            "data": {"address": ADDR, "balance": "150000000", "balanceZat": "150000000", "txCount": 3}
        }),
    })
    info = asyncio.run(svc.get_address_info(ADDR))
    assert info == {
        "address": ADDR,
        "balance_zec": "1.50000000",
        "balance_satoshis": "150000000",
        "tx_count": 3,
        "source": "zecblock",
    }
    assert client.urls[-1] == f"https://api.zecblock.com/v1/addresses/{ADDR}"


def test_unused_address_on_zecblock_is_zero(monkeypatch):
    svc, _ = _service(monkeypatch, {
        "https://api.blockchair.com/zcash/": FakeResponse(500, {}),
        "https://api.zecblock.com/v1/addresses/": FakeResponse(200, {
            "data": {"address": ADDR, "balance": "0", "txCount": 0}
        }),
    })
    info = asyncio.run(svc.get_address_info(ADDR))
    assert info["balance_satoshis"] == "0"
    assert info["source"] == "zecblock"


def test_both_failing_returns_none(monkeypatch):
    svc, _ = _service(monkeypatch, {
        "https://api.blockchair.com/zcash/": FakeResponse(429, {}),
        "https://api.zecblock.com/v1/addresses/": FakeResponse(429, {"detail": "rate limited"}),
    })
    assert asyncio.run(svc.get_address_info(ADDR)) is None


def test_invalid_address_makes_no_request(monkeypatch):
    svc, client = _service(monkeypatch, {})
    assert asyncio.run(svc.get_address_info("zs1notatransparentaddress")) is None
    assert client.urls == []

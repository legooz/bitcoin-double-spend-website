"""Exercise upstream failures through the API boundary, including browser CORS."""

import re

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import main as app_main
from app.config import Settings

ORIGIN = "https://www.bitcoindoublespend.com"
TXID = "3" * 64
PROVIDERS = re.compile(r"https://(?:mempool\.space|blockstream\.info)/api/.*")


@pytest.fixture
def live_client(monkeypatch):
    settings = Settings(_env_file=None, data_source="esplora", cors_origins=ORIGIN)
    monkeypatch.setattr(app_main, "get_settings", lambda: settings)
    with TestClient(app_main.create_app()) as client:
        yield client


@pytest.mark.parametrize(
    "path",
    [
        f"/transaction/{TXID}",
        f"/transaction/{TXID}/history",
        "/mempool/sample",
        "/confirmed/sample",
        "/settled/sample",
    ],
)
@respx.mock
def test_all_provider_timeouts_return_actionable_503_with_cors(live_client, path):
    respx.get(url__regex=PROVIDERS).mock(side_effect=httpx.ConnectTimeout("provider cannot connect"))

    response = live_client.get(path, headers={"Origin": ORIGIN})

    assert response.status_code == 503
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["retry-after"] == "60"
    detail = response.json()["detail"]
    assert "temporarily unavailable" in detail
    assert "try again" in detail.lower()
    assert "Traceback" not in detail


@respx.mock
def test_missing_transaction_remains_404(live_client):
    respx.get(f"https://mempool.space/api/tx/{TXID}").respond(404)
    respx.get(f"https://blockstream.info/api/tx/{TXID}").respond(404)

    response = live_client.get(f"/transaction/{TXID}", headers={"Origin": ORIGIN})

    assert response.status_code == 404
    assert response.json()["detail"] == "Transaction not found."
    assert response.headers["access-control-allow-origin"] == ORIGIN


@respx.mock
def test_websocket_provider_outage_closes_with_retryable_code(live_client):
    respx.get(url__regex=PROVIDERS).mock(side_effect=httpx.ConnectTimeout("provider cannot connect"))

    with live_client.websocket_connect(f"/transaction/{TXID}/ws") as websocket:
        with pytest.raises(WebSocketDisconnect) as disconnected:
            websocket.receive_json()

    assert disconnected.value.code == 1013

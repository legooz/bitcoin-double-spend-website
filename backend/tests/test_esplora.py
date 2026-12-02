"""Unit tests for the Esplora data source, with the HTTP layer mocked (respx).

These run offline and are safe for CI — they verify the parsing/normalization
of Esplora responses without hitting the real public API.
"""
import asyncio
import re

import httpx
import pytest
import respx

from app.config import Settings
from app.sources.esplora_source import EsploraSource

BASE = "https://mempool.space/api"
FALLBACK = "https://blockstream.info/api"


def _source() -> EsploraSource:
    return EsploraSource(Settings(data_source="esplora", esplora_base_url=BASE))


@respx.mock
def test_esplora_parses_confirmed_transaction():
    txid = "a" * 64
    respx.get(f"{BASE}/tx/{txid}").respond(
        json={
            "txid": txid,
            "status": {
                "confirmed": True,
                "block_height": 800000,
                "block_time": 1700000000,
                "block_hash": "0000hash",
            },
            "vin": [{"is_coinbase": False, "prevout": {"scriptpubkey_address": "bc1qsender", "value": 100000}}],
            "vout": [{"value": 90000, "scriptpubkey_address": "bc1qrecipient"}],
        }
    )
    respx.get(f"{BASE}/blocks/tip/height").respond(text="800002")
    respx.get(url__regex=re.escape(f"{BASE}/v1/transaction-times") + r".*").respond(json=[0])

    summary = asyncio.run(_source().get_transaction(txid, 0.2))
    assert summary is not None
    assert summary.confirmations == 3  # tip 800002 - height 800000 + 1
    assert summary.blockhash == "0000hash"
    assert summary.inputs[0].address == "bc1qsender"
    assert summary.inputs[0].value == 0.001  # 100000 sats -> BTC
    assert summary.outputs[0].value == 0.0009
    assert not summary.is_coinbase
    assert 0.0 <= summary.probability <= 1.0


@respx.mock
def test_esplora_parses_unconfirmed_transaction():
    txid = "b" * 64
    respx.get(f"{BASE}/tx/{txid}").respond(
        json={
            "txid": txid,
            "status": {"confirmed": False},
            "vin": [{"is_coinbase": False, "prevout": {"scriptpubkey_address": "bc1qx", "value": 50000}}],
            "vout": [{"value": 49000, "scriptpubkey_address": "bc1qy"}],
        }
    )
    respx.get(url__regex=re.escape(f"{BASE}/v1/transaction-times") + r".*").respond(json=[1700000000])

    summary = asyncio.run(_source().get_transaction(txid, 0.2))
    assert summary is not None
    assert summary.confirmations == 0
    assert summary.blockhash == ""
    assert summary.blocktime == 1700000000  # anchored to first-seen time
    assert 0.0 <= summary.probability <= 1.0


@respx.mock
def test_settled_sample_comes_from_six_blocks_deep():
    """The settled sample must come from the block 5 below the tip (6 confs)
    and skip the coinbase transaction."""
    respx.get(f"{BASE}/blocks/tip/height").respond(text="800005")
    respx.get(f"{BASE}/block-height/800000").respond(text="hash800000")
    respx.get(f"{BASE}/block/hash800000/txids").respond(json=["coinbase_txid", "d" * 64, "e" * 64])

    txid = asyncio.run(_source().sample_settled_txid())
    assert txid == "d" * 64


@respx.mock
def test_stream_anchors_confirmed_tx_to_first_seen_time():
    """A stream opened after confirmation must measure elapsed time from the
    mempool first-seen time, not the miner-set block timestamp. Otherwise a
    reconnect mid-watch rebases the clock and tears a gap into the live graph.
    """
    import time

    txid = "c" * 64
    first_seen = int(time.time()) - 5000
    block_time = first_seen - 600  # miner timestamp: minutes off from reality
    respx.get(f"{BASE}/tx/{txid}").respond(
        json={
            "txid": txid,
            "status": {
                "confirmed": True,
                "block_height": 800000,
                "block_time": block_time,
                "block_hash": "0000hash",
            },
            "vin": [{"is_coinbase": False, "prevout": {"scriptpubkey_address": "bc1qx", "value": 50000}}],
            "vout": [{"value": 49000, "scriptpubkey_address": "bc1qy"}],
        }
    )
    respx.get(f"{BASE}/blocks/tip/height").respond(text="800001")
    respx.get(url__regex=re.escape(f"{BASE}/v1/transaction-times") + r".*").respond(json=[first_seen])

    async def first_update():
        stream = _source().stream_probability(txid, 0.2)
        update = await stream.__anext__()
        await stream.aclose()
        return update

    update = asyncio.run(first_update())
    # Elapsed ~5000s (from first-seen), not ~5600s (from the block timestamp).
    assert abs(update.elapsed_time - 5000) < 60


def _transaction(txid: str, *, confirmed: bool = True) -> dict:
    status = {"confirmed": confirmed}
    if confirmed:
        status.update(block_height=800000, block_time=1700000000, block_hash="block800000")
    return {
        "txid": txid,
        "status": status,
        "vin": [{"prevout": {"scriptpubkey_address": "bc1qsender", "value": 100000}}],
        "vout": [{"scriptpubkey_address": "bc1qrecipient", "value": 90000}],
    }


@respx.mock
def test_transaction_survives_primary_connection_timeout_and_skips_it_on_next_request():
    txid = "d" * 64
    primary = respx.get(url__regex=re.escape(BASE) + r"/.*").mock(
        side_effect=httpx.ConnectTimeout("primary cannot connect")
    )
    fallback_tx = respx.get(f"{FALLBACK}/tx/{txid}").respond(json=_transaction(txid))
    fallback_tip = respx.get(f"{FALLBACK}/blocks/tip/height").respond(text="800002")

    async def load_twice():
        source = _source()
        try:
            return await source.get_transaction(txid, 0.2), await source.get_transaction(txid, 0.2)
        finally:
            await source.aclose()

    first, second = asyncio.run(load_twice())
    assert first is not None and second is not None
    assert first.confirmations == second.confirmations == 3
    assert first.outputs[0].value == 0.0009
    # A broken primary must not add its timeout to every transaction/tip/chart request.
    assert primary.call_count == 1
    assert fallback_tx.call_count == fallback_tip.call_count == 2


@pytest.mark.parametrize("status", [429, 502, 503])
@respx.mock
def test_transaction_uses_fallback_when_primary_is_overloaded(status):
    txid = "e" * 64
    respx.get(f"{BASE}/tx/{txid}").respond(status)
    respx.get(f"{FALLBACK}/tx/{txid}").respond(json=_transaction(txid))
    respx.get(f"{FALLBACK}/blocks/tip/height").respond(text="800001")

    async def load():
        source = _source()
        try:
            return await source.get_transaction(txid, 0.2)
        finally:
            await source.aclose()

    summary = asyncio.run(load())
    assert summary is not None
    assert summary.confirmations == 2


@pytest.mark.parametrize("body", ["<html>upstream unavailable</html>", "[]", '{"error":"unavailable"}'])
@respx.mock
def test_malformed_primary_json_uses_fallback(body):
    txid = "f" * 64
    respx.get(f"{BASE}/tx/{txid}").respond(text=body)
    respx.get(f"{FALLBACK}/tx/{txid}").respond(json=_transaction(txid))
    respx.get(f"{FALLBACK}/blocks/tip/height").respond(text="800001")

    async def load():
        source = _source()
        try:
            return await source.get_transaction(txid, 0.2)
        finally:
            await source.aclose()

    assert asyncio.run(load()).txid == txid


@respx.mock
def test_transaction_missing_on_primary_can_be_found_by_fallback():
    txid = "4" * 64
    respx.get(f"{BASE}/tx/{txid}").respond(404)
    respx.get(f"{FALLBACK}/tx/{txid}").respond(json=_transaction(txid))
    respx.get(url__regex=r"https://(?:mempool\.space|blockstream\.info)/api/blocks/tip/height").respond(
        text="800001"
    )
    respx.get(url__regex=re.escape(f"{BASE}/v1/transaction-times") + r".*").respond(json=[0])

    async def load():
        source = _source()
        try:
            return await source.get_transaction(txid, 0.2)
        finally:
            await source.aclose()

    summary = asyncio.run(load())
    assert summary is not None
    assert summary.txid == txid


@pytest.mark.parametrize("page_size", [10, 15])
@respx.mock
def test_history_loads_from_fallback_using_standard_block_pages(page_size):
    txid = "1" * 64
    respx.get(url__regex=re.escape(BASE) + r"/.*").mock(
        side_effect=httpx.ConnectTimeout("primary cannot connect")
    )
    respx.get(f"{FALLBACK}/tx/{txid}").respond(json=_transaction(txid))
    respx.get(f"{FALLBACK}/blocks/tip/height").respond(text="800047")
    requested_heights = []

    def block_page(request):
        height = int(request.url.path.rsplit("/", 1)[1])
        requested_heights.append(height)
        return httpx.Response(
            200,
            json=[
                {"height": h, "timestamp": 1700000000 + (h - 800000) * 600}
                for h in range(height, height - page_size, -1)
            ],
        )

    respx.get(url__regex=re.escape(FALLBACK) + r"/blocks/\d+$").mock(side_effect=block_page)

    async def load():
        source = _source()
        try:
            return await source.get_history(txid, 0.2, None)
        finally:
            await source.aclose()

    history = asyncio.run(load())
    assert history is not None
    assert history.included_block_height == 800000
    assert requested_heights == list(range(800047, 799999, -page_size))
    assert history.full_graph.points
    assert history.first_1h.points
    assert history.first_5h.points
    # A compatible fallback must retain actual block confirmations in the charts.
    first_hour_end = history.first_1h.points[-1]
    assert first_hour_end.elapsed_seconds == 3600
    assert first_hour_end.confirmations == 7


@respx.mock
def test_unconfirmed_fallback_clock_survives_reload_reconnect_and_confirmation(monkeypatch):
    from app.sources import esplora_source

    txid = "2" * 64
    clock = [1700000000.0]
    monkeypatch.setattr(esplora_source.time, "time", lambda: clock[0])
    respx.get(url__regex=re.escape(BASE) + r"/.*").mock(
        side_effect=httpx.ConnectTimeout("primary cannot connect")
    )
    fallback_tx = respx.get(f"{FALLBACK}/tx/{txid}").respond(json=_transaction(txid, confirmed=False))
    respx.get(f"{FALLBACK}/blocks/tip/height").respond(text="800001")

    async def check():
        source = _source()
        try:
            initial = await source.get_transaction(txid, 0.2)
            clock[0] += 30
            reloaded = await source.get_transaction(txid, 0.2)
            stream = source.stream_probability(txid, 0.2)
            live = await stream.__anext__()
            await stream.aclose()

            fallback_tx.respond(json=_transaction(txid))
            clock[0] += 30
            reconnected = source.stream_probability(txid, 0.2)
            confirmed = await reconnected.__anext__()
            await reconnected.aclose()
            return initial, reloaded, live, confirmed
        finally:
            await source.aclose()

    initial, reloaded, live, confirmed = asyncio.run(check())
    assert initial.blocktime == reloaded.blocktime == 1700000000
    assert initial.time_source == reloaded.time_source == "observed"
    assert live.time_source == confirmed.time_source == "observed"
    assert live.time_origin == confirmed.time_origin == 1700000000
    assert live.elapsed_time == 30
    assert confirmed.elapsed_time == 60
    assert confirmed.confirmations == 2
    # Strict HTTP mocks also ensure no mempool-only /v1 metadata reaches Blockstream.


@respx.mock
def test_unavailable_mining_pool_does_not_fabricate_a_live_share():
    respx.get(f"{BASE}/v1/mining/pools/1w").mock(
        side_effect=httpx.ConnectTimeout("pool provider cannot connect")
    )

    async def load():
        source = _source()
        try:
            return await source.largest_mining_pool()
        finally:
            await source.aclose()

    assert asyncio.run(load()) is None

"""Real mainnet data via the Esplora REST API (mempool.space / blockstream.info).

Gives live Bitcoin data with no node, no API key, and no cost. Crucially it
supports **mempool (unconfirmed) transactions**, which is where double-spend
risk actually matters — the app can watch a freshly-broadcast transaction's
risk decay in real time until it confirms.

Endpoints used (all verified public, no key):
  GET /tx/:txid                     transaction inputs/outputs + status
  GET /blocks/tip/height            current chain tip (to derive confirmations)
  GET /mempool/txids                a live unconfirmed txid to showcase
  GET /v1/transaction-times?txId[]= first-seen time (mempool.space extension)

Confirmation updates are polled instead of using ZMQ, matching the node source.
"""
from __future__ import annotations

import asyncio
import bisect
import logging
import time
from collections import OrderedDict
from typing import Any, AsyncIterator, Callable
from urllib.parse import urlsplit

import httpx

from app.config import Settings
from app.models import (
    HistoryResponse,
    HistoryView,
    ProbabilityPoint,
    ProbabilityUpdate,
    SampleTransaction,
    TimeSource,
    TransactionInput,
    TransactionOutput,
    TransactionSummary,
)
from app.probability.equations import double_spend_probability
from app.probability.lttb import choose_threshold, downsample
from app.sources.errors import BitcoinDataUnavailable

logger = logging.getLogger(__name__)

_SATS_PER_BTC = 100_000_000
_AVG_BLOCK_SECONDS = 600
_HISTORY_MAX_CONFIRMATIONS = 100
# How many post-inclusion block timestamps to pull when building the real
# confirmation timeline. 48 blocks (~4 API calls) covers the first 5 hours at
# any realistic pace, and enough of the tail for risk to reach zero.
_HISTORY_MAX_BLOCKS = 48
_FIVE_HOURS_SECONDS = 5 * 60 * 60
_ONE_HOUR_SECONDS = 60 * 60
_POOL_TTL_SECONDS = 6 * 3600  # mining-pool shares drift slowly; cache for hours
# Depth at which a transaction is conventionally considered settled (Nakamoto's
# paper analyzes attacker catch-up odds at z=6 blocks).
_SETTLED_CONFIRMATIONS = 6
_FIRST_5H_STEP_SECONDS = 5  # fine resolution through the decay region
# Stop extending the Full History once risk is this close to zero (~1e-10). This
# is small enough to count as "approximately 0" while still letting the decay
# curve run a few confirmations further than a coarser cutoff would.
_NEGLIGIBLE_PROBABILITY = 1e-10
_TIME_ANCHOR_TTL_SECONDS = 24 * 3600
_TIME_ANCHOR_CACHE_SIZE = 2048


def _nonnegative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _transaction_payload(data: Any, txid: str) -> dict:
    """Reject invalid upstream shapes before they can become API 500s."""
    if not isinstance(data, dict) or data.get("txid") != txid:
        raise ValueError("Invalid transaction response")
    status = data.get("status")
    if not isinstance(status, dict) or not isinstance(status.get("confirmed"), bool):
        raise ValueError("Invalid transaction status")
    if status["confirmed"] and not (
        _nonnegative_int(status.get("block_height"))
        and _nonnegative_int(status.get("block_time"))
        and isinstance(status.get("block_hash"), str)
    ):
        raise ValueError("Invalid confirmed transaction status")
    vin, vout = data.get("vin"), data.get("vout")
    if not isinstance(vin, list) or not isinstance(vout, list):
        raise ValueError("Invalid transaction inputs or outputs")
    outputs = list(vout)
    for entry in vin:
        if not isinstance(entry, dict):
            raise ValueError("Invalid transaction input")
        prevout = entry.get("prevout")
        if prevout is not None:
            outputs.append(prevout)
    for output in outputs:
        if not isinstance(output, dict) or not _nonnegative_int(output.get("value")):
            raise ValueError("Invalid transaction output value")
        if output.get("scriptpubkey_address") is not None and not isinstance(output["scriptpubkey_address"], str):
            raise ValueError("Invalid transaction output address")
    return data


def _txid_list(data: Any) -> list[str]:
    if not isinstance(data, list) or not all(isinstance(txid, str) for txid in data):
        raise ValueError("Invalid transaction id list")
    return data


def _recent_transactions(data: Any) -> list[dict]:
    if not isinstance(data, list) or not all(
        isinstance(tx, dict) and isinstance(tx.get("txid"), str) for tx in data
    ):
        raise ValueError("Invalid recent transactions")
    return data


def _block_page(data: Any, last_height: int) -> list[dict]:
    if not isinstance(data, list) or not all(
        isinstance(block, dict)
        and _nonnegative_int(block.get("height"))
        and block["height"] <= last_height
        and _nonnegative_int(block.get("timestamp"))
        for block in data
    ):
        raise ValueError("Invalid block page")
    return data


class EsploraSource:
    def __init__(self, settings: Settings) -> None:
        self._base = settings.esplora_base_url.rstrip("/")
        self._bases = list(dict.fromkeys(
            base.strip().rstrip("/")
            for base in (settings.esplora_base_url, settings.esplora_fallback_base_url)
            if base.strip()
        ))
        self._active_base = self._base
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(
            settings.esplora_read_timeout_seconds,
            connect=settings.esplora_connect_timeout_seconds,
        ))
        self._cooldown_seconds = settings.esplora_cooldown_seconds
        self._unavailable_until: dict[str, float] = {}
        self._pool_cache: tuple[dict, float] | None = None
        # Process-local and bounded. The provenance makes this honest about
        # observation time when no provider knows the broadcast timestamp.
        self._time_anchors: OrderedDict[str, tuple[int, TimeSource, float]] = OrderedDict()

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- HTTP helpers -------------------------------------------------------

    async def _request(self, path: str, parse: Callable[[httpx.Response], Any], *, optional: bool = False):
        bases = self._bases
        if optional:
            # These extensions are not part of Esplora. In particular, never
            # ask Blockstream for /v1 routes or hold up its working fallback.
            host = urlsplit(self._active_base).hostname or ""
            if host != "mempool.space" and not host.endswith(".mempool.space"):
                return None
            bases = [self._active_base]
        not_found = False
        for base in bases:
            if self._unavailable_until.get(base, 0) > time.monotonic():
                continue
            try:
                options = {"timeout": httpx.Timeout(2.0, connect=2.0)} if optional else {}
                response = await self._client.get(f"{base}{path}", **options)
                if response.status_code == 404:
                    # Mempools differ. A transaction absent from one provider
                    # can still be present at the provider that supplied a sample.
                    if path.startswith("/tx/") and not optional:
                        not_found = True
                        continue
                    return None
                response.raise_for_status()
                result = parse(response)
            except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                self._unavailable_until[base] = time.monotonic() + self._cooldown_seconds
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                logger.warning(
                    "Bitcoin provider %s unavailable (%s, HTTP %s)",
                    urlsplit(base).hostname, type(exc).__name__, status if status is not None else "none",
                )
                continue
            self._unavailable_until.pop(base, None)
            if not optional:
                self._active_base = base
            return result
        if optional or not_found:
            return None
        raise BitcoinDataUnavailable("Bitcoin data providers are temporarily unavailable. Please try again shortly.")

    async def _get_json(self, path: str, validate: Callable[[Any], Any] | None = None, *, optional: bool = False):
        def parse(response: httpx.Response):
            data = response.json()
            if validate is not None:
                return validate(data)
            if not isinstance(data, (dict, list)):
                raise ValueError("Invalid JSON response")
            return data
        return await self._request(path, parse, optional=optional)

    async def _get_text(self, path: str, *, integer: bool = False) -> str:
        def parse(response: httpx.Response) -> str:
            text = response.text.strip()
            if not text or "<" in text or (integer and not text.isdecimal()):
                raise ValueError("Invalid text response")
            return text
        result = await self._request(path, parse)
        if result is None:
            raise BitcoinDataUnavailable("Bitcoin block data is temporarily unavailable.")
        return result

    async def _tip_height(self) -> int:
        return int(await self._get_text("/blocks/tip/height", integer=True))

    async def _time_anchor(self, txid: str, block_time: int | None) -> tuple[int, TimeSource]:
        cached = self._time_anchors.get(txid)
        if cached is not None and cached[2] > time.monotonic():
            self._time_anchors.move_to_end(txid)
            return cached[0], cached[1]

        def validate(data: Any) -> list[int]:
            if not isinstance(data, list) or not all(_nonnegative_int(stamp) for stamp in data):
                raise ValueError("Invalid first-seen timestamps")
            return data

        data = await self._get_json(f"/v1/transaction-times?txId[]={txid}", validate, optional=True)
        if data and data[0]:
            stamp, source = data[0], "first_seen"
        elif block_time is not None:
            stamp, source = block_time, "block"
        else:
            stamp, source = int(time.time()), "observed"
        self._time_anchors[txid] = (stamp, source, time.monotonic() + _TIME_ANCHOR_TTL_SECONDS)
        self._time_anchors.move_to_end(txid)
        while len(self._time_anchors) > _TIME_ANCHOR_CACHE_SIZE:
            self._time_anchors.popitem(last=False)
        return stamp, source

    # --- BitcoinSource interface -------------------------------------------

    def list_samples(self) -> list[SampleTransaction]:
        # Real mode has no static samples; the frontend offers a live mempool
        # transaction via sample_mempool_txid() instead.
        return []

    async def sample_mempool_txid(self) -> str | None:
        # Prefer a recently-broadcast transaction (first-seen ~now) so the live
        # decay starts fresh, rather than an old stuck low-fee transaction.
        recent = await self._get_json("/mempool/recent", _recent_transactions)
        if recent:
            return recent[0]["txid"]
        txids = await self._get_json("/mempool/txids", _txid_list)
        return txids[0] if txids else None

    async def largest_mining_pool(self) -> dict | None:
        # Cached for hours; pool shares change slowly and this hits an extra endpoint.
        now = time.time()
        if self._pool_cache and now - self._pool_cache[1] < _POOL_TTL_SECONDS:
            return self._pool_cache[0]
        def validate(data: Any) -> dict:
            if not isinstance(data, dict) or not isinstance(data.get("pools"), list) or not data["pools"]:
                raise ValueError("Invalid mining pools")
            pools = data["pools"]
            if not all(isinstance(pool, dict) and isinstance(pool.get("name"), str)
                       and _nonnegative_int(pool.get("blockCount")) for pool in pools):
                raise ValueError("Invalid mining pool data")
            total = data.get("blockCount") or sum(p["blockCount"] for p in pools)
            if not _nonnegative_int(total) or total <= 0:
                raise ValueError("Invalid mining block count")
            top = max(pools, key=lambda p: p["blockCount"])
            if top["blockCount"] > total:
                raise ValueError("Invalid mining pool share")
            return {"name": top["name"], "share": top["blockCount"] / total}

        result = await self._get_json("/v1/mining/pools/1w", validate, optional=True)
        if result is not None:
            self._pool_cache = (result, now)
        # No invented share and no stale value presented as current data.
        return result

    async def sample_confirmed_txid(self) -> str | None:
        # First non-coinbase transaction in the tip block (recently confirmed).
        tip = await self._get_text("/blocks/tip/hash")
        txids = await self._get_json(f"/block/{tip}/txids", _txid_list)
        if txids and len(txids) > 1:
            return txids[1]  # index 0 is the coinbase
        return txids[0] if txids else None

    async def sample_settled_txid(self) -> str | None:
        # First non-coinbase transaction in the block _SETTLED_CONFIRMATIONS - 1
        # below the tip, so it has exactly the conventional "safe" depth of 6
        # confirmations (the tip block itself counts as the first).
        tip_height = await self._tip_height()
        block_hash = await self._get_text(f"/block-height/{tip_height - (_SETTLED_CONFIRMATIONS - 1)}")
        txids = await self._get_json(f"/block/{block_hash}/txids", _txid_list)
        if txids and len(txids) > 1:
            return txids[1]  # index 0 is the coinbase
        return txids[0] if txids else None

    async def get_transaction(self, txid: str, alpha: float) -> TransactionSummary | None:
        tx = await self._get_json(f"/tx/{txid}", lambda data: _transaction_payload(data, txid))
        if tx is None:
            return None

        status = tx.get("status", {})
        confirmed = status.get("confirmed", False)
        vin = tx.get("vin", [])
        is_coinbase = bool(vin and vin[0].get("is_coinbase"))

        if is_coinbase:
            inputs = [TransactionInput(address="COINBASE", value=None)]
        else:
            inputs = []
            for entry in vin:
                prevout = entry.get("prevout") or {}
                inputs.append(
                    TransactionInput(
                        address=prevout.get("scriptpubkey_address"),
                        value=(prevout.get("value") or 0) / _SATS_PER_BTC,
                    )
                )

        outputs = [
            TransactionOutput(
                value=(out.get("value") or 0) / _SATS_PER_BTC,
                addresses=[out.get("scriptpubkey_address")],
            )
            for out in tx.get("vout", [])
        ]

        if confirmed:
            block_time = status.get("block_time", -1)
            block_height = status.get("block_height")
            tip = await self._tip_height()
            confirmations = max(0, tip - block_height + 1)
            blockhash = status.get("block_hash", "")
            blocktime = block_time
        else:
            confirmations = 0
            blockhash = ""
            blocktime = None

        time_seen, time_source = await self._time_anchor(txid, blocktime)
        if blocktime is None:
            blocktime = time_seen

        # Coinbase transactions are included too: their "double-spend" risk is the
        # chance the block is orphaned and the reward reversed, which the same
        # equation captures (it is why coinbase outputs are locked for 100 blocks).
        probability = 0.0
        if time_seen > 0:
            elapsed = max(0.0, time.time() - time_seen)
            probability = double_spend_probability(elapsed, confirmations, alpha)

        return TransactionSummary(
            txid=tx["txid"],
            confirmations=confirmations,
            inputs=inputs,
            outputs=outputs,
            blockhash=blockhash,
            time=time_seen,
            blocktime=blocktime,
            alpha=alpha,
            probability=probability,
            time_source=time_source,
            is_coinbase=is_coinbase,
        )

    async def stream_probability(self, txid: str, alpha: float) -> AsyncIterator[ProbabilityUpdate]:
        summary = await self.get_transaction(txid, alpha)
        if summary is None or summary.time <= 0:
            return

        # The cached origin survives confirmation and reconnects. Exposing it
        # lets clients detect cache eviction or a server restart explicitly.
        blocktime = summary.time
        time_source = summary.time_source
        confirmations = summary.confirmations
        ticks = 0

        while True:
            elapsed = max(0.0, time.time() - blocktime)
            probability = double_spend_probability(elapsed, confirmations, alpha)
            yield ProbabilityUpdate(
                confirmations=confirmations,
                probability=probability,
                elapsed_time=elapsed,
                time_source=time_source,
                time_origin=blocktime,
            )

            if confirmations >= 100 or probability <= 1e-12:
                return

            # Re-check status about every 10s (20 ticks * 0.5s).
            ticks += 1
            if ticks % 20 == 0:
                # If every provider fails, let the API close with its retryable
                # service-unavailable code rather than stream stale confirmations.
                refreshed = await self.get_transaction(txid, alpha)
                if refreshed is not None:
                    # Update the confirmation count but KEEP the original broadcast
                    # (first-seen) clock. The model's elapsed time is measured from
                    # broadcast; switching to the later block time here made elapsed
                    # jump backwards the moment the tx confirmed, and the frontend's
                    # monotonic-append guard then rejected every later update —
                    # freezing the live graph on the first confirmation.
                    confirmations = refreshed.confirmations
            await asyncio.sleep(0.5)

    async def _block_times(self, start_height: int, count: int) -> list[int]:
        """Ascending timestamps for blocks start_height .. start_height+count-1.

        Uses standard Esplora /blocks/:height, supported by both providers.
        Pagination follows the returned heights instead of assuming page size.
        Stops at whatever contiguous run starts at start_height.
        """
        by_height: dict[int, int] = {}
        end = start_height + count - 1
        h = end
        while h >= start_height:
            page = await self._get_json(f"/blocks/{h}", lambda data: _block_page(data, h))
            if not page:
                break
            for block in page:
                height = block.get("height")
                if height is not None and start_height <= height <= end:
                    by_height[height] = int(block.get("timestamp", 0))
            lowest = min(block.get("height", h) for block in page)
            h = lowest - 1
        times: list[int] = []
        height = start_height
        while height in by_height:
            times.append(by_height[height])
            height += 1
        return times

    async def get_history(
        self, txid: str, alpha: float, lttb_threshold: int | None
    ) -> HistoryResponse | None:
        tx = await self._get_json(f"/tx/{txid}", lambda data: _transaction_payload(data, txid))
        if tx is None:
            return None
        status = tx.get("status", {})
        if not status.get("confirmed"):
            return None  # unconfirmed transactions have no history curve yet
        block_height = status.get("block_height")
        block_time = status.get("block_time")
        if block_height is None or not block_time:
            return None

        # Build the curve from the transaction's REAL confirmation timeline: the
        # timestamp of the block it landed in plus the blocks that followed. A
        # slowly-confirmed transaction (blocks hours apart) then genuinely shows
        # risk staying elevated, instead of the old uniform 10-minute model.
        tip = await self._tip_height()
        count = max(1, min(_HISTORY_MAX_BLOCKS, tip - block_height + 1))
        raw_times = await self._block_times(block_height, count)
        if not raw_times:
            return None
        # Bitcoin block timestamps can dip slightly (the 2-hour rule); force a
        # non-decreasing sequence so the confirmation count is well defined.
        block_times: list[int] = []
        running = raw_times[0]
        for stamp in raw_times:
            running = max(running, stamp)
            block_times.append(running)
        t0 = block_times[0]

        def confs_at(elapsed_seconds: int) -> int:
            # Number of blocks mined by t0 + elapsed (at least the inclusion block).
            return max(1, bisect.bisect_right(block_times, t0 + elapsed_seconds))

        # Full graph: sample the real confirmation timeline FINELY (not one point
        # per confirmation) so even a barely-confirmed transaction shows a proper
        # curve instead of a single dot. Run from inclusion until risk is
        # negligible for good; if the tx is still early in its life, run up to
        # "now" (never past it — no future projection). This makes the Full
        # History match the First 5 Hours view for a freshly-confirmed tx and
        # only diverge as the transaction matures past five hours.
        now = int(time.time())
        decay_end: int | None = None
        for k in range(1, len(block_times) + 1):
            e = int(block_times[k - 1] - t0)
            if k >= 2 and double_spend_probability(float(e), k, alpha) <= _NEGLIGIBLE_PROBABILITY:
                decay_end = e
                break
        if decay_end is not None:
            full_limit = decay_end
        elif len(block_times) < _HISTORY_MAX_BLOCKS:
            # Fetched every block up to the chain tip, so the last one is recent;
            # extend to the present (risk is still rising at a low confirmation count).
            full_limit = now - t0
        else:
            # Hit the block-fetch cap; only trust up to the last block we have.
            full_limit = int(block_times[-1] - t0)
        full_limit = max(0, min(full_limit, now - t0))
        # Step keeps the raw point count bounded (~800) for long windows; LTTB
        # downsamples afterwards.
        full_step = max(_FIRST_5H_STEP_SECONDS, full_limit // 800)
        full_rows: list[tuple[float, float]] = []
        for second in range(0, full_limit + 1, full_step):
            confirmations = confs_at(second)
            probability = double_spend_probability(float(second), confirmations, alpha)
            full_rows.append((float(second), float(probability)))

        # First 5 hours: fine resolution with the REAL confirmation count at each
        # step, drawn only up to NOW — never into the future. For an old
        # transaction the whole 5 hours has elapsed, so this is the full window;
        # for a recent one it stops at the present, since we can't know future
        # confirmations (drawing them would show risk rising into time that
        # hasn't happened yet).
        limit = max(0, min(_FIVE_HOURS_SECONDS, int(time.time()) - t0))
        first_5h_rows: list[tuple[float, float]] = []
        for second in range(0, limit + 1, _FIRST_5H_STEP_SECONDS):
            confirmations = confs_at(second)
            probability = double_spend_probability(float(second), confirmations, alpha)
            first_5h_rows.append((float(second), float(probability)))

        # First hour: the same fine-grained curve cut at 60 minutes, where the
        # risk moves fastest. Sliced (not recomputed) so the views always agree.
        first_1h_rows = [row for row in first_5h_rows if row[0] <= _ONE_HOUR_SECONDS]

        return HistoryResponse(
            txid=txid,
            included_block_height=block_height,
            included_block_time=block_time,
            alpha=alpha,
            full_graph=_to_view(full_rows, lttb_threshold, confs_at),
            first_5h=_to_view(first_5h_rows, lttb_threshold, confs_at),
            first_1h=_to_view(first_1h_rows, lttb_threshold, confs_at),
        )


def _to_view(
    rows: list[tuple[float, float]],
    lttb_threshold: int | None,
    confs_at: Callable[[int], int] | None = None,
) -> HistoryView:
    threshold = choose_threshold(len(rows), lttb_threshold)
    sampled = downsample(rows, threshold)
    # Confirmations are stamped after downsampling so LTTB keeps operating on
    # plain (x, y) rows.
    return HistoryView(
        points=[
            ProbabilityPoint(
                elapsed_seconds=x,
                probability=y,
                confirmations=confs_at(int(x)) if confs_at is not None else None,
            )
            for x, y in sampled
        ]
    )

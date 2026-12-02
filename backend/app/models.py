"""Pydantic models that define the API's JSON shapes.

These are the contract between the FastAPI backend and the React frontend.
FastAPI validates and serializes against them automatically, and the
matching TypeScript types on the frontend are hand-mirrored from these.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

TimeSource = Literal["first_seen", "block", "observed"]


class TransactionInput(BaseModel):
    address: str | None = None
    value: float | None = None


class TransactionOutput(BaseModel):
    value: float
    addresses: list[str | None] = []


class TransactionSummary(BaseModel):
    txid: str
    confirmations: int
    inputs: list[TransactionInput]
    outputs: list[TransactionOutput]
    blockhash: str
    time: int
    blocktime: int
    alpha: float
    probability: float
    # Provenance of `time`, the baseline used for the probability clock.
    time_source: TimeSource = "block"
    is_coinbase: bool = False
    label: str | None = None


class ProbabilityUpdate(BaseModel):
    """A single live tick pushed over the WebSocket."""

    confirmations: int
    probability: float
    elapsed_time: float
    time_source: TimeSource = "block"
    time_origin: int | None = None


class ProbabilityPoint(BaseModel):
    elapsed_seconds: float
    probability: float
    # Confirmation count at this instant, so the frontend can show why the
    # curve jumps down. None when the source cannot supply it.
    confirmations: int | None = None


class HistoryView(BaseModel):
    points: list[ProbabilityPoint]


class HistoryResponse(BaseModel):
    txid: str
    included_block_height: int
    included_block_time: int
    alpha: float
    full_graph: HistoryView
    first_5h: HistoryView
    first_1h: HistoryView


class SampleTransaction(BaseModel):
    txid: str
    label: str

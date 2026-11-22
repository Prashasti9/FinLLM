"""Request and response shapes for the API. FastAPI validates every request against these."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class Health(BaseModel):
    status: Literal["ok", "degraded"]
    database: bool
    transactions_loaded: int
    open_cases: int
    ollama: bool
    champion_model: str | None
    anomaly_model: str | None


class CaseSummary(BaseModel):
    case_id: str
    customer_id: str
    risk_score: int
    n_flagged: int
    flagged_from: str
    flagged_to: str
    status: str
    updated_at: str


class CaseTransaction(BaseModel):
    txn_id: str
    timestamp: str
    type: str
    amount: float
    recipient_id: str
    country: str
    reasons: str
    model_score: float | None = None


class Evidence(BaseModel):
    topic: str
    source: str
    page: int
    excerpt: str


class CaseDetail(CaseSummary):
    transactions: list[CaseTransaction]
    regulation: list[Evidence]
    narrative: str | None
    narrative_checks: str | None
    agent_memo: str | None
    agent_suggestion: str | None
    audit_trail: list[dict]


class DecisionIn(BaseModel):
    decision: Literal["escalate", "close", "needs_info"]
    analyst: str = Field(min_length=1, max_length=80)
    note: str = Field(min_length=3, max_length=2000, description="why; every decision must be explained")


class DecisionOut(BaseModel):
    case_id: str
    status: str
    training_labels: int


class JobOut(BaseModel):
    job_id: str
    case_id: str
    status: Literal["queued", "running", "done", "failed"]
    run_id: str | None = None
    suggestion: str | None = None
    checks: str | None = None
    memo: str | None = None
    error: str | None = None


class TransactionIn(BaseModel):
    txn_id: str = Field(pattern=r"^[A-Z0-9_-]{1,32}$")
    timestamp: datetime
    customer_id: str = Field(pattern=r"^C\d{3}$")
    type: Literal["payment", "transfer", "deposit", "withdrawal"]
    amount: float = Field(gt=0, lt=10_000_000)
    recipient_id: str = Field(min_length=1, max_length=32)
    channel: str = "online"
    country: str = Field(pattern=r"^[A-Z]{2}$")


class ScoreIn(BaseModel):
    transactions: list[TransactionIn] = Field(min_length=1, max_length=500)


class ScoreOut(BaseModel):
    txn_id: str
    flagged: bool
    risk_score: int
    reasons: list[str]
    model_score: float | None
    layers: str


class AskIn(BaseModel):
    question: str = Field(min_length=5, max_length=500)
    careful: bool = Field(True, description="thinking model (slower, more accurate) or fast model")


class Source(BaseModel):
    source: str
    page: int


class AskOut(BaseModel):
    answer: str
    sources: list[Source]
    model: str

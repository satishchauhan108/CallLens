from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CompanyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    nse_symbol: str
    bse_scrip_code: str
    enabled: bool


class AnnouncementOut(BaseModel):
    id: int
    company_id: int
    company_name: str
    nse_symbol: str
    exchange: str
    source_id: str
    title: str
    category: str
    published_at: datetime | None
    source_url: str
    transcript_candidate: bool
    first_seen_at: datetime
    transcript_status: str | None
    attachment_status: str = "missing"
    attachment_error: str | None = None


class SyncRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    exchange: str
    status: str
    records_seen: int
    records_added: int
    error: str | None
    started_at: datetime
    completed_at: datetime | None
    records_received: int = 0
    records_normalized: int = 0
    records_skipped: int = 0
    records_rejected: int = 0
    attachments_rejected: int = 0


class SourceEvidence(BaseModel):
    page: int = Field(ge=1)
    quote: str = Field(min_length=1, max_length=600)


class GroundedClaim(BaseModel):
    claim: str
    evidence: SourceEvidence


class FinancialMetric(BaseModel):
    name: str
    value: str
    period: str = ""
    unit: str = ""
    evidence: SourceEvidence


class AnalystQuestion(BaseModel):
    question: str
    answer: str
    analyst: str = ""
    evidence: SourceEvidence


class SummaryOutput(BaseModel):
    executive_summary: list[GroundedClaim]
    financial_metrics: list[FinancialMetric]
    key_points: list[GroundedClaim]
    analyst_qa: list[AnalystQuestion]
    risks_and_caveats: list[GroundedClaim]


class TranscriptOut(BaseModel):
    id: int
    announcement_id: int
    company_name: str
    nse_symbol: str
    exchange: str
    title: str
    source_url: str
    pdf_path: str
    status: str
    error: str | None
    page_count: int
    summary: SummaryOutput | None
    summary_markdown: str | None
    processed_at: datetime | None


class EventOut(BaseModel):
    type: Literal[
        "monitor.started",
        "monitor.completed",
        "connection.ready",
        "announcement.discovered",
        "transcript.processing",
        "transcript.completed",
        "transcript.failed",
    ]
    occurred_at: datetime
    data: dict

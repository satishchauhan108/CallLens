import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from backend.app import processing
from backend.app.database import Base
from backend.app.exchanges import ExchangeError
from backend.app.models import Announcement, Company, SyncRun, Transcript
from backend.app.schemas import GroundedClaim, SourceEvidence, SummaryOutput
from backend.app.transcripts import TranscriptError


def local_database(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def seed_candidate(session_factory, source_url: str):
    with session_factory() as db:
        company = Company(name="Test Company", nse_symbol="TEST", bse_scrip_code="123456")
        db.add(company)
        db.flush()
        announcement = Announcement(
            company_id=company.id,
            exchange="NSE",
            source_id="NSE-test-id",
            title="Transcript of quarterly earnings call",
            category="Investor call",
            source_url=source_url,
            transcript_candidate=True,
            raw_source="{}",
        )
        db.add(announcement)
        db.commit()
        return announcement.id


def test_announcement_insert_is_idempotent_for_repeat_and_duplicate_batch(tmp_path):
    session_factory = local_database(tmp_path)
    with session_factory() as db:
        company = Company(name="Test Company", nse_symbol="TEST", bse_scrip_code="123456")
        db.add(company)
        db.commit()
        record = {
            "company_id": company.id,
            "exchange": "NSE",
            "source_id": "NSE-unique-1",
            "title": "Quarterly results",
            "category": "Financial results",
            "published_at": None,
            "source_url": "",
            "transcript_candidate": False,
            "raw_source": {"seq_id": "NSE-unique-1"},
        }

        assert len(processing._insert_announcements(db, [record, record])) == 1
        assert processing._insert_announcements(db, [record]) == []
        assert db.scalar(select(func.count()).select_from(Announcement)) == 1


def test_pipeline_persists_summary_and_duplicate_calls_download_once(tmp_path, monkeypatch):
    session_factory = local_database(tmp_path)
    announcement_id = seed_candidate(session_factory, "https://www.nseindia.com/transcript.pdf")
    monkeypatch.setattr(processing, "SessionLocal", session_factory)
    monkeypatch.setattr(processing.settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(processing.settings, "pdf_dir", tmp_path / "data" / "pdfs")
    monkeypatch.setattr(processing.settings, "summary_dir", tmp_path / "data" / "summaries")
    downloads = []
    events = []

    def fake_download(url: str, destination: Path) -> Path:
        downloads.append(url)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"%PDF-test")
        return destination

    async def fake_extract(_: Path):
        return [{"page": 1, "text": "Revenue was INR 100 crore for Q4."}]

    summary = SummaryOutput(
        executive_summary=[
            GroundedClaim(
                claim="Q4 revenue was INR 100 crore.",
                evidence=SourceEvidence(page=1, quote="Revenue was INR 100 crore for Q4."),
            )
        ],
        financial_metrics=[],
        key_points=[],
        analyst_qa=[],
        risks_and_caveats=[],
    )

    async def fake_summarize(_):
        return summary

    async def fake_publish(event_type, data):
        events.append((event_type, data))

    monkeypatch.setattr(processing, "download_pdf", fake_download)
    monkeypatch.setattr(processing, "extract_pdf_pages_async", fake_extract)
    monkeypatch.setattr(processing, "summarize_pages_async", fake_summarize)
    monkeypatch.setattr(processing.event_hub, "publish", fake_publish)

    async def run_twice():
        await asyncio.gather(
            processing.process_announcement(announcement_id),
            processing.process_announcement(announcement_id),
        )

    asyncio.run(run_twice())

    with session_factory() as db:
        transcript = db.scalar(select(Transcript))
        assert transcript.status == "completed"
        assert json.loads(transcript.summary_json)["executive_summary"][0]["evidence"]["page"] == 1
        assert "Q4 revenue was INR 100 crore." in transcript.summary_markdown
        assert db.scalar(select(func.count()).select_from(Transcript)) == 1
    assert downloads == ["https://www.nseindia.com/transcript.pdf"]
    assert any(event_type == "transcript.completed" for event_type, _ in events)


def test_pdf_failure_is_persisted_and_surfaces_to_caller(tmp_path, monkeypatch):
    session_factory = local_database(tmp_path)
    announcement_id = seed_candidate(session_factory, "")
    monkeypatch.setattr(processing, "SessionLocal", session_factory)
    events = []

    async def fake_publish(event_type, data):
        events.append((event_type, data))

    monkeypatch.setattr(processing.event_hub, "publish", fake_publish)

    with pytest.raises(TranscriptError, match="no attachment URL"):
        asyncio.run(processing.process_announcement(announcement_id))

    with session_factory() as db:
        transcript = db.scalar(select(Transcript))
        assert transcript.status == "failed"
        assert "no attachment URL" in transcript.error
    assert any(event_type == "transcript.failed" for event_type, _ in events)


def test_ai_retry_reuses_extracted_pages_without_redownloading(tmp_path, monkeypatch):
    session_factory = local_database(tmp_path)
    announcement_id = seed_candidate(session_factory, "https://www.nseindia.com/transcript.pdf")
    with session_factory() as db:
        announcement = db.scalar(select(Announcement))
        db.add(
            Transcript(
                announcement_id=announcement.id,
                status="extracted_ai_failed",
                pdf_path="data/pdfs/transcript.pdf",
                transcript_text="[PAGE 1]\nRevenue was INR 100 crore for Q4.",
                pages_json=json.dumps([{"page": 1, "text": "Revenue was INR 100 crore for Q4."}]),
                error="GEMINI_API_KEY is not configured",
            )
        )
        db.commit()
    monkeypatch.setattr(processing, "SessionLocal", session_factory)
    monkeypatch.setattr(
        processing,
        "download_pdf",
        lambda *_: pytest.fail("A retry with extracted pages must not download the PDF again"),
    )
    events = []

    async def fake_summarize(_):
        return SummaryOutput(
            executive_summary=[],
            financial_metrics=[],
            key_points=[],
            analyst_qa=[],
            risks_and_caveats=[],
        )

    async def fake_publish(event_type, data):
        events.append((event_type, data))

    monkeypatch.setattr(processing, "summarize_pages_async", fake_summarize)
    monkeypatch.setattr(processing.event_hub, "publish", fake_publish)

    asyncio.run(processing.process_announcement(announcement_id))

    with session_factory() as db:
        transcript = db.scalar(select(Transcript))
        assert transcript.status == "completed"
        assert transcript.transcript_text == "[PAGE 1]\nRevenue was INR 100 crore for Q4."
    assert any(event_type == "transcript.completed" for event_type, _ in events)


def _seed_company(session_factory):
    with session_factory() as db:
        company = Company(name="Sync Test Company", nse_symbol="SYNCTEST", bse_scrip_code="123987")
        db.add(company)
        db.commit()
        return company.id


def _quiet_events(monkeypatch):
    async def publish(*_args, **_kwargs):
        return None

    monkeypatch.setattr(processing.event_hub, "publish", publish)


def test_monitor_all_persists_nse_success_when_bse_is_blocked(tmp_path, monkeypatch):
    session_factory = local_database(tmp_path)
    company_id = _seed_company(session_factory)
    monkeypatch.setattr(processing, "SessionLocal", session_factory)
    _quiet_events(monkeypatch)

    class SuccessfulNSE:
        raw_count = 5
        records_seen = 5
        normalized_count = 1
        records_skipped = 0
        records_rejected = 0
        attachments_rejected = 0
        status = "SUCCESS"
        last_error = None

        def fetch(self, _companies, _lookback):
            return [{
                "exchange": "NSE",
                "source_id": "NSE-sync-1",
                "company_id": company_id,
                "title": "Quarterly financial results",
                "category": "Results",
                "published_at": None,
                "source_url": "",
                "transcript_candidate": False,
                "raw_source": {"symbol": "SYNCTEST"},
            }]

        def close(self):
            pass

    class BlockedBSE:
        def fetch(self, *_args):
            raise ExchangeError("HTTP 403 from BSE", status="BLOCKED", http_status=403)

        def close(self):
            pass

    monkeypatch.setattr(processing, "NSEAdapter", SuccessfulNSE)
    monkeypatch.setattr(processing, "BSEAdapter", BlockedBSE)
    results = asyncio.run(processing.monitor_all())

    assert {item["exchange"]: item["status"] for item in results} == {
        "NSE": "success",
        "BSE": "blocked",
    }
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Announcement)) == 1
        runs = {run.exchange: run for run in db.scalars(select(SyncRun)).all()}
        assert runs["NSE"].status == "success"
        assert runs["NSE"].records_received == 5
        assert runs["NSE"].records_seen == 5
        assert runs["NSE"].records_normalized == 1
        assert runs["NSE"].records_added == 1
        assert runs["NSE"].records_skipped == 0
        assert runs["BSE"].status == "blocked"
        assert "403" in runs["BSE"].error


def test_monitor_persists_normalized_duplicate_and_rejection_counters(
    tmp_path, monkeypatch
):
    session_factory = local_database(tmp_path)
    company_id = _seed_company(session_factory)
    monkeypatch.setattr(processing, "SessionLocal", session_factory)
    _quiet_events(monkeypatch)
    record = {
        "exchange": "NSE",
        "source_id": "NSE-counter-1",
        "company_id": company_id,
        "title": "Quarterly financial results",
        "category": "Results",
        "published_at": None,
        "source_url": "",
        "attachment_status": "rejected",
        "attachment_error": "Attachment hostname is not on the configured official-host allowlist",
        "transcript_candidate": False,
        "raw_source": {"symbol": "SYNCTEST"},
    }

    class CountedNSE:
        raw_count = 4
        records_seen = 4
        normalized_count = 2
        records_skipped = 1
        records_rejected = 1
        attachments_rejected = 1
        status = "PARTIAL"
        last_error = "One attachment was rejected"

        def fetch(self, companies, lookback):
            assert len(companies) == 1
            assert lookback > 0
            return [record, record]

        def close(self):
            pass

    monkeypatch.setattr(processing, "NSEAdapter", CountedNSE)
    result = asyncio.run(processing.monitor_exchange("NSE"))

    assert result["status"] == "partial"
    assert result["records_received"] == 4
    assert result["records_seen"] == 4
    assert result["records_normalized"] == 2
    assert result["records_added"] == 1
    assert result["records_skipped"] == 2
    assert result["records_rejected"] == 1
    assert result["attachments_rejected"] == 1

    with session_factory() as db:
        run = db.scalar(select(SyncRun))
        announcement = db.scalar(select(Announcement))
        assert run.records_received == 4
        assert run.records_normalized == 2
        assert run.records_added == 1
        assert run.records_skipped == 2
        assert run.records_rejected == 1
        assert run.attachments_rejected == 1
        assert announcement.attachment_status == "rejected"
        assert announcement.source_url == ""


def test_monitor_all_persists_both_exchange_failures_independently(tmp_path, monkeypatch):
    session_factory = local_database(tmp_path)
    _seed_company(session_factory)
    monkeypatch.setattr(processing, "SessionLocal", session_factory)
    _quiet_events(monkeypatch)

    class FailedNSE:
        def fetch(self, *_args):
            raise ExchangeError("NSE JSON response invalid", status="UNAVAILABLE")

        def close(self):
            pass

    class BlockedBSE:
        def fetch(self, *_args):
            raise ExchangeError("HTTP 403 from BSE", status="BLOCKED", http_status=403)

        def close(self):
            pass

    monkeypatch.setattr(processing, "NSEAdapter", FailedNSE)
    monkeypatch.setattr(processing, "BSEAdapter", BlockedBSE)
    results = asyncio.run(processing.monitor_all())

    assert {item["exchange"]: item["status"] for item in results} == {
        "NSE": "unavailable",
        "BSE": "blocked",
    }
    with session_factory() as db:
        runs = {run.exchange: run for run in db.scalars(select(SyncRun)).all()}
        assert runs["NSE"].status == "unavailable"
        assert runs["BSE"].status == "blocked"

import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .config import settings
from .database import SessionLocal
from .events import event_hub
from .exchanges import BSEAdapter, NSEAdapter
from .models import Announcement, Company, SyncRun, Transcript
from .summarizer import SummarizationError, summarize_pages_async
from .transcripts import TranscriptError, download_pdf, extract_pdf_pages_async

logger = logging.getLogger(__name__)
_processing_locks: dict[int, asyncio.Lock] = {}


def _markdown(summary: dict[str, Any]) -> str:
    lines = ["# Earnings call summary", "", "## Executive summary", ""]
    lines.extend(_cited_claim(claim) for claim in summary["executive_summary"])
    lines.extend(["## Financial metrics", ""])
    if summary["financial_metrics"]:
        lines.extend(["| Metric | Value | Period | Unit | Page |", "| --- | ---: | --- | --- | ---: |"])
        for metric in summary["financial_metrics"]:
            value = str(metric["value"]).replace("|", "\\|")
            lines.append(
                f"| {metric['name']} | {value} | {metric['period']} | {metric['unit']} | "
                f"{metric['evidence']['page']} |"
            )
    else:
        lines.append("No financial metrics were returned.")
    lines.extend(["", "## Key points", ""])
    lines.extend(_cited_claim(point) for point in summary["key_points"])
    lines.extend(["", "## Analyst Q&A", ""])
    if summary["analyst_qa"]:
        for item in summary["analyst_qa"]:
            lines.extend(
                [
                    f"**Q: {item['question']}**",
                    "",
                    f"A: {item['answer']}",
                    "",
                    f"Source: page {item['evidence']['page']} — “{item['evidence']['quote']}”",
                    "",
                ]
            )
    else:
        lines.append("No analyst Q&A was returned.")
    lines.extend(["", "## Risks and caveats", ""])
    lines.extend(_cited_claim(risk) for risk in summary["risks_and_caveats"])
    lines.extend(["", "*Generated from the cited transcript; verify source evidence before relying on figures.*", ""])
    return "\n".join(lines)


def _cited_claim(claim: dict[str, Any]) -> str:
    evidence = claim["evidence"]
    quote = str(evidence["quote"]).replace("|", "\\|")
    return f"- {claim['claim']} (p. {evidence['page']}: “{quote}”)"


async def process_announcement(announcement_id: int) -> None:
    lock = _processing_locks.setdefault(announcement_id, asyncio.Lock())
    async with lock:
        await _process_announcement(announcement_id)


async def _process_announcement(announcement_id: int) -> None:
    with SessionLocal() as db:
        announcement = db.scalar(
            select(Announcement)
            .options(joinedload(Announcement.company), joinedload(Announcement.transcript))
            .where(Announcement.id == announcement_id)
        )
        if announcement is None:
            raise LookupError(f"Announcement {announcement_id} was not found")
        if not announcement.transcript_candidate:
            raise ValueError("Announcement is not classified as a transcript candidate")
        transcript = announcement.transcript
        if transcript is None:
            transcript = Transcript(announcement_id=announcement.id, status="queued")
            db.add(transcript)
            db.commit()
            db.refresh(transcript)
        if transcript.status == "completed":
            return
        cached_pages: list[dict[str, Any]] | None = None
        if transcript.status in {"extracted_ai_failed", "summarizing", "downloading"} and transcript.pages_json:
            try:
                cached_pages = json.loads(transcript.pages_json)
            except (TypeError, ValueError):
                logger.exception("Stored extracted pages are invalid for transcript %s", transcript.id)
            if not cached_pages:
                cached_pages = None
        transcript.status = "summarizing" if cached_pages else "downloading"
        transcript.error = None
        db.commit()
        transcript_id = transcript.id
        source_url = announcement.source_url
        exchange = announcement.exchange
        symbol = announcement.company.nse_symbol
        title = announcement.title
        attachment_status = announcement.attachment_status
        attachment_error = announcement.attachment_error
    await event_hub.publish(
        "transcript.processing",
        {
            "transcript_id": transcript_id,
            "symbol": symbol,
            "status": "summarizing" if cached_pages else "downloading",
        },
    )
    try:
        if cached_pages is None:
            if not source_url:
                if attachment_status == "rejected":
                    raise TranscriptError(
                        attachment_error or "The exchange attachment was rejected"
                    )
                raise TranscriptError(
                    attachment_error or "The exchange announcement has no attachment URL"
                )
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", source_url.rsplit("/", 1)[-1])[:100]
            if not safe_name.lower().endswith(".pdf"):
                safe_name = hashlib.sha256(source_url.encode()).hexdigest() + ".pdf"
            destination = settings.pdf_dir / exchange.lower() / symbol.lower() / safe_name
            path = await asyncio.to_thread(download_pdf, source_url, destination)
            pages = await extract_pdf_pages_async(path)
            extracted_text = "\n\n".join(f"[PAGE {page['page']}]\n{page['text']}" for page in pages)
            with SessionLocal() as db:
                transcript = db.get(Transcript, transcript_id)
                if transcript is None:
                    raise LookupError(f"Transcript {transcript_id} disappeared during processing")
                transcript.pdf_path = str(path.relative_to(settings.data_dir.parent))
                transcript.transcript_text = extracted_text
                transcript.pages_json = json.dumps(pages, ensure_ascii=False)
                transcript.status = "summarizing"
                db.commit()
        else:
            pages = cached_pages
        summary = await summarize_pages_async(pages)
        summary_data = summary.model_dump(mode="json")
        markdown = _markdown(summary_data)
        settings.summary_dir.mkdir(parents=True, exist_ok=True)
        markdown_path = settings.summary_dir / f"{transcript_id}.md"
        markdown_path.write_text(markdown, encoding="utf-8")
        with SessionLocal() as db:
            transcript = db.get(Transcript, transcript_id)
            if transcript is None:
                raise LookupError(f"Transcript {transcript_id} disappeared before summary save")
            transcript.summary_json = json.dumps(summary_data, ensure_ascii=False)
            transcript.summary_markdown = markdown
            transcript.status = "completed"
            transcript.error = None
            transcript.processed_at = datetime.now(timezone.utc)
            db.commit()
        await event_hub.publish(
            "transcript.completed",
            {
                "transcript_id": transcript_id,
                "symbol": symbol,
                "title": title,
                "status": "completed",
                "summary": summary_data,
            },
        )
    except Exception as exc:
        logger.exception("Transcript processing failed for announcement %s", announcement_id)
        with SessionLocal() as db:
            transcript = db.get(Transcript, transcript_id)
            if transcript is not None:
                transcript.status = (
                    "extracted_ai_failed" if transcript.pages_json and transcript.status == "summarizing" else "failed"
                )
                transcript.error = str(exc)
                transcript.processed_at = datetime.now(timezone.utc)
                db.commit()
        await event_hub.publish(
            "transcript.failed",
            {"transcript_id": transcript_id, "symbol": symbol, "status": "failed", "error": str(exc)},
        )
        raise


def _save_sync_run(
    exchange: str,
    status: str,
    seen: int,
    added: int,
    error: str | None,
    *,
    received: int = 0,
    normalized: int = 0,
    skipped: int = 0,
    rejected: int = 0,
    attachments_rejected: int = 0,
) -> int:
    with SessionLocal() as db:
        row = SyncRun(
            exchange=exchange,
            status=status,
            records_received=received,
            records_seen=seen,
            records_normalized=normalized,
            records_added=added,
            records_skipped=skipped,
            records_rejected=rejected,
            attachments_rejected=attachments_rejected,
            error=error,
            completed_at=datetime.now(timezone.utc),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id


def _insert_announcements(db: Session, records: list[dict[str, Any]]) -> list[Announcement]:
    added: list[Announcement] = []
    seen_sources: set[tuple[str, str]] = set()
    for record in records:
        key = (record["exchange"], record["source_id"])
        if key in seen_sources:
            continue
        seen_sources.add(key)
        exists = db.scalar(
            select(Announcement.id).where(
                Announcement.exchange == record["exchange"],
                Announcement.source_id == record["source_id"],
            )
        )
        if exists is not None:
            continue
        announcement = Announcement(
            company_id=record["company_id"],
            exchange=record["exchange"],
            source_id=record["source_id"],
            title=record["title"],
            category=record["category"],
            published_at=record["published_at"],
            source_url=record["source_url"],
            attachment_status=record.get("attachment_status", "missing"),
            attachment_error=record.get("attachment_error"),
            transcript_candidate=record["transcript_candidate"],
            raw_source=json.dumps(record["raw_source"], ensure_ascii=False, default=str),
        )
        db.add(announcement)
        added.append(announcement)
    try:
        db.commit()
    except Exception:
        db.rollback()
        # A concurrent poll may have inserted the same exchange announcement.
        for record in records:
            exists = db.scalar(
                select(Announcement.id).where(
                    Announcement.exchange == record["exchange"],
                    Announcement.source_id == record["source_id"],
                )
            )
            if exists is None:
                raise
        return []
    for announcement in added:
        db.refresh(announcement)
    return added


async def monitor_exchange(exchange: str) -> dict[str, Any]:
    await event_hub.publish("monitor.started", {"exchange": exchange})
    started = datetime.now(timezone.utc)
    records_seen = 0
    records_received = 0
    records_normalized = 0
    records_added = 0
    records_skipped = 0
    records_rejected = 0
    attachments_rejected = 0
    result_status = "unavailable"
    adapter: NSEAdapter | BSEAdapter | None = None
    try:
        with SessionLocal() as db:
            companies = list(db.scalars(select(Company).where(Company.enabled.is_(True))).all())
        adapter = NSEAdapter() if exchange == "NSE" else BSEAdapter()
        try:
            records = await asyncio.to_thread(
                adapter.fetch, companies, settings.announcement_lookback_days
            )
            source_warning = getattr(adapter, "last_error", None)
            source_status = getattr(adapter, "status", "SUCCESS")
        finally:
            adapter.close()
        records_received = getattr(adapter, "raw_count", len(records))
        records_seen = getattr(adapter, "records_seen", records_received)
        records_normalized = getattr(adapter, "normalized_count", len(records))
        records_rejected = getattr(adapter, "records_rejected", 0)
        attachments_rejected = getattr(adapter, "attachments_rejected", 0)
        logger.info(
            "%s synchronization: received=%d seen=%d normalized=%d rejected=%d "
            "attachments_rejected=%d",
            exchange,
            records_received,
            records_seen,
            records_normalized,
            records_rejected,
            attachments_rejected,
        )
        discovered_events: list[dict[str, Any]] = []
        with SessionLocal() as db:
            added = _insert_announcements(db, records)
            records_added = len(added)
            for item in added:
                company = db.get(Company, item.company_id)
                discovered_events.append(
                    {
                        "announcement_id": item.id,
                        "exchange": item.exchange,
                        "symbol": company.nse_symbol if company else "",
                        "title": item.title,
                        "transcript_candidate": item.transcript_candidate,
                        "source_url": item.source_url,
                    }
                )
        records_skipped = getattr(adapter, "records_skipped", 0) + max(
            0, records_normalized - records_added
        )
        run_status = source_status.lower()
        if source_warning and run_status == "success":
            run_status = "partial"
        result_status = run_status
        _save_sync_run(
            exchange,
            run_status,
            records_seen,
            records_added,
            source_warning,
            received=records_received,
            normalized=records_normalized,
            skipped=records_skipped,
            rejected=records_rejected,
            attachments_rejected=attachments_rejected,
        )
        for event in discovered_events:
            await event_hub.publish("announcement.discovered", event)
        return {
            "exchange": exchange,
            "status": run_status,
            "records_received": records_received,
            "records_seen": records_seen,
            "records_normalized": records_normalized,
            "records_added": records_added,
            "records_skipped": records_skipped,
            "records_rejected": records_rejected,
            "attachments_rejected": attachments_rejected,
            "error": source_warning,
        }
    except Exception as exc:
        error_status = getattr(exc, "status", "unavailable").lower()
        result_status = error_status
        records_received = getattr(adapter, "raw_count", records_received)
        records_seen = getattr(adapter, "records_seen", records_received)
        records_normalized = getattr(adapter, "normalized_count", records_normalized)
        records_skipped = getattr(adapter, "records_skipped", records_skipped) + max(
            0, records_normalized - records_added
        )
        records_rejected = getattr(adapter, "records_rejected", records_rejected)
        attachments_rejected = getattr(adapter, "attachments_rejected", attachments_rejected)
        error_message = str(exc)
        logger.exception(
            "%s announcement sync %s (raw=%d normalized=%d)",
            exchange,
            error_status,
            getattr(adapter, "raw_count", 0),
            getattr(adapter, "normalized_count", 0),
        )
        _save_sync_run(
            exchange,
            error_status,
            records_seen,
            records_added,
            error_message,
            received=records_received,
            normalized=records_normalized,
            skipped=records_skipped,
            rejected=records_rejected,
            attachments_rejected=attachments_rejected,
        )
        return {
            "exchange": exchange,
            "status": error_status,
            "records_received": records_received,
            "records_seen": records_seen,
            "records_normalized": records_normalized,
            "records_added": records_added,
            "records_skipped": records_skipped,
            "records_rejected": records_rejected,
            "attachments_rejected": attachments_rejected,
            "error": error_message,
        }
    finally:
        await event_hub.publish(
            "monitor.completed",
            {
                "exchange": exchange,
                "elapsed_seconds": (datetime.now(timezone.utc) - started).total_seconds(),
                "status": result_status,
                "records_received": records_received,
                "records_seen": records_seen,
                "records_normalized": records_normalized,
                "records_added": records_added,
                "records_rejected": records_rejected,
                "attachments_rejected": attachments_rejected,
            },
        )


async def monitor_all() -> list[dict[str, Any]]:
    return await asyncio.gather(monitor_exchange("NSE"), monitor_exchange("BSE"))


async def process_pending_transcripts() -> None:
    with SessionLocal() as db:
        pending = list(
            db.scalars(
                select(Announcement.id)
                .outerjoin(Transcript, Transcript.announcement_id == Announcement.id)
                .where(
                    Announcement.transcript_candidate.is_(True),
                    (Transcript.id.is_(None))
                    | Transcript.status.in_(
                        ["queued", "failed", "extracted_ai_failed", "downloading", "summarizing"]
                    ),
                )
            ).all()
        )
    for announcement_id in pending:
        try:
            await process_announcement(announcement_id)
        except (TranscriptError, SummarizationError, OSError, LookupError, ValueError):
            logger.exception("Automatic processing failed for announcement %s", announcement_id)
            continue
        except Exception:
            logger.exception("Unexpected automatic processing failure for announcement %s", announcement_id)
            continue


async def monitoring_loop(stop: asyncio.Event) -> None:
    if settings.monitor_on_startup:
        await monitor_all()
        await process_pending_transcripts()
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.monitor_interval_minutes * 60)
        except asyncio.TimeoutError:
            await monitor_all()
            await process_pending_transcripts()

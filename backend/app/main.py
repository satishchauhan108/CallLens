import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, inspect, select, text
from sqlalchemy.orm import Session, joinedload

from .config import ROOT_DIR, settings
from .database import Base, SessionLocal, engine, get_db
from .events import event_hub
from .models import Announcement, Company, SyncRun, Transcript
from .processing import monitor_all, monitoring_loop, process_announcement, process_pending_transcripts
from .schemas import AnnouncementOut, CompanyOut, SyncRunOut, SummaryOutput, TranscriptOut

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("calllens")

WATCHLIST = (
    ("Reliance Industries Limited", "RELIANCE", "500325"),
    ("Tata Consultancy Services Limited", "TCS", "532540"),
    ("Infosys Limited", "INFY", "500209"),
    ("HDFC Bank Limited", "HDFCBANK", "500180"),
    ("ICICI Bank Limited", "ICICIBANK", "532174"),
    ("Wipro Limited", "WIPRO", "507685"),
    ("Tata Motors Limited", "TATAMOTORS", "500570"),
    ("Bharti Airtel Limited", "BHARTIARTL", "532454"),
)


def initialize_database() -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.pdf_dir.mkdir(parents=True, exist_ok=True)
    settings.summary_dir.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    _migrate_existing_schema()
    with SessionLocal() as db:
        for name, symbol, scrip_code in WATCHLIST:
            company = db.scalar(select(Company).where(Company.nse_symbol == symbol))
            if company is None:
                db.add(Company(name=name, nse_symbol=symbol, bse_scrip_code=scrip_code))
        db.commit()


def _migrate_existing_schema() -> None:
    additions = {
        "announcements": {
            "attachment_status": "VARCHAR(20) NOT NULL DEFAULT 'missing'",
            "attachment_error": "TEXT",
        },
        "sync_runs": {
            "records_received": "INTEGER NOT NULL DEFAULT 0",
            "records_normalized": "INTEGER NOT NULL DEFAULT 0",
            "records_skipped": "INTEGER NOT NULL DEFAULT 0",
            "records_rejected": "INTEGER NOT NULL DEFAULT 0",
            "attachments_rejected": "INTEGER NOT NULL DEFAULT 0",
        },
    }
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table, columns in additions.items():
            if table not in tables:
                continue
            existing = {column["name"] for column in inspector.get_columns(table)}
            for name, definition in columns.items():
                if name not in existing:
                    connection.execute(
                        text(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_database()
    stop = asyncio.Event()
    monitor_task = asyncio.create_task(monitoring_loop(stop), name="calllens-monitor")
    try:
        yield
    finally:
        stop.set()
        monitor_task.cancel()
        with suppress(asyncio.CancelledError):
            await monitor_task


app = FastAPI(
    title="CallLens",
    description="Indian listed-company announcement monitoring and evidence-grounded earnings-call intelligence.",
    version="1.0.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


def _transcript_status(announcement: Announcement) -> str | None:
    return announcement.transcript.status if announcement.transcript else None


def _announcement_out(item: Announcement) -> AnnouncementOut:
    return AnnouncementOut(
        id=item.id,
        company_id=item.company_id,
        company_name=item.company.name,
        nse_symbol=item.company.nse_symbol,
        exchange=item.exchange,
        source_id=item.source_id,
        title=item.title,
        category=item.category,
        published_at=item.published_at,
        source_url=item.source_url,
        attachment_status=item.attachment_status,
        attachment_error=item.attachment_error,
        transcript_candidate=item.transcript_candidate,
        first_seen_at=item.first_seen_at,
        transcript_status=_transcript_status(item),
    )


def _transcript_out(item: Transcript) -> TranscriptOut:
    announcement = item.announcement
    summary = SummaryOutput.model_validate_json(item.summary_json) if item.summary_json else None
    try:
        page_count = len(json.loads(item.pages_json))
    except (TypeError, ValueError):
        page_count = 0
    return TranscriptOut(
        id=item.id,
        announcement_id=item.announcement_id,
        company_name=announcement.company.name,
        nse_symbol=announcement.company.nse_symbol,
        exchange=announcement.exchange,
        title=announcement.title,
        source_url=announcement.source_url,
        pdf_path=item.pdf_path,
        status=item.status,
        error=item.error,
        page_count=page_count,
        summary=summary,
        summary_markdown=item.summary_markdown,
        processed_at=item.processed_at,
    )


@app.get("/api/health")
def health(db: Session = Depends(get_db)) -> dict:
    try:
        db.execute(text("SELECT 1"))
        companies = db.scalar(select(func.count()).select_from(Company)) or 0
        announcements = db.scalar(select(func.count()).select_from(Announcement)) or 0
    except Exception as exc:
        logger.exception("Database health check failed")
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {
        "status": "ok",
        "database": "connected",
        "companies_configured": companies,
        "announcements_persisted": announcements,
        "gemini_configured": bool(settings.gemini_api_key),
        "monitor_interval_minutes": settings.monitor_interval_minutes,
    }


@app.get("/api/companies", response_model=list[CompanyOut])
def companies(db: Session = Depends(get_db)) -> list[Company]:
    return list(db.scalars(select(Company).order_by(Company.name)).all())


@app.get("/api/announcements", response_model=list[AnnouncementOut])
def announcements(
    limit: int = Query(default=100, ge=1, le=500),
    symbol: str | None = None,
    transcript_only: bool = False,
    db: Session = Depends(get_db),
) -> list[AnnouncementOut]:
    query = select(Announcement).options(
        joinedload(Announcement.company), joinedload(Announcement.transcript)
    )
    if symbol:
        query = query.join(Company).where(Company.nse_symbol == symbol.upper())
    if transcript_only:
        query = query.where(Announcement.transcript_candidate.is_(True))
    items = db.scalars(query.order_by(Announcement.published_at.desc(), Announcement.id.desc()).limit(limit)).unique()
    return [_announcement_out(item) for item in items]


@app.get("/api/sync-runs", response_model=list[SyncRunOut])
def sync_runs(limit: int = Query(default=20, ge=1, le=100), db: Session = Depends(get_db)):
    return list(db.scalars(select(SyncRun).order_by(SyncRun.id.desc()).limit(limit)).all())


@app.post("/api/monitoring/run", status_code=202)
async def run_monitoring(background_tasks: BackgroundTasks) -> dict:
    background_tasks.add_task(monitor_all)
    background_tasks.add_task(process_pending_transcripts)
    return {"status": "scheduled", "sources": ["NSE", "BSE"]}


@app.get("/api/transcripts", response_model=list[TranscriptOut])
def transcripts(
    limit: int = Query(default=50, ge=1, le=200), db: Session = Depends(get_db)
) -> list[TranscriptOut]:
    items = db.scalars(
        select(Transcript)
        .options(joinedload(Transcript.announcement).joinedload(Announcement.company))
        .order_by(Transcript.id.desc())
        .limit(limit)
    ).unique()
    return [_transcript_out(item) for item in items]


@app.get("/api/transcripts/{transcript_id}", response_model=TranscriptOut)
def transcript(transcript_id: int, db: Session = Depends(get_db)) -> TranscriptOut:
    item = db.scalar(
        select(Transcript)
        .options(joinedload(Transcript.announcement).joinedload(Announcement.company))
        .where(Transcript.id == transcript_id)
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    return _transcript_out(item)


@app.get("/api/transcripts/{transcript_id}/pages")
def transcript_pages(transcript_id: int, db: Session = Depends(get_db)) -> dict:
    item = db.get(Transcript, transcript_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    try:
        pages = json.loads(item.pages_json)
    except (TypeError, ValueError) as exc:
        logger.exception("Stored transcript pages are invalid for transcript %s", transcript_id)
        raise HTTPException(status_code=500, detail="Stored transcript pages are invalid") from exc
    return {"transcript_id": transcript_id, "pages": pages}


@app.post("/api/announcements/{announcement_id}/process", status_code=202)
async def process_transcript(announcement_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db)) -> dict:
    item = db.scalar(select(Announcement).where(Announcement.id == announcement_id))
    if item is None:
        raise HTTPException(status_code=404, detail="Announcement not found")
    if not item.transcript_candidate:
        raise HTTPException(status_code=422, detail="Announcement is not a transcript candidate")
    background_tasks.add_task(process_announcement, announcement_id)
    return {"status": "scheduled", "announcement_id": announcement_id}


@app.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    try:
        await event_hub.connect(websocket)
        while True:
            await websocket.receive_text()
    except (WebSocketDisconnect, RuntimeError, OSError):
        await event_hub.disconnect(websocket)


@app.get("/api")
def api_root() -> dict:
    return {"name": "CallLens API", "docs": "/docs", "health": "/api/health"}


frontend_dist = ROOT_DIR / "frontend" / "dist"
if frontend_dist.is_dir():
    app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="frontend")

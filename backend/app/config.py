import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
load_dotenv(ROOT_DIR / ".env")


def _integer(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return min(max(value, minimum), maximum)


def _host_allowlist(name: str, default: str) -> frozenset[str]:
    return frozenset(
        host.strip().lower().rstrip(".")
        for host in os.getenv(name, default).split(",")
        if host.strip()
    )


class Settings:
    database_url = os.getenv("DATABASE_URL", "sqlite:///./data/calllens.db")
    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    monitor_interval_minutes = _integer("MONITOR_INTERVAL_MINUTES", 30, 1, 1440)
    monitor_on_startup = os.getenv("MONITOR_ON_STARTUP", "true").lower() == "true"
    announcement_lookback_days = _integer("ANNOUNCEMENT_LOOKBACK_DAYS", 7, 1, 90)
    max_pdf_bytes = _integer("MAX_PDF_BYTES", 52_428_800, 1_048_576, 104_857_600)
    nse_document_hosts = _host_allowlist(
        "NSE_DOCUMENT_HOSTS", "nsearchives.nseindia.in"
    )
    bse_document_hosts = _host_allowlist(
        "BSE_DOCUMENT_HOSTS", "www.bseindia.com,bseindia.com"
    )
    data_dir = ROOT_DIR / "data"
    pdf_dir = data_dir / "pdfs"
    summary_dir = data_dir / "summaries"


settings = Settings()

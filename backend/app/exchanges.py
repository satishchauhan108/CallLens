import hashlib
import html
import ipaddress
import logging
import re
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from .config import settings

logger = logging.getLogger(__name__)
BSE_403_COOLDOWN_THRESHOLD = 2
BSE_403_COOLDOWN_SECONDS = 30 * 60
_bse_403_lock = Lock()
_bse_403_count = 0
_bse_cooldown_until = 0.0


class ExchangeError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status: str = "UNAVAILABLE",
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.http_status = http_status


def _validate_json_response(response: httpx.Response, exchange: str) -> Any:
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in {"application/json", "text/json"} and not content_type.endswith("+json"):
        raise ExchangeError(
            f"{exchange} returned non-JSON content type: {content_type or 'missing'}"
        )
    try:
        return response.json()
    except ValueError as exc:
        raise ExchangeError(f"{exchange} returned invalid JSON") from exc


def clean_text(value: Any) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]*>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _field(item: dict[str, Any], *names: str) -> Any:
    lowered = {str(key).lower(): value for key, value in item.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value is not None:
            return value
    return None


def _first_nonempty_field(item: dict[str, Any], *names: str) -> Any:
    for name in names:
        value = _field(item, name)
        if value is not None and str(value).strip():
            return value
    return None


def _record_bse_forbidden() -> None:
    global _bse_403_count, _bse_cooldown_until
    with _bse_403_lock:
        _bse_403_count += 1
        if _bse_403_count >= BSE_403_COOLDOWN_THRESHOLD:
            _bse_cooldown_until = monotonic() + BSE_403_COOLDOWN_SECONDS
            _bse_403_count = 0


def _record_bse_success() -> None:
    global _bse_403_count
    with _bse_403_lock:
        _bse_403_count = 0


def _bse_cooldown_remaining() -> int:
    with _bse_403_lock:
        return max(0, int(_bse_cooldown_until - monotonic()))


def transcript_is_candidate(
    title: str, category: str = "", document_title: str = ""
) -> bool:
    text = clean_text(f"{title} {category} {document_title}").lower()
    has_transcript = bool(re.search(r"\btranscript(?:s)?\b", text))
    earnings_context = bool(
        re.search(
            r"\b(earnings?|financial results?|analyst|investor|conference|quarterly results?)\b",
            text,
        )
    )
    call_context = bool(re.search(r"\bcall\b", text))
    excluded = bool(
        re.search(
            r"\b(board meeting|investor presentations?|earnings? presentations?|"
            r"audio(?: recording)?|voice recording|recording|webcast)\b",
            text,
        )
    )
    return has_transcript and earnings_context and call_context and not excluded


def _stable_id(exchange: str, item: dict[str, Any]) -> str:
    if exchange == "NSE":
        keys = ("seq_id", "id")
        fallback_fields = (
            "symbol",
            "desc",
            "attchmntText",
            "subject",
            "sm_name",
            "an_dt",
            "broadcastDateTime",
            "attchmntFile",
        )
    else:
        keys = ("NEWSID", "NEWS_ID", "id")
        fallback_fields = (
            "SCRIP_CD",
            "NEWSSUB",
            "NEWS_SUB",
            "NEWS_DT",
            "CATEGORYNAME",
            "ATTACHMENTNAME",
        )
    for key in keys:
        value = _first_nonempty_field(item, key)
        if value is not None and str(value).strip():
            return str(value).strip()
    seed = "|".join(str(_field(item, key) or "").strip() for key in fallback_fields)
    return hashlib.sha256(f"{exchange}|{seed}".encode("utf-8")).hexdigest()


def _safe_source_url(exchange: str, raw_url: str) -> tuple[str, str, str | None]:
    if not raw_url:
        return "", "missing", "Announcement did not include an attachment URL"
    attachment = raw_url.strip()
    base = (
        "https://nsearchives.nseindia.in/"
        if exchange == "NSE"
        else "https://www.bseindia.com/"
    )
    try:
        if any(ord(character) < 32 for character in attachment):
            return "", "rejected", "Attachment URL contains control characters"
        if exchange == "BSE" and not urlparse(attachment).scheme:
            normalized = attachment.lstrip("/")
            if normalized.lower().startswith(("attachlive/", "attach_live/")):
                attachment = f"/xml-data/corpfiling/{normalized}"
            elif "/" not in normalized and not normalized.lower().startswith("xml-data/"):
                attachment = f"/xml-data/corpfiling/AttachLive/{normalized}"
        resolved = urljoin(base, attachment)
        parsed = urlparse(resolved)
        host = (parsed.hostname or "").lower().rstrip(".")
        allowed_hosts = (
            settings.nse_document_hosts
            if exchange == "NSE"
            else settings.bse_document_hosts
        )
        try:
            ipaddress.ip_address(host)
            is_ip_address = True
        except ValueError:
            is_ip_address = False
        if parsed.scheme.lower() != "https":
            reason = "Attachment URL must use HTTPS"
        elif not host:
            reason = "Attachment URL has no hostname"
        elif is_ip_address or host == "localhost" or host.endswith(
            (".localhost", ".local")
        ):
            reason = "Attachment URL cannot target an IP or local hostname"
        elif parsed.username is not None or parsed.password is not None:
            reason = "Attachment URL must not contain credentials"
        elif parsed.port not in (None, 443):
            reason = "Attachment URL uses an unapproved port"
        elif host not in allowed_hosts:
            reason = "Attachment hostname is not on the configured official-host allowlist"
        else:
            return resolved, "available", None
    except ValueError:
        host = "invalid"
        reason = "Attachment URL is malformed"
    return "", "rejected", reason


def _parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    raw = clean_text(value)
    if not raw:
        return None
    candidates = (raw, raw.replace("T", " "))
    formats = (
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d-%m-%Y %H:%M",
        "%d-%b-%Y",
        "%d/%m/%Y",
        "%Y-%m-%d",
    )
    for candidate in candidates:
        for fmt in formats:
            try:
                return datetime.strptime(candidate, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        try:
            parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _canonical(exchange: str, item: dict[str, Any], company: Any) -> dict[str, Any]:
    if exchange == "NSE":
        title = clean_text(
            _first_nonempty_field(
                item, "attchmntText", "subject", "headline", "title", "desc"
            )
        )
        category = clean_text(_first_nonempty_field(item, "desc", "category", "categoryname"))
        published = _field(item, "an_dt", "broadcastDateTime", "news_dt", "date")
        pdf_url = _field(item, "attchmntFile", "attachmentname", "pdfUrl", "pdf_url") or ""
        source_id = _stable_id(exchange, item)
    else:
        title = clean_text(
            _field(item, "NEWSSUB", "NEWS_SUB", "HEADLINE", "TITLE")
        )
        category = clean_text(_field(item, "CATEGORYNAME", "CATEGORY", "CATNAME"))
        published = _field(item, "NEWS_DT", "NEWS_DATE", "DT_TM")
        pdf_url = (
            _field(item, "ATTACHMENTNAME", "ATTACHMENT", "ATTACHMENT_URL", "PDF_URL")
            or ""
        )
        source_id = _stable_id(exchange, item)
    if not title:
        raise ExchangeError(f"{exchange} returned an announcement without a recognized title field")
    source_url, attachment_status, attachment_error = _safe_source_url(
        exchange, str(pdf_url)
    )
    document_title = urlparse(source_url).path.rsplit("/", 1)[-1] if source_url else ""
    if attachment_status == "rejected":
        try:
            attachment_host = (urlparse(str(pdf_url)).hostname or "none").lower()
        except ValueError:
            attachment_host = "invalid"
        logger.warning(
            "%s attachment rejected: fields=%s attachment_host=%s category=%r "
            "description=%r decision=%s reason=%s",
            exchange,
            sorted(str(key) for key in item),
            attachment_host,
            category[:160],
            title[:160],
            attachment_status,
            attachment_error,
        )
    return {
        "exchange": exchange,
        "source_id": source_id,
        "title": title,
        "category": category,
        "published_at": _parse_datetime(published),
        "source_url": source_url,
        "attachment_status": attachment_status,
        "attachment_error": attachment_error,
        "transcript_candidate": transcript_is_candidate(
            title, category, document_title
        ),
        "raw_source": item,
        "company_id": company.id,
    }


class NSEAdapter:
    endpoint = "https://nseindia.in/api/corporate-announcements"
    alternate_endpoint = "https://www.nseindia.com/api/corporate-announcements"

    def __init__(self, client: httpx.Client | None = None) -> None:
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(20.0, connect=8.0),
            follow_redirects=True,
            trust_env=False,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://www.nseindia.in/",
            },
        )
        self._owns_client = client is None
        self.last_error: str | None = None
        self.raw_count = 0
        self.records_seen = 0
        self.normalized_count = 0
        self.records_skipped = 0
        self.records_rejected = 0
        self.attachments_rejected = 0
        self.status = "SUCCESS"

    def fetch(self, companies: list[Any], lookback_days: int = 7) -> list[dict[str, Any]]:
        self.last_error = None
        self.raw_count = 0
        self.records_seen = 0
        self.normalized_count = 0
        self.records_skipped = 0
        self.records_rejected = 0
        self.attachments_rejected = 0
        self.status = "SUCCESS"
        symbols = {company.nse_symbol.upper(): company for company in companies}
        start = (date.today() - timedelta(days=lookback_days)).strftime("%d-%m-%Y")
        end = date.today().strftime("%d-%m-%Y")
        # The landing page establishes NSE cookies in normal browser sessions.
        # It is optional: a network or bot-protection 403 on that page must not
        # prevent an otherwise reachable announcement endpoint from being tried.
        with suppress(httpx.HTTPError):
            self.client.get("https://nseindia.in/", timeout=10)
        params = {"index": "equities", "from_date": start, "to_date": end}
        payload: Any = None
        transport_errors: list[tuple[str, int | None]] = []
        for endpoint in (self.endpoint, self.alternate_endpoint):
            try:
                response = self.client.get(endpoint, params=params)
                response.raise_for_status()
                payload = _validate_json_response(response, "NSE")
                break
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                transport_errors.append((f"HTTP {status} from NSE", status))
                continue
            except httpx.HTTPError as exc:
                transport_errors.append((str(exc), None))
                continue
            except ExchangeError as exc:
                transport_errors.append((str(exc), None))
                continue
        if payload is None:
            errors = list(dict.fromkeys(error for error, _ in transport_errors))
            statuses = [status for _, status in transport_errors if status is not None]
            blocked = bool(statuses) and all(status == 403 for status in statuses)
            reason = "; ".join(errors) or "no valid response"
            self.status = "BLOCKED" if blocked else "UNAVAILABLE"
            raise ExchangeError(
                f"NSE announcements unavailable: {reason}",
                status="BLOCKED" if blocked else "UNAVAILABLE",
                http_status=statuses[-1] if statuses else None,
            )
        if isinstance(payload, dict):
            payload = (
                _field(payload, "data", "items", "announcements", "records", "rows")
            )
        if not isinstance(payload, list):
            self.status = "UNAVAILABLE"
            raise ExchangeError("NSE returned an unexpected response structure")
        self.raw_count = len(payload)
        records: list[dict[str, Any]] = []
        errors: list[str] = []
        for item in payload:
            self.records_seen += 1
            if not isinstance(item, dict):
                errors.append("NSE returned a non-object announcement record")
                self.records_rejected += 1
                continue
            symbol = clean_text(_field(item, "symbol", "SYMBOL", "scrip_cd", "SCRIP_CD")).upper()
            company = symbols.get(symbol)
            if company is None:
                self.records_skipped += 1
                continue
            try:
                record = _canonical("NSE", item, company)
                records.append(record)
                if record["attachment_status"] == "rejected":
                    self.attachments_rejected += 1
            except ExchangeError as exc:
                errors.append(f"{symbol}: {exc}")
                self.records_rejected += 1
        if self.attachments_rejected:
            errors.append(
                f"{self.attachments_rejected} attachment URL(s) rejected by the official-host allowlist"
            )
        self.last_error = "; ".join(errors) if errors else None
        self.normalized_count = len(records)
        if errors:
            self.status = "PARTIAL" if records else "UNAVAILABLE"
        elif self.raw_count and not records:
            self.status = "PARTIAL"
            self.last_error = "NSE response contained no announcements matching configured symbols"
        else:
            self.status = "SUCCESS"
        logger.info(
            "NSE announcements: raw=%d seen=%d normalized=%d skipped=%d "
            "rejected=%d attachments_rejected=%d",
            self.raw_count,
            self.records_seen,
            self.normalized_count,
            self.records_skipped,
            self.records_rejected,
            self.attachments_rejected,
        )
        return records

    def close(self) -> None:
        if self._owns_client:
            self.client.close()


class BSEAdapter:
    endpoint = "https://api.bseindia.com/BseIndiaAPI/api/AnnGetData/w"

    def __init__(self, client: httpx.Client | None = None) -> None:
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(20.0, connect=8.0),
            follow_redirects=True,
            trust_env=False,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://www.bseindia.com/",
            },
        )
        self._owns_client = client is None
        self.last_error: str | None = None
        self.raw_count = 0
        self.records_seen = 0
        self.normalized_count = 0
        self.records_skipped = 0
        self.records_rejected = 0
        self.attachments_rejected = 0
        self.status = "SUCCESS"

    def fetch(self, companies: list[Any], lookback_days: int = 7) -> list[dict[str, Any]]:
        self.last_error = None
        self.raw_count = 0
        self.records_seen = 0
        self.normalized_count = 0
        self.records_skipped = 0
        self.records_rejected = 0
        self.attachments_rejected = 0
        self.status = "SUCCESS"
        cooldown = _bse_cooldown_remaining()
        if cooldown:
            message = (
                "HTTP 403 from BSE; access remains restricted. "
                f"Retry suppressed for approximately {cooldown} seconds."
            )
            self.last_error = message
            self.status = "BLOCKED"
            raise ExchangeError(message, status="BLOCKED", http_status=403)
        start = (date.today() - timedelta(days=lookback_days)).strftime("%d/%m/%Y")
        end = date.today().strftime("%d/%m/%Y")
        records: list[dict[str, Any]] = []
        errors: list[str] = []
        for company in companies:
            try:
                response = self.client.get(
                    self.endpoint,
                    params={
                        "strCat": "-1",
                        "strPrevDate": start,
                        "strScrip": company.bse_scrip_code,
                        "strSearch": "P",
                        "strToDate": end,
                        "strType": "C",
                    },
                )
                response.raise_for_status()
                payload = _validate_json_response(response, "BSE")
                _record_bse_success()
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                reason = (
                    "HTTP 403 Forbidden - BSE access is restricted"
                    if status == 403
                    else f"HTTP {status} from BSE"
                )
                errors.append(f"{company.bse_scrip_code}: {reason}")
                if status == 403:
                    _record_bse_forbidden()
                    self.last_error = "; ".join(errors)
                    self.status = "BLOCKED"
                    if records:
                        break
                    raise ExchangeError(
                        f"BSE announcements blocked: {self.last_error}",
                        status="BLOCKED",
                        http_status=status,
                    ) from exc
                continue
            except (httpx.HTTPError, ExchangeError) as exc:
                errors.append(f"{company.bse_scrip_code}: {exc}")
                continue
            if isinstance(payload, dict):
                payload = (
                    payload.get("Table")
                    or payload.get("Data")
                    or payload.get("data")
                    or payload.get("Result")
                )
            if not isinstance(payload, list):
                errors.append(f"{company.bse_scrip_code}: unexpected response format")
                continue
            self.raw_count += len(payload)
            for item in payload:
                self.records_seen += 1
                if isinstance(item, dict):
                    try:
                        record = _canonical("BSE", item, company)
                        records.append(record)
                        if record["attachment_status"] == "rejected":
                            self.attachments_rejected += 1
                    except ExchangeError as exc:
                        errors.append(f"{company.bse_scrip_code}: {exc}")
                        self.records_rejected += 1
                else:
                    self.records_rejected += 1
        if self.attachments_rejected:
            errors.append(
                f"{self.attachments_rejected} attachment URL(s) rejected by the official-host allowlist"
            )
        self.normalized_count = len(records)
        if errors:
            self.last_error = "; ".join(errors)
            if not records:
                self.status = "UNAVAILABLE"
                raise ExchangeError(f"BSE announcements unavailable: {self.last_error}")
            if self.status != "BLOCKED":
                self.status = "PARTIAL"
        logger.info(
            "BSE announcements: raw=%d seen=%d normalized=%d rejected=%d "
            "attachments_rejected=%d",
            self.raw_count,
            self.records_seen,
            self.normalized_count,
            self.records_rejected,
            self.attachments_rejected,
        )
        return records

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

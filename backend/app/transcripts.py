import asyncio
import ipaddress
import re
import socket
from pathlib import Path
from urllib.parse import urljoin, urlparse

import pymupdf
import httpx

from .config import settings


class TranscriptError(RuntimeError):
    pass


def _validate_document_destination(url: str) -> str:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        allowed_hosts = settings.nse_document_hosts | settings.bse_document_hosts
        if parsed.scheme.lower() != "https":
            raise TranscriptError("Exchange PDF URL must use HTTPS")
        if not host or host not in allowed_hosts:
            raise TranscriptError("Refusing to download a PDF from a non-allowlisted host")
        if parsed.username is not None or parsed.password is not None:
            raise TranscriptError("Exchange PDF URL must not contain credentials")
        if parsed.port not in (None, 443):
            raise TranscriptError("Exchange PDF URL uses an unapproved port")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise TranscriptError("Exchange PDF URL cannot target an IP address")
        addresses = socket.getaddrinfo(
            host, parsed.port or 443, type=socket.SOCK_STREAM
        )
        if not addresses:
            raise TranscriptError("Exchange PDF hostname did not resolve")
        for address in addresses:
            ip = ipaddress.ip_address(address[4][0].split("%", 1)[0])
            if not ip.is_global:
                raise TranscriptError(
                    "Exchange PDF hostname resolved to a non-public network address"
                )
        return host
    except TranscriptError:
        raise
    except (OSError, ValueError) as exc:
        raise TranscriptError("Could not safely validate the exchange PDF hostname") from exc


def download_pdf(
    url: str, destination: Path, client: httpx.Client | None = None
) -> Path:
    owns_client = client is None
    if client is None:
        client = httpx.Client(
            timeout=httpx.Timeout(45.0, connect=10.0),
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": "Mozilla/5.0"},
        )
    current_url = url
    try:
        for redirect_count in range(6):
            host = _validate_document_destination(current_url)
            with client.stream(
                "GET", current_url, follow_redirects=False,
                headers={"Referer": f"https://{host}/"},
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise TranscriptError("Exchange PDF redirect omitted its destination")
                    if redirect_count == 5:
                        raise TranscriptError("Exchange PDF exceeded the redirect limit")
                    current_url = urljoin(current_url, location)
                    continue
                response.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > settings.max_pdf_bytes:
                        raise TranscriptError("PDF exceeds the configured maximum download size")
                    chunks.append(chunk)
                content = b"".join(chunks)
                break
        else:
            raise TranscriptError("Exchange PDF exceeded the redirect limit")
    except httpx.HTTPError as exc:
        raise TranscriptError(f"PDF download failed: {exc}") from exc
    finally:
        if owns_client:
            client.close()
    if not content.startswith(b"%PDF-"):
        raise TranscriptError("Exchange attachment did not contain a valid PDF")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(content)
    return destination


def extract_pdf_pages(path: Path) -> list[dict[str, str | int]]:
    try:
        document = pymupdf.open(path)
    except (pymupdf.FileDataError, OSError) as exc:
        raise TranscriptError(f"Could not open downloaded PDF: {exc}") from exc
    pages: list[dict[str, str | int]] = []
    with document:
        for page_number, page in enumerate(document, start=1):
            try:
                text = page.get_text("text", sort=True)
            except (ValueError, RuntimeError) as exc:
                raise TranscriptError(f"Could not extract text from PDF page {page_number}: {exc}") from exc
            text = text.replace("\u00ad", "")
            text = re.sub(r"(?<=\w)-\s*\n\s*(?=\w)", "", text)
            text = re.sub(r"[ \t]+\n", "\n", text)
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            pages.append({"page": page_number, "text": text})
    if not pages:
        raise TranscriptError("PDF contains no pages")
    if not any(str(page["text"]).strip() for page in pages):
        raise TranscriptError(
            "PDF contains no extractable text; OCR is not configured, so no transcript was fabricated"
        )
    return pages


async def extract_pdf_pages_async(path: Path) -> list[dict[str, str | int]]:
    return await asyncio.to_thread(extract_pdf_pages, path)


def verify_page_evidence(pages: list[dict], page_number: int, quote: str) -> bool:
    if page_number < 1 or page_number > len(pages):
        return False
    source = str(pages[page_number - 1].get("text", ""))
    return bool(quote.strip()) and quote.strip() in source

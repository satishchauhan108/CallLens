import json

import httpx
import pymupdf
import pytest

from backend.app.summarizer import CHUNK_CHARS, chunk_pages
from backend.app.transcripts import (
    TranscriptError,
    download_pdf,
    extract_pdf_pages,
    verify_page_evidence,
)


def test_pdf_extraction_preserves_page_references_and_source_text(tmp_path):
    pdf_path = tmp_path / "earnings.pdf"
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "Revenue was INR 100 crore for Q4.")
    document.save(pdf_path)
    document.close()

    pages = extract_pdf_pages(pdf_path)

    assert len(pages) == 1
    assert pages[0]["page"] == 1
    assert "Revenue was INR 100 crore for Q4." in pages[0]["text"]
    assert verify_page_evidence(pages, 1, "Revenue was INR 100 crore for Q4.")
    assert not verify_page_evidence(pages, 2, "Revenue was INR 100 crore for Q4.")
    assert not verify_page_evidence(pages, 1, "Revenue was INR 200 crore for Q4.")


def test_scanned_or_empty_pdf_is_not_misrepresented_as_extracted_text(tmp_path):
    pdf_path = tmp_path / "empty.pdf"
    document = pymupdf.open()
    document.new_page()
    document.save(pdf_path)
    document.close()

    with pytest.raises(TranscriptError, match="no extractable text"):
        extract_pdf_pages(pdf_path)


def test_long_document_chunks_retain_page_numbers_and_overlap():
    pages = [
        {"page": 1, "text": "a" * (CHUNK_CHARS - 500)},
        {"page": 2, "text": "b" * 1500},
        {"page": 3, "text": "c" * 300},
    ]

    chunks = chunk_pages(pages)

    assert len(chunks) >= 2
    assert all("page" in page and "text" in page for chunk in chunks for page in chunk)
    assert {page["page"] for chunk in chunks for page in chunk} == {1, 2, 3}


def test_pdf_redirect_to_untrusted_host_is_rejected_before_request(tmp_path, monkeypatch):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302, headers={"location": "https://untrusted.example/document.pdf"}
        )

    def public_dns(*args, **kwargs):
        assert args[:2] == ("nsearchives.nseindia.in", 443)
        assert kwargs.get("type")
        return [
            (
                2,
                1,
                6,
                "",
                ("93.184.216.34", 443),
            )
        ]

    monkeypatch.setattr("backend.app.transcripts.socket.getaddrinfo", public_dns)
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)

    with pytest.raises(TranscriptError, match="non-allowlisted host"):
        download_pdf(
            "https://nsearchives.nseindia.in/document.pdf",
            tmp_path / "unsafe.pdf",
            client=client,
        )

    assert len(requests) == 1
    assert requests[0].url.host == "nsearchives.nseindia.in"
    assert not (tmp_path / "unsafe.pdf").exists()
    client.close()


def test_pdf_downloader_rejects_private_dns_destination_before_request(tmp_path, monkeypatch):
    def private_dns(*args, **kwargs):
        assert args[:2] == ("nsearchives.nseindia.in", 443)
        assert kwargs.get("type")
        return [(2, 1, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr("backend.app.transcripts.socket.getaddrinfo", private_dns)
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: pytest.fail("Private destinations must be rejected before HTTP")
        )
    )

    with pytest.raises(TranscriptError, match="non-public network"):
        download_pdf(
            "https://nsearchives.nseindia.in/document.pdf",
            tmp_path / "private.pdf",
            client=client,
        )
    client.close()


def test_summary_schema_keeps_evidence_and_values_structured():
    from backend.app.schemas import SummaryOutput

    summary = SummaryOutput.model_validate(
        {
            "executive_summary": [
                {"claim": "Revenue increased.", "evidence": {"page": 1, "quote": "Revenue was INR 100 crore for Q4."}}
            ],
            "financial_metrics": [
                {
                    "name": "Revenue",
                    "value": "INR 100 crore",
                    "period": "Q4",
                    "unit": "INR crore",
                    "evidence": {"page": 1, "quote": "Revenue was INR 100 crore for Q4."},
                }
            ],
            "key_points": [],
            "analyst_qa": [],
            "risks_and_caveats": [],
        }
    )

    assert summary.financial_metrics[0].evidence.page == 1
    assert json.loads(summary.model_dump_json())["financial_metrics"][0]["value"] == "INR 100 crore"

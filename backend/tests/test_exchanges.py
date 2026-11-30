from types import SimpleNamespace

import httpx
import pytest

from backend.app.exchanges import (
    BSEAdapter,
    ExchangeError,
    NSEAdapter,
    _canonical,
    transcript_is_candidate,
)


@pytest.fixture(autouse=True)
def reset_bse_cooldown(monkeypatch):
    import backend.app.exchanges as exchanges

    monkeypatch.setattr(exchanges, "_bse_403_count", 0)
    monkeypatch.setattr(exchanges, "_bse_cooldown_until", 0.0)


def company(company_id: int = 1, symbol: str = "TCS", code: str = "532540"):
    return SimpleNamespace(id=company_id, nse_symbol=symbol, bse_scrip_code=code)


def test_transcript_classification_requires_transcript_and_earnings_context():
    assert transcript_is_candidate("Transcript of Q4 earnings call")
    assert transcript_is_candidate("Investor conference call transcript")
    assert not transcript_is_candidate("Quarterly financial results")
    assert not transcript_is_candidate("Transcript of quarterly financial results")
    assert not transcript_is_candidate("Transcript of earnings conference")
    assert not transcript_is_candidate("Transcript of annual earnings presentation")
    assert not transcript_is_candidate("Transcript of investor presentation")
    assert not transcript_is_candidate("Transcript of Q4 earnings call audio")
    assert not transcript_is_candidate("Transcript of a routine board meeting")


def test_nse_adapter_maps_only_configured_symbols():
    payload = [
        {
            "symbol": "TCS",
            "seq_id": "NSE-abc-1",
            "desc": "Updates",
            "sm_name": "Tata Consultancy Services Limited",
            "attchmntText": "Transcript of Q4 earnings conference call",
            "an_dt": "29-May-2026 18:30:00",
            "attchmntFile": "https://nsearchives.nseindia.in/corporate/attachments/transcript.pdf",
            "attFileSize": "12345",
            "sm_isin": "INE467B01029",
        },
        {"symbol": "OTHER", "seq_id": "ignore", "desc": "Ignored"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.nseindia.com" and request.url.path == "/":
            return httpx.Response(200, text="home")
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = NSEAdapter(client=client)
    records = adapter.fetch([company()])

    assert len(records) == 1
    assert records[0]["exchange"] == "NSE"
    assert records[0]["source_id"] == "NSE-abc-1"
    assert records[0]["title"] == "Transcript of Q4 earnings conference call"
    assert records[0]["category"] == "Updates"
    assert records[0]["transcript_candidate"] is True
    assert records[0]["source_url"] == "https://nsearchives.nseindia.in/corporate/attachments/transcript.pdf"
    assert records[0]["attachment_status"] == "available"
    assert adapter.raw_count == 2
    assert adapter.records_seen == 2
    assert adapter.normalized_count == 1
    assert adapter.records_skipped == 1
    client.close()


def test_bse_adapter_uses_company_scrip_and_normalizes_records():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=[
                {
                    "NEWSID": "BSE-42",
                    "NEWSSUB": "Transcript of quarterly earnings call",
                    "CATEGORYNAME": "Company Update",
                    "NEWS_DT": "29/05/2026 18:30:00",
                    "ATTACHMENTNAME": "https://www.bseindia.com/xml-data/corpfiling/AttachLive/transcript.pdf",
                }
            ],
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BSEAdapter(client=client)
    records = adapter.fetch([company()])

    assert len(records) == 1
    assert records[0]["source_id"] == "BSE-42"
    assert records[0]["transcript_candidate"] is True
    assert requests[0].url.params["strScrip"] == "532540"
    client.close()


def test_exchange_adapter_surfaces_forbidden_source_response():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BSEAdapter(client=client)

    with pytest.raises(ExchangeError, match="BSE announcements blocked"):
        adapter.fetch([company()])
    assert adapter.last_error is not None
    assert "403" in adapter.last_error
    assert "restricted" in adapter.last_error
    client.close()


def test_nse_adapter_surfaces_forbidden_as_stable_error():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = NSEAdapter(client=client)

    with pytest.raises(ExchangeError, match="HTTP 403 from NSE"):
        adapter.fetch([company()])
    client.close()


def test_nse_adapter_retries_alternate_host_and_parses_wrapped_records():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "nseindia.in" and request.url.path != "/":
            return httpx.Response(403, text="Forbidden")
        if request.url.host == "www.nseindia.com" and request.url.path == "/api/corporate-announcements":
            return httpx.Response(
                200,
                json={
                    "records": [
                        {
                            "SYMBOL": "TCS",
                            "SEQ_ID": "NSE-wrapped-1",
                            "HEADLINE": "Transcript of Q4 earnings conference",
                            "BROADCASTDATETIME": "29-May-2026 18:30:00",
                            "ATTACHMENTNAME": "/corporate/attachments/transcript.pdf",
                        }
                    ]
                },
            )
        return httpx.Response(200, text="home")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = NSEAdapter(client=client)
    records = adapter.fetch([company()])

    assert len(records) == 1
    assert records[0]["source_id"] == "NSE-wrapped-1"
    assert records[0]["source_url"].startswith("https://nsearchives.nseindia.in/")
    assert any(request.url.host == "www.nseindia.com" for request in requests)
    client.close()


def test_nse_empty_json_response_is_successful_empty_sync():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, text="home")
        return httpx.Response(200, json=[])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = NSEAdapter(client=client)
    assert adapter.fetch([company()]) == []
    assert adapter.status == "SUCCESS"
    assert adapter.raw_count == 0
    assert adapter.normalized_count == 0
    client.close()


def test_bse_cooldown_stops_repeated_scrip_requests(monkeypatch):
    import backend.app.exchanges as exchanges

    monkeypatch.setattr(exchanges, "_bse_403_count", 0)
    monkeypatch.setattr(exchanges, "_bse_cooldown_until", 0.0)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(403, text="Forbidden")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BSEAdapter(client=client)
    companies = [company(1, "TCS", "532540"), company(2, "INFY", "500209")]

    with pytest.raises(ExchangeError, match="HTTP 403"):
        adapter.fetch(companies)
    assert len(requests) == 1

    with pytest.raises(ExchangeError, match="HTTP 403"):
        adapter.fetch(companies)
    assert len(requests) == 2

    with pytest.raises(ExchangeError, match="Retry suppressed"):
        adapter.fetch(companies)
    assert len(requests) == 2
    client.close()


def test_nse_rejects_http_200_non_json_response():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, text="home")
        return httpx.Response(200, text="<html>Access denied</html>", headers={"content-type": "text/html"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = NSEAdapter(client=client)
    with pytest.raises(ExchangeError, match="non-JSON content type"):
        adapter.fetch([company()])
    assert adapter.status == "UNAVAILABLE"
    client.close()


def test_nse_rejects_json_with_unexpected_structure():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, text="home")
        return httpx.Response(200, json={"message": "no announcements"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = NSEAdapter(client=client)
    with pytest.raises(ExchangeError, match="unexpected response structure"):
        adapter.fetch([company()])
    assert adapter.status == "UNAVAILABLE"
    client.close()


def test_nse_preserves_announcement_metadata_when_attachment_is_rejected():
    payload = [
        {
            "symbol": "TCS",
            "seq_id": "NSE-valid",
            "desc": "Transcript of Q4 earnings call",
            "attchmntFile": "https://attacker.example/transcript.pdf",
        },
        {
            "symbol": "TCS",
            "seq_id": "NSE-valid-2",
            "desc": "Quarterly financial results",
            "attchmntFile": "",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.nseindia.com" and request.url.path == "/":
            return httpx.Response(200, text="home")
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = NSEAdapter(client=client)
    records = adapter.fetch([company()])

    assert len(records) == 2
    rejected_attachment, missing_attachment = records
    assert rejected_attachment["source_id"] == "NSE-valid"
    assert rejected_attachment["title"] == "Transcript of Q4 earnings call"
    assert rejected_attachment["source_url"] == ""
    assert rejected_attachment["attachment_status"] == "rejected"
    assert "allowlist" in rejected_attachment["attachment_error"]
    assert missing_attachment["source_id"] == "NSE-valid-2"
    assert missing_attachment["attachment_status"] == "missing"
    assert adapter.raw_count == adapter.records_seen == 2
    assert adapter.normalized_count == 2
    assert adapter.records_rejected == 0
    assert adapter.attachments_rejected == 1
    assert adapter.status == "PARTIAL"
    assert "rejected" in (adapter.last_error or "")
    client.close()


def test_bse_adapter_accepts_common_wrapped_payload():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Table": [
                    {
                        "NEWSID": "BSE-wrapped-1",
                        "NEWSSUB": "Transcript of earnings conference",
                        "NEWS_DT": "29/05/2026 18:30:00",
                        "ATTACHMENTNAME": "transcript.pdf",
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BSEAdapter(client=client)
    records = adapter.fetch([company()])

    assert len(records) == 1
    assert records[0]["source_id"] == "BSE-wrapped-1"
    assert records[0]["source_url"].startswith("https://www.bseindia.com/")
    client.close()


def test_exchange_attachment_cannot_be_an_arbitrary_host():
    record = _canonical(
        "NSE",
        {
            "symbol": "TCS",
            "seq_id": "NSE-1",
            "attchmntText": "Transcript of earnings call",
            "desc": "Updates",
            "attchmntFile": "https://attacker.example/file.pdf",
        },
        company(),
    )
    assert record["title"] == "Transcript of earnings call"
    assert record["source_url"] == ""
    assert record["attachment_status"] == "rejected"
    assert record["attachment_error"]


def test_nse_missing_attachment_does_not_discard_announcement_metadata():
    record = _canonical(
        "NSE",
        {
            "symbol": "TCS",
            "seq_id": "NSE-no-attachment",
            "attchmntText": "Quarterly financial results",
            "desc": "Financial Results",
        },
        company(),
    )
    assert record["title"] == "Quarterly financial results"
    assert record["category"] == "Financial Results"
    assert record["source_url"] == ""
    assert record["attachment_status"] == "missing"
    assert not record["transcript_candidate"]


@pytest.mark.parametrize(
    "url",
    [
        "http://nsearchives.nseindia.in/file.pdf",
        "https://127.0.0.1/file.pdf",
        "https://localhost/file.pdf",
    ],
)
def test_nse_rejects_non_https_and_local_or_ip_attachments(url):
    record = _canonical(
        "NSE",
        {
            "symbol": "TCS",
            "seq_id": "NSE-unsafe",
            "attchmntText": "Quarterly financial results",
            "desc": "Updates",
            "attchmntFile": url,
        },
        company(),
    )
    assert record["attachment_status"] == "rejected"
    assert record["source_url"] == ""


def test_nse_rejects_malformed_json_response():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, text="home")
        return httpx.Response(
            200,
            content=b'{"records":',
            headers={"content-type": "application/json"},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = NSEAdapter(client=client)
    with pytest.raises(ExchangeError, match="invalid JSON"):
        adapter.fetch([company()])
    assert adapter.status == "UNAVAILABLE"
    client.close()

# CallLens

CallLens monitors corporate announcements from configured NSE and BSE sources, identifies likely earnings-call transcript disclosures, extracts text from attached PDFs, and (when configured) uses Gemini to produce a structured, evidence-cited summary.

**No exchange announcements or transcript fixtures are bundled.** The eight rows in the initial watchlist are configuration only. Dashboard data is populated only from exchange responses stored in SQLite. An unavailable feed, missing PDF, scanned PDF, missing Gemini key, invalid model response, or unsupported announcement is shown as a failure/incomplete state rather than as successful fabricated output.

## Requirements

- Python 3.11+ (3.12 recommended)
- Node.js 20.19+ and npm
- Network access to exchange endpoints for live monitoring
- A Google Gemini API key for summaries (`GEMINI_API_KEY`)

## Setup

From the project root in PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r backend\requirements.txt
npm install
Copy-Item .env.example .env
```

Set `GEMINI_API_KEY` in `.env` to enable summaries. Do not commit the `.env` file. `DATABASE_URL` defaults to a SQLite file at `data\calllens.db`; the database and folders are initialized on first start. The startup watchlist contains Reliance, TCS, Infosys, HDFC Bank, ICICI Bank, Wipro, Tata Motors, and Bharti Airtel, with their NSE symbols and BSE scrip codes.

## Run

With the virtual environment active and dependencies installed, start both services from the project root:

```powershell
npm run dev
```

- Dashboard: <http://127.0.0.1:5173>
- API health: <http://127.0.0.1:8000/api/health>
- OpenAPI docs: <http://127.0.0.1:8000/docs>
- WebSocket: `ws://127.0.0.1:8000/ws/events`

The backend performs an initial source check at startup by default (`MONITOR_ON_STARTUP=true`), then repeats at the configured interval. Use **Run exchange check** to request a manual check. The dashboard renders per-exchange errors and live events. Keep the terminal open while using the app.

For a frontend production bundle run `npm run build`. The backend serves `frontend\dist` at `/` when that directory exists. A production deployment should still put TLS, process supervision, secrets management, database backups, rate limits, and outbound network policy around the service.

## Data flow and safeguards

1. **Exchange adapters:** NSE's corporate-announcements JSON endpoint and BSE's announcement API are queried for configured issuers. Adapters normalize fields and preserve the original source response. Source status and error are persisted per exchange poll.
2. **Duplicate detection and ingestion counts:** an exchange/source identifier is unique in SQLite; a stable content hash is used only if the upstream item has no recognized ID. Sync history distinguishes raw records received, records examined, normalized records, newly added records, skipped/rejected records, and rejected attachments.
   NSE and BSE are polled independently. HTTP 403 responses are recorded as `blocked`, other transport/format failures as `unavailable`, and partial normalization warnings as `partial`. An invalid attachment or malformed record does not discard otherwise valid announcement metadata. NSE HTTP 200 responses are accepted only after JSON content-type and payload-structure validation. `NSE_DOCUMENT_HOSTS` and `BSE_DOCUMENT_HOSTS` are exact-host allowlists; the default NSE archive host is `nsearchives.nseindia.in`, observed in the official NSE response.
3. **Transcript classification:** deliberately conservative: announcement text must explicitly say “transcript” and include earnings/results/analyst/investor/conference context. It is a candidate label, not a claim that the attachment is a transcript.
4. **PDF handling:** attachments are downloaded only from exact configured NSE/BSE document hosts. HTTPS, public DNS destinations, and every redirect target are checked before requests; IP/local/private targets and untrusted hosts are rejected. Downloads also have a 50 MiB default size cap and PDF signature validation. PyMuPDF extracts each page separately. Image-only PDFs are marked unextractable; OCR is not silently claimed.
5. **Gemini summaries:** long source text is chunked with page labels and overlap. Structured output is validated against Pydantic models. Every summary claim, key point, risk, metric, and analyst Q&A must cite a page and an exact quote present on that page or the summary is rejected. Gemini is optional; extracted transcript text is retained if its API key is absent or the call fails.
6. **Persistence and events:** company configuration, announcements, sync runs, extracted pages, processing states, and summaries are stored in SQLite. REST endpoints expose the records. WebSocket events cover connection, monitoring, discovery, and transcript processing.
   Startup applies additive SQLite columns for attachment review and detailed sync accounting, preserving existing records.

### API routes

| Route | Purpose |
| --- | --- |
| `GET /api/health` | Database and configuration status |
| `GET /api/companies` | Configured watchlist |
| `GET /api/announcements` | Persisted exchange disclosures |
| `GET /api/sync-runs` | Latest NSE/BSE poll outcomes |
| `POST /api/monitoring/run` | Queue a poll of both exchanges |
| `POST /api/announcements/{id}/process` | Queue a transcript-candidate attachment |
| `GET /api/transcripts` | Processing results and validated summaries |
| `GET /api/transcripts/{id}/pages` | Extracted text, preserving page numbers |
| `WS /ws/events` | Real-time application events |

## Tests

```powershell
python -m pytest backend\tests -q
npm run build
```

Tests use isolated HTTP mock transports and a generated local PDF. They validate NSE response normalization, conservative classification, exact-host and redirect restrictions, duplicate suppression and ingestion counters, processing retries/idempotency, page extraction, chunk boundaries, schema shape, health/initialization, and the WebSocket handshake. They do **not** substitute for live exchange, PDF-host, or Gemini integration tests.

## Demonstration runbook

1. Start the app and show the eight configured issuers. Explain that this list is configuration and the feed starts empty.
2. Click **Run exchange check**. Show each exchange's actual returned count or the persisted source-specific error; do not describe an HTTP error as a successful integration.
3. If an actual returned disclosure explicitly identifies an earnings-call transcript, open its exchange link and show the announcement record, exchange, timestamp, and candidate rationale. A candidate still requires attachment verification.
4. Process only a real transcript candidate. Show PDF download status, page count, extracted page text, and the linked source PDF.
5. With a valid Gemini key and reachable service, show the validated summary and source quotations/page numbers alongside financial metrics and analyst Q&A. A missing key/service, empty PDF, or invalid citation is an honest incomplete run.
6. Keep the live activity panel visible while monitoring/processing to demonstrate WebSocket events. Re-run the same feed check to show duplicate suppression.
7. Open `/docs` and `/api/health` to show the service and storage layer independently of the React client.

If exchange endpoints reject the machine, no suitable transcript disclosure is returned, or Gemini cannot be reached, record that as an external dependency limitation. Do not use mock payloads or generated sample summaries in a live demonstration.

## Engineering interview topics

- Why SQLite is an intentionally small local-demo persistence choice, and what would change for PostgreSQL, migrations, multi-worker concurrency, and retention.
- How exchange-specific response parsing and explicit source poll outcomes keep “no data”, “blocked”, and “successfully empty” distinct.
- Why candidate classification is conservative and why candidates still require a human/source check.
- How page-preserving extraction and exact-quote validation reduce (but cannot eliminate) LLM hallucination risk.
- Why OCR, retries/backoff, rate limiting, observability, durable job queues, and distributed locking are production follow-ups rather than silently simulated features.
- How unique exchange/source IDs make repeat ingestion idempotent and why the real exchange schemas still need ongoing contract monitoring.
- Why the application does not equate transport/API availability with accuracy, completeness, or investment suitability.

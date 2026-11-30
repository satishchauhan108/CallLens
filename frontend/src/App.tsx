import { Activity, ArrowUpRight, Building2, CircleAlert, FileText, Radio, RefreshCw, Wifi } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "./api";
import type { Announcement, Company, LiveEvent, SyncRun, Transcript } from "./types";

type LoadState = "loading" | "ready" | "error";

function formatTime(value: string | null | undefined): string {
  if (!value) return "Not available";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" });
}

function sourceStatusLabel(run: SyncRun | undefined): string {
  if (!run) return "NOT CHECKED";
  if (run.status === "success") return "SYNCHRONIZED";
  if (run.status === "partial") return "PARTIAL";
  if (run.status === "blocked") return "BLOCKED";
  if (run.status === "unavailable") return "UNAVAILABLE";
  if (run.status === "failed") return "CONNECTION FAILED";
  return run.status.toUpperCase();
}

function sourceDetail(run: SyncRun | undefined): string {
  if (!run) return "Waiting for the first synchronization";
  const received = run.records_received ?? run.records_seen;
  const normalized = run.records_normalized ?? run.records_added;
  const quality = run.records_skipped !== undefined
    ? ` · ${run.records_skipped} skipped · ${run.records_rejected ?? 0} invalid · ${run.attachments_rejected ?? 0} unsafe attachments`
    : "";
  return `${received} raw · ${normalized} normalized · ${run.records_added} added${quality} · ${formatTime(run.completed_at || run.started_at)}`;
}

function App() {
  const [companies, setCompanies] = useState<Company[]>([]);
  const [announcements, setAnnouncements] = useState<Announcement[]>([]);
  const [syncRuns, setSyncRuns] = useState<SyncRun[]>([]);
  const [transcripts, setTranscripts] = useState<Transcript[]>([]);
  const [state, setState] = useState<LoadState>("loading");
  const [apiError, setApiError] = useState("");
  const [geminiConfigured, setGeminiConfigured] = useState(false);
  const [monitorInterval, setMonitorInterval] = useState(30);
  const [connected, setConnected] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [notice, setNotice] = useState("");
  const [events, setEvents] = useState<LiveEvent[]>([]);
  const socketRef = useRef<WebSocket | null>(null);

  const loadData = useCallback(async (): Promise<boolean> => {
    setRefreshing(true);
    try {
      const [health, companyRows, announcementRows, runRows, transcriptRows] = await Promise.all([
        api.health(),
        api.companies(),
        api.announcements(),
        api.syncRuns(),
        api.transcripts(),
      ]);
      setCompanies(companyRows);
      setAnnouncements(announcementRows);
      setSyncRuns(runRows);
      setTranscripts(transcriptRows);
      setGeminiConfigured(health.gemini_configured);
      setMonitorInterval(health.monitor_interval_minutes);
      setApiError("");
      setState("ready");
      return true;
    } catch (error) {
      setApiError(error instanceof Error ? error.message : "Could not connect to CallLens API");
      setState("error");
      return false;
    } finally {
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    let retry: number | undefined;
    let attempts = 0;
    const initialLoad = async () => {
      const ready = await loadData();
      if (!active) return;
      attempts += 1;
      if (!ready && attempts < 5) {
        retry = window.setTimeout(() => void initialLoad(), 1000);
      }
    };
    void initialLoad();
    return () => {
      active = false;
      if (retry !== undefined) window.clearTimeout(retry);
    };
  }, [loadData]);

  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    let retryAttempt = 0;
    let closeRequested = false;
    const maxBackoff = 15000;
    const connect = () => {
      if (!active) return;
      const scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
      const socket = new WebSocket(`${scheme}//${window.location.host}/ws/events`);
      socketRef.current = socket;
      socket.onopen = () => {
        retryAttempt = 0;
        setConnected(true);
      };
      socket.onclose = () => {
        setConnected(false);
        if (active && !closeRequested) {
          retryAttempt += 1;
          const delay = Math.min(2500 * (2 ** Math.min(retryAttempt - 1, 3)), maxBackoff);
          timer = window.setTimeout(connect, delay);
        }
      };
      socket.onerror = () => socket.close();
      socket.onmessage = (message) => {
        try {
          const event = JSON.parse(message.data) as LiveEvent;
          setEvents((current) => [event, ...current].slice(0, 8));
          if (
            event.type === "monitor.completed"
            || event.type === "announcement.discovered"
            || event.type === "transcript.processing"
            || event.type === "transcript.completed"
            || event.type === "transcript.failed"
          ) {
            void loadData();
          }
        } catch {
          setNotice("Received an unreadable event from the live stream.");
        }
      };
    };
    connect();
    return () => {
      active = false;
      closeRequested = true;
      if (timer !== undefined) window.clearTimeout(timer);
      socketRef.current?.close();
    };
  }, [loadData]);

  const transcriptCandidates = useMemo(() => announcements.filter((item) => item.transcript_candidate), [announcements]);
  const latestByExchange = useMemo(() => {
    const map = new Map<string, SyncRun>();
    for (const run of syncRuns) if (!map.has(run.exchange)) map.set(run.exchange, run);
    return map;
  }, [syncRuns]);

  const runMonitor = async () => {
    setNotice("");
    try {
      await api.runMonitoring();
      setNotice("Exchange checks queued. Results will appear as sources respond.");
      window.setTimeout(() => void loadData(), 1800);
    } catch (error) {
      setNotice(error instanceof Error ? error.message : "Could not queue monitoring.");
    }
  };

  const process = async (item: Announcement) => {
    setNotice("");
    try {
      await api.processAnnouncement(item.id);
      setNotice(`Transcript processing queued for ${item.nse_symbol}.`);
    } catch (error) {
      setNotice(error instanceof Error ? error.message : "Could not queue transcript processing.");
    }
  };

  if (state === "loading") return <main className="loading-screen"><div className="brand-mark">C</div><p>Connecting to CallLens…</p></main>;
  if (state === "error") return (
    <main className="connection-error">
      <div className="brand-mark">C</div><h1>CallLens API is not reachable</h1>
      <p>{apiError}</p><p className="muted">Start the application with <code>npm run dev</code> from the project root.</p>
      <button className="primary-button" onClick={() => void loadData()}><RefreshCw size={16} /> Retry connection</button>
    </main>
  );

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand"><div className="brand-mark">C</div><div><strong>CallLens</strong><span>MARKET INTELLIGENCE</span></div></div>
        <div className="sidebar-label">WORKSPACE</div>
        <div className="nav-item active"><Activity size={17} /> Overview</div>
        <div className="sidebar-watchlist">
          <div className="sidebar-label">MONITORED COMPANIES <span>{companies.length}</span></div>
          {companies.map((company) => <div className="company-nav" key={company.id}><span className="ticker-dot" />{company.nse_symbol}<span>{company.enabled ? "ON" : "OFF"}</span></div>)}
        </div>
        <div className="sidebar-bottom">
          <div className="connection-pill"><span className={connected ? "status-dot live" : "status-dot"} />{connected ? "Live event stream" : "Reconnecting…"}</div>
          <div className="sidebar-footnote">Exchange disclosures only<br />No sample market data</div>
        </div>
      </aside>

      <main className="main-content">
        <header className="topbar">
          <div className="breadcrumb">Workspace <span>/</span> <b>Overview</b></div>
          <div className="topbar-right">
            <div className={`live-badge ${connected ? "connected" : ""}`}><span className="status-dot" />{connected ? "LIVE CONNECTION" : "CONNECTING"}</div>
            <button className="icon-button" aria-label="Refresh dashboard" onClick={() => void loadData()} disabled={refreshing}><RefreshCw size={16} className={refreshing ? "spin" : ""} /></button>
          </div>
        </header>

        <section className="page-heading">
          <div><div className="eyebrow">INDIA · NSE & BSE</div><h1>Earnings intelligence</h1><p>Track exchange disclosures, verify transcript evidence, and follow processing live.</p></div>
          <button className="primary-button" onClick={() => void runMonitor()} disabled={refreshing}><Radio size={16} /> Run exchange check</button>
        </section>
        {notice && <div className="notice" role="status">{notice}</div>}
        {!geminiConfigured && <div className="config-banner"><CircleAlert size={18} /><div><b>AI summaries are not configured.</b> Add a Gemini API key to <code>.env</code>. Exchange monitoring and transcript extraction can still run.</div></div>}

        <section className="metric-grid" aria-label="Platform overview">
          <MetricCard icon={<Building2 size={17} />} label="Monitored companies" value={companies.length.toString()} detail="Configured watchlist" />
          <MetricCard icon={<FileText size={17} />} label="Announcements loaded" value={announcements.length.toString()} detail="Latest 100 records returned by the API" />
          <MetricCard icon={<Activity size={17} />} label="Transcript candidates loaded" value={transcriptCandidates.length.toString()} detail="Classified within the latest 100 announcements" />
          <MetricCard icon={<Wifi size={17} />} label="Completed transcripts loaded" value={transcripts.filter((item) => item.status === "completed").length.toString()} detail="From the latest 50 transcript records" />
        </section>

        <section className="sources-panel panel">
          <div className="section-title"><div><h2>Exchange source status</h2><p>Source results are recorded per check; no data is shown as live until received.</p></div><span className="freshness">Auto-check every {monitorInterval} minutes</span></div>
          <div className="source-grid">
            {["NSE", "BSE"].map((exchange) => {
              const run = latestByExchange.get(exchange);
              return <div className="source-card" key={exchange}>
                <div className="source-logo">{exchange}</div>
                <div className="source-info"><b>{exchange} corporate announcements</b><span>{sourceDetail(run)}</span></div>
                <span className={`source-status ${run?.status === "success" ? "ok" : ["failed", "blocked", "unavailable"].includes(run?.status || "") ? "failed" : run?.status === "partial" ? "partial" : ""}`}>{sourceStatusLabel(run)}</span>
                {run?.error && <div className="source-error">{exchange === "BSE" && run.error.includes("403") ? "BSE access restricted: " : ""}{run.error}</div>}
              </div>;
            })}
          </div>
        </section>

        <div className="content-grid">
          <section className="panel announcements-panel">
            <div className="section-title"><div><h2>Recent announcements</h2><p>Latest 100 API records · duplicates suppressed by source ID</p></div><span className="count-badge">{announcements.length}</span></div>
            {announcements.length === 0 ? <EmptyState title="No announcements stored yet" text="Run an exchange check. Only records actually returned by NSE or BSE will appear here." /> :
              <div className="announcement-list">{announcements.slice(0, 20).map((item) => <article className="announcement-row" key={`${item.exchange}-${item.id}`}>
                <div className={`exchange-tag ${item.exchange.toLowerCase()}`}>{item.exchange}</div>
                <div className="announcement-body"><div className="announcement-title">{item.title}</div><div className="announcement-meta"><b>{item.nse_symbol}</b><span>·</span><span>{formatTime(item.published_at)}</span>{item.transcript_candidate && <span className="candidate-tag">TRANSCRIPT CANDIDATE</span>}{item.attachment_status && item.attachment_status !== "available" && <span className={`attachment-tag ${item.attachment_status}`} title={item.attachment_error || undefined}>{item.attachment_status === "rejected" ? "ATTACHMENT NEEDS REVIEW" : "NO ATTACHMENT"}</span>}</div></div>
                {item.transcript_candidate && (!item.attachment_status || item.attachment_status === "available") && (!item.transcript_status || ["failed", "extracted_ai_failed"].includes(item.transcript_status)) && <button className="text-button" onClick={() => void process(item)}>{item.transcript_status ? "Retry" : "Process"} <ArrowUpRight size={14} /></button>}
                {item.transcript_status && <span className={`status-label ${item.transcript_status}`}>{item.transcript_status.replaceAll("_", " ")}</span>}
                {item.source_url && <a className="source-link" href={item.source_url} target="_blank" rel="noreferrer" aria-label="Open exchange source"><ArrowUpRight size={16} /></a>}
              </article>)}</div>}
          </section>

          <section className="panel events-panel">
            <div className="section-title"><div><h2>Live activity</h2><p>WebSocket event stream</p></div><span className={`stream-indicator ${connected ? "active" : ""}`}><span />{connected ? "CONNECTED" : "OFFLINE"}</span></div>
            {events.length === 0 ? <EmptyState title="Waiting for events" text="Exchange discovery and transcript processing events appear here in real time." /> :
              <div className="event-list">{events.map((event, index) => <div className="event-row" key={`${event.occurred_at}-${index}`}><span className="event-dot" /><div><b>{event.type.replaceAll(".", " ")}</b><span>{String(event.data.title || event.data.symbol || event.data.exchange || event.data.message || "")}</span><time>{formatTime(event.occurred_at)}</time></div></div>)}</div>}
          </section>
        </div>

        <section className="panel transcripts-panel">
          <div className="section-title"><div><h2>Processed transcripts</h2><p>Latest 50 records · AI output includes page references and source quotes for key metrics and Q&A.</p></div><span className="count-badge">{transcripts.length}</span></div>
          {transcripts.length === 0 ? <EmptyState title="No transcript PDFs processed" text="A candidate must be discovered from an exchange feed before its attachment can be downloaded and extracted." /> :
            <div className="transcript-list">{transcripts.map((item) => <article className="transcript-card" key={item.id}>
              <div className="transcript-head"><div className="exchange-tag">{item.exchange}</div><div><b>{item.nse_symbol}</b><p>{item.title}</p></div><span className={`status-label ${item.status}`}>{item.status.replaceAll("_", " ")}</span></div>
              {item.status === "completed" && item.summary && <div className="summary-preview">
                <div className="evidence-list">{item.summary.executive_summary.map((claim, i) => <div key={`summary-${i}`}><b>{claim.claim}</b><span>p. {claim.evidence.page} · “{claim.evidence.quote}”</span></div>)}</div>
                <div className="summary-facts"><span>{item.page_count} pages extracted</span><span>{item.summary.financial_metrics.length} cited metrics</span><span>{item.summary.analyst_qa.length} Q&A</span></div>
                <div className="evidence-list">{item.summary.financial_metrics.slice(0, 3).map((metric, i) => <div key={`${metric.name}-${i}`}><b>{metric.name}: {metric.value}</b><span>p. {metric.evidence.page} · “{metric.evidence.quote}”</span></div>)}</div>
                {item.summary.analyst_qa.slice(0, 3).map((qa, i) => <div className="qa-item" key={`qa-${i}`}><b>Q: {qa.question}</b><p>A: {qa.answer}</p><span>p. {qa.evidence.page} · “{qa.evidence.quote}”</span></div>)}
                {item.summary.key_points.length > 0 && <div className="evidence-list">{item.summary.key_points.map((claim, i) => <div key={`point-${i}`}><b>{claim.claim}</b><span>p. {claim.evidence.page} · “{claim.evidence.quote}”</span></div>)}</div>}
              </div>}
              {item.error && <div className="transcript-error"><CircleAlert size={15} />{item.error}</div>}
              {item.source_url && <a href={item.source_url} target="_blank" rel="noreferrer" className="open-source">Open exchange source <ArrowUpRight size={14} /></a>}
            </article>)}</div>}
        </section>
        <footer>CallLens · Source-backed analysis, not investment advice · Exchange content remains linked to its origin.</footer>
      </main>
    </div>
  );
}

function MetricCard({ icon, label, value, detail }: { icon: React.ReactNode; label: string; value: string; detail: string }) {
  return <div className="metric-card"><div className="metric-icon">{icon}</div><div className="metric-label">{label}</div><div className="metric-value">{value}</div><div className="metric-detail">{detail}</div></div>;
}

function EmptyState({ title, text }: { title: string; text: string }) {
  return <div className="empty-state"><div className="empty-icon"><FileText size={19} /></div><b>{title}</b><p>{text}</p></div>;
}

export default App;

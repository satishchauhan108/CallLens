import type { Announcement, Company, SyncRun, Transcript } from "./types";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, init);
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const detail = typeof body?.detail === "string" ? body.detail : response.statusText;
    throw new Error(`${response.status}: ${detail}`);
  }
  return response.json() as Promise<T>;
}

export const api = {
  health: () => request<{ status: string; database: string; companies_configured: number; announcements_persisted: number; gemini_configured: boolean; monitor_interval_minutes: number }>("/api/health"),
  companies: () => request<Company[]>("/api/companies"),
  announcements: () => request<Announcement[]>("/api/announcements?limit=100"),
  syncRuns: () => request<SyncRun[]>("/api/sync-runs?limit=20"),
  transcripts: () => request<Transcript[]>("/api/transcripts?limit=50"),
  runMonitoring: () => request<{ status: string }>("/api/monitoring/run", { method: "POST" }),
  processAnnouncement: (id: number) =>
    request<{ status: string }>(`/api/announcements/${id}/process`, { method: "POST" }),
};

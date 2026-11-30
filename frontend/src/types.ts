export interface Company {
  id: number;
  name: string;
  nse_symbol: string;
  bse_scrip_code: string;
  enabled: boolean;
}

export interface Announcement {
  id: number;
  company_id: number;
  company_name: string;
  nse_symbol: string;
  exchange: string;
  source_id: string;
  title: string;
  category: string;
  published_at: string | null;
  source_url: string;
  attachment_status?: string;
  attachment_error?: string | null;
  transcript_candidate: boolean;
  first_seen_at: string;
  transcript_status: string | null;
}

export interface SyncRun {
  id: number;
  exchange: string;
  status: string;
  records_seen: number;
  records_added: number;
  records_received?: number;
  records_normalized?: number;
  records_skipped?: number;
  records_rejected?: number;
  attachments_rejected?: number;
  error: string | null;
  started_at: string;
  completed_at: string | null;
}

export interface Evidence {
  page: number;
  quote: string;
}

export interface FinancialMetric {
  name: string;
  value: string;
  period: string;
  unit: string;
  evidence: Evidence;
}

export interface AnalystQuestion {
  question: string;
  answer: string;
  analyst: string;
  evidence: Evidence;
}

export interface Summary {
  executive_summary: GroundedClaim[];
  financial_metrics: FinancialMetric[];
  key_points: GroundedClaim[];
  analyst_qa: AnalystQuestion[];
  risks_and_caveats: GroundedClaim[];
}

export interface GroundedClaim {
  claim: string;
  evidence: Evidence;
}

export interface Transcript {
  id: number;
  announcement_id: number;
  company_name: string;
  nse_symbol: string;
  exchange: string;
  title: string;
  source_url: string;
  pdf_path: string;
  status: string;
  error: string | null;
  page_count: number;
  summary: Summary | null;
  summary_markdown: string | null;
  processed_at: string | null;
}

export interface LiveEvent {
  type: string;
  occurred_at: string;
  data: Record<string, unknown>;
}

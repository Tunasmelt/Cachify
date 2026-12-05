// Mirrors the admin API models (docs/API.md, generated from the gateway's OpenAPI schema).

export type LogMode = "off" | "hash" | "full";
export type SemanticOutcome = "hit" | "miss" | "bypass" | "ineligible";

export interface RequestItem {
  id: string;
  created_at: string;
  tenant_hash: string;
  session_id: string | null;
  upstream: string;
  wire_format: string;
  cache_mode: string;
  model: string;
  stream: boolean;
  upstream_status: number | null;
  complete: boolean | null;
  truncated: boolean;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_write_tokens: number | null;
  cache_read_tokens: number | null;
  latency_ms: number;
  log_mode: LogMode | string;
  predecessor_id: string | null;
  lineage_source: string | null;
  divergence_index: number | null;
  divergence_kind: string | null;
  classification: string | null;
  diagnosis: string | null;
  semantic: SemanticOutcome | string | null;
  similarity: number | null;
  fingerprint: string | null;
  semantic_entry_id: string | null;
  saved_input_tokens: number | null;
  saved_output_tokens: number | null;
}

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

export interface SegmentItem {
  idx: number;
  kind: string;
  role: string | null;
  raw_hash: string;
  canon_hash: string;
  byte_len: number;
  has_breakpoint: boolean;
}

export interface BustItem {
  id: string;
  request_id: string;
  created_at: string;
  segment_idx: number | null;
  diagnosis: string;
  est_tokens_lost: number | null;
  diff_excerpt: string | null;
}

export interface BustListItem extends BustItem {
  tenant_hash: string;
  session_id: string | null;
  model: string;
  upstream: string;
  log_mode: LogMode | string;
}

export interface RequestDetail extends RequestItem {
  segments: SegmentItem[];
  busts: BustItem[];
}

export interface Metrics {
  requests: number;
  classes: Record<string, number>;
  provider_cache: {
    prompt_tokens: number;
    cache_read_tokens: number;
    cache_write_tokens: number;
    hit_ratio: number | null;
  };
  semantic_cache: {
    lookups: number;
    hits: number;
    misses: number;
    bypassed: number;
    ineligible: number;
    upstream_failed: number;
    hit_ratio: number | null;
    saved_input_tokens: number;
    saved_output_tokens: number;
  };
  busts: {
    count: number;
    est_tokens_lost: number;
    by_diagnosis: Record<string, number>;
  };
  savings: {
    provider_cache_usd: number;
    semantic_cache_usd: number;
    total_usd: number;
  } | null;
}

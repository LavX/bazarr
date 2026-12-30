import client from "./client";

export type SubtitleInventoryMediaType =
  | "episode"
  | "movie"
  | "sports"
  | "source";

export type SubtitleInventoryOrigin =
  | "provider_human"
  | "third_party_mt"
  | "legacy_subtitlecat"
  | "provider_ai"
  | "user_translated"
  | "user_generated"
  | "uploaded"
  | "extracted"
  | "embedded"
  | "unattributed";

export type SubtitleBulkAction =
  | "delete"
  | "delete_exclude"
  | "delete_exclude_research"
  | "trust"
  | "untrust";

export interface SubtitleInventoryScan {
  tier: "heuristic" | "ai_sample";
  verdict: "clean" | "flagged" | "suspected" | "error";
  confidence: number | null;
  signals: string[];
  sample_lines: string[];
  engine_label: string | null;
  scanned_at: string | null;
}

export interface SubtitleInventoryItem {
  id: number;
  media_type: SubtitleInventoryMediaType;
  media_id: number;
  upstream_id: number | null;
  series_id: number | null;
  arr_instance_id: number | null;
  source_id: number | null;
  owner_scope_key: string;
  media_title: string;
  secondary_title: string | null;
  video_path: string | null;
  subtitles_path: string;
  filename: string;
  language: string;
  language_raw: string;
  hi: boolean;
  forced: boolean;
  is_embedded: boolean;
  format: string | null;
  file_size: number | null;
  provider: string | null;
  subs_id: string | null;
  history_action: number | null;
  origin: SubtitleInventoryOrigin;
  score: number | null;
  score_out_of: number | null;
  downloaded_at: string | null;
  trusted: boolean;
  scan: SubtitleInventoryScan | null;
}

export interface SubtitleInventoryFacets {
  providers: Record<string, number>;
  origins: Record<string, number>;
  languages: Record<string, number>;
  formats: Record<string, number>;
  quick_counts: {
    all: number;
    subtitlecat: number;
    third_party_mt: number;
    unattributed: number;
    user_translated: number;
    scan_flagged: number;
  };
}

export interface SubtitleInventoryCapabilities {
  trash_enabled: boolean;
  trash_retention_days: number;
  ai_check_available: boolean;
  ai_engine_label: string | null;
  block_provider_mt: boolean;
}

export interface SubtitleInventoryResponse {
  data: SubtitleInventoryItem[];
  total: number;
  facets: SubtitleInventoryFacets;
  capabilities: SubtitleInventoryCapabilities;
}

export interface SubtitleInventoryFilter {
  search?: string;
  provider?: string;
  origin?: string;
  language?: string;
  media_type?: string;
  owner_scope_key?: string;
  format?: string;
  variant?: string;
  scan_status?: string;
  trusted?: string;
  include_embedded?: boolean;
  sort_by?: string;
  sort_dir?: "asc" | "desc";
  start?: number;
  length?: number;
}

export interface SubtitlePreviewResponse {
  content: string;
  encoding: string;
  format: string;
  language: string;
  size: number;
  lastModified: number;
  mediaTitle?: string;
}

const CONTENT_ROUTE_BASE: Record<SubtitleInventoryMediaType, string> = {
  episode: "episodes",
  movie: "movies",
  sports: "sports/events",
  source: "sources/items",
};

export function previewTargetId(item: SubtitleInventoryItem): number {
  if (item.media_type === "episode" || item.media_type === "movie") {
    return item.upstream_id ?? item.media_id;
  }
  return item.media_id;
}

export const subtitleInventoryApi = {
  async list(
    params: SubtitleInventoryFilter,
  ): Promise<SubtitleInventoryResponse> {
    const query: Record<string, string | number | boolean> = {};
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") {
        query[k] = v;
      }
    });
    const res = await client.axios.get<SubtitleInventoryResponse>(
      "/subtitles/inventory",
      { params: query },
    );
    return res.data;
  },

  async rebuild(): Promise<{ rebuilt: number }> {
    const res = await client.axios.post<{ rebuilt: number }>(
      "/subtitles/inventory/rebuild",
    );
    return res.data;
  },

  async bulk(payload: {
    action: SubtitleBulkAction;
    ids?: number[];
    filter?: SubtitleInventoryFilter;
    also_block_provider_mt?: boolean;
    note?: string;
  }): Promise<{ job_id?: number | string | null }> {
    const res = await client.axios.post<{ job_id?: number | string | null }>(
      "/subtitles/inventory/bulk",
      payload,
    );
    return res.data;
  },

  async scan(payload: {
    mode: "heuristic" | "ai_sample";
    ids?: number[];
    filter?: SubtitleInventoryFilter;
  }): Promise<{ job_id?: number | string | null }> {
    const res = await client.axios.post<{ job_id?: number | string | null }>(
      "/subtitles/inventory/scan",
      payload,
    );
    return res.data;
  },

  async trust(payload: {
    ids?: number[];
    filter?: SubtitleInventoryFilter;
    note?: string;
  }): Promise<{ trusted: number }> {
    const res = await client.axios.post<{ trusted: number }>(
      "/subtitles/inventory/trust",
      payload,
    );
    return res.data;
  },

  async untrust(payload: {
    ids?: number[];
    filter?: SubtitleInventoryFilter;
  }): Promise<{ untrusted: number }> {
    const res = await client.axios.delete<{ untrusted: number }>(
      "/subtitles/inventory/trust",
      { data: payload },
    );
    return res.data;
  },

  async previewContent(
    item: SubtitleInventoryItem,
  ): Promise<SubtitlePreviewResponse> {
    const base = CONTENT_ROUTE_BASE[item.media_type];
    const targetId = previewTargetId(item);
    const res = await client.axios.get<SubtitlePreviewResponse>(
      `/${base}/${targetId}/subtitles/${encodeURIComponent(item.language_raw)}/content`,
      {
        params: {
          // eslint-disable-next-line camelcase
          arr_instance_id: item.arr_instance_id ?? undefined,
          // eslint-disable-next-line camelcase
          subtitles_path: item.subtitles_path,
        },
      },
    );
    return res.data;
  },
};

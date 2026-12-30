/* eslint-disable camelcase -- backend API contract */
import BaseApi from "./base";

export type PluginMediaType = "episode" | "movie" | "sports" | "source";

export interface PluginActionProfile {
  id: string;
  label: string;
}

export interface PluginSubtitleAction {
  plugin_id: string;
  id: string;
  label: string;
  description: string;
  op: string;
  media_types: string[];
  requires_existing_subtitle: boolean;
  group: string;
  supports_preview: boolean;
  formats: string[];
  profiles: PluginActionProfile[];
}

export interface PluginMediaAction {
  plugin_id: string;
  id: string;
  label: string;
  description: string;
  op: string;
  media_types: string[];
  requires_existing_subtitle: boolean;
  group: string;
}

export interface PluginSelectableOption {
  plugin_id: string;
  id: string;
  label: string;
  description: string;
}

export interface PluginOptionSlotMeta {
  label: string;
  description?: string;
  has_consumer: boolean;
}

export interface PluginActionsResponse {
  subtitle_actions: PluginSubtitleAction[];
  media_actions: PluginMediaAction[];
  selectable_options: Record<string, PluginSelectableOption[]>;
  option_slots: Record<string, PluginOptionSlotMeta>;
}

export interface PluginSubtitleRef {
  language: string;
  hi: boolean;
  forced: boolean;
  filename?: string;
}

export interface PluginActionRunRequest {
  plugin_id: string;
  action_id?: string;
  media_type: PluginMediaType;
  id: number;
  arr_instance_id?: number | null;
  subtitle_ref?: PluginSubtitleRef;
  language?: string;
  hi?: boolean;
  forced?: boolean;
  target_language?: string;
  params?: Record<string, unknown>;
}

export interface PluginActionRunResponse {
  job_id: number | null;
  session?: string;
}

export interface PluginActionPreviewDiffEntry {
  index: number;
  start_ms?: number;
  end_ms?: number;
  new_start_ms?: number;
  new_end_ms?: number;
  before: string;
  after: string;
  action?: string;
  reason?: string;
}

export interface PluginActionPreviewRequest {
  plugin_id: string;
  action_id?: string;
  content: string;
  format: string;
  language: string;
  media?: Record<string, unknown>;
  params?: Record<string, unknown>;
}

export interface PluginActionPreviewResponse {
  content?: string;
  content_b64?: string;
  diff?: PluginActionPreviewDiffEntry[];
  stats?: Record<string, unknown>;
  summary?: string;
  warnings?: string[];
}

class PluginToolsApi extends BaseApi {
  constructor() {
    super("/subtitles");
  }

  async list(signal?: AbortSignal): Promise<PluginActionsResponse> {
    const response = await this.get<Partial<PluginActionsResponse>>(
      "/plugin-actions",
      undefined,
      signal,
    );
    return {
      subtitle_actions: Array.isArray(response?.subtitle_actions)
        ? response.subtitle_actions
        : [],
      media_actions: Array.isArray(response?.media_actions)
        ? response.media_actions
        : [],
      selectable_options:
        response?.selectable_options &&
        typeof response.selectable_options === "object"
          ? response.selectable_options
          : {},
      option_slots:
        response?.option_slots && typeof response.option_slots === "object"
          ? response.option_slots
          : {},
    };
  }

  async run(payload: PluginActionRunRequest): Promise<PluginActionRunResponse> {
    const response = await this.postRaw<PluginActionRunResponse>(
      "/plugin-action",
      payload,
    );
    return response.data;
  }

  async preview(
    payload: PluginActionPreviewRequest,
  ): Promise<PluginActionPreviewResponse> {
    const response = await this.postRaw<PluginActionPreviewResponse>(
      "/plugin-action/preview",
      payload,
    );
    return response.data;
  }
}

export default new PluginToolsApi();

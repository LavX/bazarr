import BaseApi from "./base";

export type WhisperApiMode =
  | "local"
  | "local_parakeet"
  | "managed_gpu"
  | "whisper_asr"
  | "openai_compatible";
export type WhisperAudioFormat = "flac" | "wav" | "mp3" | "ogg";

export interface WhisperConfig {
  api_mode: WhisperApiMode;
  endpoint: string;
  gpu_service_id: string;
  model: string;
  custom_model_path: string;
  threads: number;
  beam_size: number;
  audio_format: WhisperAudioFormat;
  vad_filter: boolean;
  word_timestamps: boolean;
  temperature: number;
  initial_prompt: string;
  ffmpeg_path: string;
  response_timeout_seconds: number;
  transcription_timeout_seconds: number;
  pass_video_name: boolean;
}

export type WhisperGpuPreparePhase =
  | "idle"
  | "pulling"
  | "starting"
  | "ready"
  | "error";

export interface WhisperGpuPrepareState {
  service_id: string;
  phase: WhisperGpuPreparePhase;
  image_present: boolean | null;
  downloaded_bytes: number;
  total_bytes: number;
  percent: number | null;
  layers_done: number;
  layers_total: number;
  message: string;
  error: string;
  updated_at: number;
}

export interface WhisperGpuServiceInfo {
  id: string;
  name: string;
  capability: string;
  installed: boolean;
  enabled: boolean;
  active: boolean;
  ready: boolean;
  image_present?: boolean | null;
  prepare?: WhisperGpuPrepareState;
  version: string | null;
}

export interface WhisperGpuStatusResponse {
  managed_containers_available: boolean;
  managed_containers_reason: string;
  gpu_services: WhisperGpuServiceInfo[];
  selected?: WhisperGpuServiceInfo;
}

export interface WhisperSettingsData {
  installed: boolean;
  transcriber_plugin_installed?: boolean;
  active: boolean;
  enabled: boolean;
  configured: boolean;
  available: boolean;
  plugin_id: string;
  version: string | null;
  reason: string;
  managed_containers_available?: boolean;
  managed_containers_reason?: string;
  gpu_services?: WhisperGpuServiceInfo[];
  config: WhisperConfig;
  api_key_configured: boolean;
  use_whisper_fallback: boolean;
  use_whisper_fallback_series: boolean;
}

export interface WhisperSavePayload {
  config?: Partial<WhisperConfig>;
  api_key?: string;
  clear_api_key?: boolean;
  use_whisper_fallback?: boolean;
  use_whisper_fallback_series?: boolean;
}

export interface WhisperTestResult {
  ok: boolean;
  pending?: boolean;
  service_id?: string;
  api_mode: WhisperApiMode;
  server: string;
  version: string;
  latency_ms: number;
  ffmpeg_available: boolean;
  ffmpeg_version: string | null;
  models_count?: number;
  model_matched?: boolean;
  model_downloaded?: boolean;
  model_size_bytes?: number | null;
  vad_downloaded?: boolean;
  cpu_count?: number;
  capabilities?: string[];
  message: string;
  prepare?: WhisperGpuPrepareState;
}

export interface WhisperModelOption {
  value: string;
  label: string;
  approx_size?: string;
  note?: string;
  recommended?: boolean;
  downloaded?: boolean;
  custom?: boolean;
  size_bytes?: number | null;
}

export interface WhisperModelActionResult {
  model: string;
  downloaded?: boolean;
  deleted?: boolean;
  size_bytes?: number;
  path?: string;
}

class WhisperApi extends BaseApi {
  constructor() {
    super("/whisper");
  }

  async settings() {
    const response =
      await this.get<DataWrapper<WhisperSettingsData>>("/settings");
    return response.data;
  }

  async saveSettings(payload: WhisperSavePayload) {
    const response = await this.postRaw<DataWrapper<WhisperSettingsData>>(
      "/settings",
      payload,
    );
    return response.data.data;
  }

  async testConnection(draft: WhisperSavePayload) {
    const response = await this.postRaw<DataWrapper<WhisperTestResult>>(
      "/test",
      draft,
    );
    return response.data.data;
  }

  async listModels(draft: WhisperSavePayload) {
    const response = await this.postRaw<DataWrapper<WhisperModelOption[]>>(
      "/models",
      draft,
    );
    return response.data.data;
  }

  async downloadModel(
    model: string,
    draft?: WhisperSavePayload,
    customModelName?: string,
  ) {
    const response = await this.postRaw<DataWrapper<WhisperModelActionResult>>(
      "/models/download",
      {
        ...(draft ?? {}),
        model,
        ...(customModelName?.trim()
          ? // eslint-disable-next-line camelcase -- backend API transport field name
            { custom_model_name: customModelName.trim() }
          : {}),
      },
    );
    return response.data.data;
  }

  async deleteModel(model: string, draft?: WhisperSavePayload) {
    const response = await this.postRaw<DataWrapper<WhisperModelActionResult>>(
      "/models/delete",
      { ...(draft ?? {}), model },
    );
    return response.data.data;
  }

  async getGpuStatus(serviceId?: string) {
    const response = await this.get<DataWrapper<WhisperGpuStatusResponse>>(
      "/gpu/status",
      serviceId
        ? // eslint-disable-next-line camelcase -- backend query parameter name
          { service_id: serviceId }
        : undefined,
    );
    return response.data;
  }

  async prepareGpuService(serviceId?: string) {
    const response = await this.postRaw<DataWrapper<WhisperGpuStatusResponse>>(
      "/gpu/prepare",
      serviceId
        ? // eslint-disable-next-line camelcase -- backend API transport field name
          { service_id: serviceId }
        : {},
    );
    return response.data.data;
  }
}

export default new WhisperApi();

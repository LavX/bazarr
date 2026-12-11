import BaseApi from "./base";

export type WhisperApiMode = "whisper_asr" | "openai_compatible";
export type WhisperAudioFormat = "flac" | "wav" | "mp3" | "ogg";

export interface WhisperConfig {
  api_mode: WhisperApiMode;
  endpoint: string;
  model: string;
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

export interface WhisperSettingsData {
  installed: boolean;
  active: boolean;
  enabled: boolean;
  configured: boolean;
  available: boolean;
  plugin_id: string;
  version: string | null;
  reason: string;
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
  api_mode: WhisperApiMode;
  server: string;
  version: string;
  latency_ms: number;
  ffmpeg_available: boolean;
  ffmpeg_version: string | null;
  models_count?: number;
  model_matched?: boolean;
  capabilities?: string[];
  message: string;
}

export interface WhisperModelOption {
  value: string;
  label: string;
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
}

export default new WhisperApi();

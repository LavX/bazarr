import BaseApi from "./base";

export type ArrKind = "sonarr" | "radarr" | "sportarr";

// Per-instance subtitle setting overrides (#227). A present key overrides the
// corresponding global setting for media owned by this instance; an absent key
// inherits the global value. The shape mirrors the backend ALLOWED set.
export interface ArrSubtitleSettingsGeneral {
  use_postprocessing?: boolean;
  postprocessing_cmd?: string;
  use_postprocessing_threshold?: boolean;
  postprocessing_threshold?: number;
  use_postprocessing_threshold_movie?: boolean;
  postprocessing_threshold_movie?: number;
  subzero_mods?: string[];
  subzero_mods_keep_lyrics?: boolean;
}

export interface ArrSubtitleSettingsSubsync {
  use_subsync?: boolean;
  use_subsync_threshold?: boolean;
  subsync_threshold?: number;
  use_subsync_movie_threshold?: boolean;
  subsync_movie_threshold?: number;
  enabled_engines?: string[];
  max_offset_seconds?: number;
}

export interface ArrSubtitleSettings {
  general?: ArrSubtitleSettingsGeneral;
  subsync?: ArrSubtitleSettingsSubsync;
}

// Per-instance default language profile. Three states, and only three: an
// absent block inherits the global default, default_enabled false assigns no
// profile, and default_enabled true assigns default_profile. It is stored
// beside subtitle_settings under the instance's options, not inside it: a
// language profile is not a subtitle setting.
export interface ArrMediaDefaults {
  default_enabled?: boolean;
  default_profile?: number | null;
}

export interface ArrSportsSettings {
  minimum_score?: number;
  wanted_search_frequency?: number;
  sports_sync?: number;
  full_update?: "Manually" | "Daily" | "Weekly";
  full_update_day?: number;
  full_update_hour?: number;
  only_monitored?: boolean;
  sync_only_monitored_leagues?: boolean;
  sync_only_monitored_events?: boolean;
  excluded_tags?: string[];
  excluded_sports?: string[];
  search_on_sync?: boolean;
  use_ffprobe_cache?: boolean;
}

export type ArrPathMapping = [remote: string, local: string];

export interface ArrInstanceLabel {
  id: number;
  kind: ArrKind;
  name: string;
}

export interface ArrInstance {
  id: number;
  kind: ArrKind;
  stable_key: string;
  name: string;
  display_name: string;
  enabled: boolean;
  is_default: boolean;
  ip: string;
  port: number;
  base_url: string;
  ssl: boolean;
  verify_ssl: boolean;
  http_timeout: number;
  // The API never returns the key itself, only whether one is stored.
  api_key_set: boolean;
  subtitle_settings?: ArrSubtitleSettings;
  media_defaults?: ArrMediaDefaults;
  sports_settings?: ArrSportsSettings;
  path_mappings?: ArrPathMapping[];
}

export interface ArrInstanceCreate {
  kind: ArrKind;
  name: string;
  api_key?: string;
  ip?: string;
  port?: number;
  base_url?: string;
  ssl?: boolean;
  verify_ssl?: boolean;
  http_timeout?: number;
  enabled?: boolean;
  is_default?: boolean;
  subtitle_settings?: ArrSubtitleSettings;
  media_defaults?: ArrMediaDefaults;
  sports_settings?: ArrSportsSettings;
  path_mappings?: ArrPathMapping[];
}

export type ArrInstanceUpdate = Partial<{
  name: string;
  // Omit api_key to preserve the stored key; set clear_api_key to wipe it.
  api_key: string;
  clear_api_key: boolean;
  ip: string;
  port: number;
  base_url: string;
  ssl: boolean;
  verify_ssl: boolean;
  http_timeout: number;
  enabled: boolean;
  is_default: boolean;
  subtitle_settings: ArrSubtitleSettings;
  media_defaults: ArrMediaDefaults;
  sports_settings: ArrSportsSettings;
  path_mappings: ArrPathMapping[];
}>;

export interface ArrInstanceTest {
  kind: ArrKind;
  api_key?: string;
  ip?: string;
  port?: number;
  base_url?: string;
  ssl?: boolean;
  verify_ssl?: boolean;
  http_timeout?: number;
}

// Connection overrides for testing a saved instance. The kind and the stored
// API key come from the row server-side, so neither is sent here.
export type ArrInstanceTestOverrides = Partial<{
  ip: string;
  port: number;
  base_url: string;
  ssl: boolean;
  verify_ssl: boolean;
  http_timeout: number;
}>;

// What a Sonarr or Radarr instance's library holds: the rows a delete with
// remove_library takes along. Database rows only, never files on disk.
export interface ArrInstanceLibrary {
  series: number;
  episodes: number;
  movies: number;
  history: number;
  blacklist: number;
  root_folders: number;
}

// The 409 a delete answers. "conflict" with can_remove_library means the
// instance still owns synced rows and can be deleted together with them;
// "sync_in_progress" refuses that while its library sync runs, and
// "job_in_progress" while a subtitle job for it runs.
export interface ArrInstanceDeleteConflict {
  error: "conflict" | "sync_in_progress" | "job_in_progress";
  message: string;
  can_remove_library?: boolean;
  library?: ArrInstanceLibrary;
  last_of_kind?: boolean;
}

export interface ArrApplyDefaultProfileResult {
  updated: number;
  profileId: number;
}

export interface ArrInstanceTestResult {
  ok: boolean;
  version?: string;
  app_name?: string;
  error?: string;
  message?: string;
}

class ArrInstancesApi extends BaseApi {
  constructor() {
    super("/system/arr-instances");
  }

  list(kind?: ArrKind) {
    return this.get<ArrInstance[]>("", kind ? { kind } : undefined);
  }

  labels(kind?: ArrKind) {
    return this.get<ArrInstanceLabel[]>("/labels", kind ? { kind } : undefined);
  }

  getOne(id: number) {
    return this.get<ArrInstance>(`/${id}`);
  }

  async create(body: ArrInstanceCreate) {
    const response = await this.postRaw<ArrInstance>("", body);
    return response.data;
  }

  async update(id: number, body: ArrInstanceUpdate) {
    const response = await this.patchRaw<ArrInstance>(`/${id}`, body);
    return response.data;
  }

  // removeLibrary also deletes what the instance synced, instead of the
  // server refusing while it owns any. It never touches files on disk.
  remove(id: number, removeLibrary = false) {
    return this.delete(
      `/${id}`,
      undefined,
      // eslint-disable-next-line camelcase -- the server's parameter name
      removeLibrary ? { remove_library: true } : undefined,
    );
  }

  // Opt-in: fills in this instance's default language profile on its media that
  // has none yet. Never touches an item that already has a profile.
  async applyDefaultProfile(id: number) {
    const response = await this.postRaw<ArrApplyDefaultProfileResult>(
      `/${id}/apply-default-profile`,
      {},
    );
    return response.data;
  }

  // The API key travels in the JSON body only, never in a URL or query string.
  async test(body: ArrInstanceTest) {
    const response = await this.postRaw<ArrInstanceTestResult>("/test", body);
    return response.data;
  }

  // Tests a saved instance with its stored key (decrypted server-side). Used by
  // the card "Test" and the edit modal's "Keep current key" mode, where the
  // plaintext key is never available in the browser. Optional overrides let an
  // unsaved edit form test the on-screen connection values with the stored key.
  async testExisting(id: number, overrides?: ArrInstanceTestOverrides) {
    const response = await this.postRaw<ArrInstanceTestResult>(
      `/${id}/test`,
      overrides ?? {},
    );
    return response.data;
  }
}

export default new ArrInstancesApi();

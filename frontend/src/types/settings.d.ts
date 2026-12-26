interface Settings {
  general: Settings.General;
  discover?: {
    tmdb_configured: boolean;
    /** Whether the reader saved a key of their own, never the key itself. */
    tmdb_token_stored?: boolean;
    metadata_revision: string;
    locale: string;
  };
  /** Host-wide service addresses, one `<capability>_url` key each. */
  endpoints?: {
    flaresolverr_v1_url: string;
  };
  log: Settings.Log;
  proxy: Settings.Proxy;
  auth: Settings.Auth;
  subsync: Settings.Subsync;
  sonarr: Settings.Sonarr;
  radarr: Settings.Radarr;
  sportarr: Settings.Sportarr;
  backup: Settings.Backup;
  translator: Settings.Translator;
  ocr?: Settings.Ocr;
  plex?: Settings.Plex;
  // Anitcaptcha
  anticaptcha: Settings.Anticaptcha;
  deathbycaptcha: Settings.DeathByCaptche;
  captchaai: Settings.CaptchaAI;
  twocaptcha: Settings.TwoCaptcha;
  // Providers
  opensubtitlescom: Settings.OpenSubtitlesCom;
  addic7ed: Settings.Addic7ed;
  legendasdivx: Settings.Legandasdivx;
  assrt: Settings.Assrt;
  napisy24: Settings.Napisy24;
  betaseries: Settings.Betaseries;
  titlovi: Settings.Titlovi;
  ktuvit: Settings.Ktuvit;
  notifications: Settings.Notifications;
  language_equals: string[];
}

declare namespace Settings {
  interface Ocr {
    /** Where OCR language packs are kept; empty means {config}/tessdata. */
    tessdata_dir: string;
  }

  interface General {
    metadata_language?: string;
    adaptive_searching: boolean;
    adaptive_searching_delay: string;
    adaptive_searching_delta: string;
    adaptive_searching_max_age: string;
    anti_captcha_provider?: string;
    auto_update: boolean;
    base_url?: string;
    branch: string;
    chmod?: string;
    chmod_enabled: boolean;
    concurrent_jobs: number;
    days_to_upgrade_subs: number;
    debug: boolean;
    dont_notify_manual_actions: boolean;
    enhanced_notifications?: boolean;
    embedded_subs_show_desired: boolean;
    enabled_providers: string[];
    disabled_providers: string[];
    ignore_pgs_subs: boolean;
    ignore_vobsub_subs: boolean;
    instance_name: string;
    ip: string;
    trusted_proxy: string;
    multithreading: boolean;
    minimum_score: number;
    minimum_score_movie: number;
    minimum_score_sports: number;
    movie_default_enabled: boolean;
    movie_default_profile?: number;
    serie_default_enabled: boolean;
    serie_default_profile?: number;
    // First-run onboarding flag (#onboarding-wizard). True once the wizard is
    // finished or skipped; gates the /setup redirect for fresh installs.
    setup_complete?: boolean;
    path_mappings: [string, string][];
    path_mappings_movie: [string, string][];
    path_mappings_sports: [string, string][];
    page_size: number;
    theme: string;
    port: number;
    upgrade_subs: boolean;
    postprocessing_cmd?: string;
    postprocessing_threshold: number;
    postprocessing_threshold_movie: number;
    remove_profile_tags: string[];
    single_language: boolean;
    subfolder: string;
    subfolder_custom?: string;
    subzero_mods?: string[];
    subzero_mods_keep_lyrics?: boolean;
    subzero_color_selection?: string;
    update_restart: boolean;
    upgrade_frequency: number;
    upgrade_manual: boolean;
    upgrade_translated: boolean;
    local_subtitle_score: number;
    use_embedded_subs: boolean;
    use_jellyfin?: boolean;
    use_emby?: boolean;
    use_silo?: boolean;
    use_plex?: boolean;
    use_seerr?: boolean;
    use_postprocessing: boolean;
    use_postprocessing_threshold: boolean;
    use_postprocessing_threshold_movie: boolean;
    use_radarr: boolean;
    use_whisper_fallback?: boolean;
    use_whisper_fallback_series?: boolean;
    use_sportarr: boolean;
    use_scenename: boolean;
    use_sonarr: boolean;
    utf8_encode: boolean;
    use_m49_language_tag?: boolean;
    provider_priorities?: string;
    provider_languages?: Record<string, string[]> | string;
    provider_score_modifiers?: Record<string, number> | string;
    ai_translated_score_penalty?: number;
    wanted_search_frequency: number;
    wanted_search_frequency_movie: number;
    wanted_search_frequency_sports: number;
    use_external_webhook?: boolean;
    external_webhook_url?: string;
    external_webhook_username?: string;
    external_webhook_password?: string;
  }

  interface Log {
    include_filter: string;
    exclude_filter: string;
    ignore_case: boolean;
    use_regex: boolean;
    max_file_size_mb: number;
    backup_count: number;
  }

  interface Proxy {
    exclude: string[];
    type?: string;
    url?: string;
    port?: number;
    username?: string;
    password?: string;
  }

  interface Backup {
    folder: string;
    retention: number;
    frequency: string;
    day: number;
    hour: number;
  }

  interface Auth {
    type?: string;
    username?: string;
    password?: string;
    apikey: string;
    session_lifetime_days: number;
    cookie_secure: string;
  }

  interface Subsync {
    use_subsync: boolean;
    use_subsync_threshold: boolean;
    subsync_threshold: number;
    use_subsync_movie_threshold: boolean;
    subsync_movie_threshold: number;
    debug: boolean;
    force_audio: boolean;
    use_original_language: boolean;
    auto_use_original_language: boolean;
    enabled_engines: string[];
    lapse_path: string;
    lapse_url: string;
    output_mode: "overwrite" | "keep_all";
    max_offset_seconds: number;
    no_fix_framerate: boolean;
    gss: boolean;
    concurrent_syncs: number;
  }

  interface Notifications {
    providers: NotificationInfo[];
  }

  interface NotificationInfo {
    enabled: boolean;
    name: string;
    url: string | null;
  }

  // Sonarr / Radarr
  type FullUpdateOptions = "Manually" | "Daily" | "Weekly";

  interface Sonarr {
    ip: string;
    port: number;
    base_url?: string;
    ssl: boolean;
    apikey?: string;
    full_update: FullUpdateOptions;
    full_update_day: number;
    full_update_hour: number;
    only_monitored: boolean;
    series_sync: number;
    excluded_tags: string[];
    excluded_series_types: SonarrSeriesType[];
  }

  interface Radarr {
    ip: string;
    port: number;
    base_url?: string;
    ssl: boolean;
    apikey?: string;
    full_update: FullUpdateOptions;
    full_update_day: number;
    full_update_hour: number;
    only_monitored: boolean;
    movies_sync: number;
    excluded_tags: string[];
  }

  interface Sportarr {
    sports_sync: number;
    full_update: FullUpdateOptions;
    full_update_day: number;
    full_update_hour: number;
    only_monitored: boolean;
    sync_only_monitored_leagues: boolean;
    sync_only_monitored_events: boolean;
    excluded_tags: string[];
    excluded_sports: string[];
    search_on_sync: boolean;
    use_ffprobe_cache: boolean;
  }

  interface Translator {
    default_score: number;
    min_source_score?: number;
    min_source_wait_minutes?: number;
    gemini_keys: string[];
    gemini_model: string;
    gemini_batch_size: number;
    lingarr_url: string;
    lingarr_token: string;
    translator_info: boolean;
    use_context_memory?: boolean;
    translator_type: string;
    openrouter_url?: string;
    openrouter_api_key?: string;
    openrouter_model?: string;
    openrouter_temperature?: number;
    openrouter_max_concurrent?: number;
    openrouter_reasoning?: string;
    openrouter_parallel_batches?: number;
    openrouter_provider_routing?: string;
    openrouter_provider_order?: string[];
  }

  interface Plex {
    ip: string;
    port: number;
    /**
     * The media server row the Plex account owns, written by the backend on
     * every account transition (media_servers/plex_account.py). Never a
     * credential: it is how a caller tells the account's destination apart
     * from a Plex instance somebody added by hand.
     */
    instance_id?: string;
    apikey?: string;
    ssl?: boolean;
    set_movie_added?: boolean;
    set_episode_added?: boolean;
    movie_library?: string[];
    series_library?: string[];
    update_movie_library?: boolean;
    update_series_library?: boolean;
    use_autopulse?: boolean;
    autopulse_host?: string;
    autopulse_port?: number;
    autopulse_username?: string;
    autopulse_password?: string;
  }

  interface Anticaptcha {
    anti_captcha_key?: string;
  }

  interface DeathByCaptche {
    username?: string;
    password?: string;
  }

  interface CaptchaAI {
    captchaai_key?: string;
  }

  interface TwoCaptcha {
    twocaptcha_key?: string;
  }

  // Providers

  interface BaseProvider {
    username?: string;
    password?: string;
  }

  interface OpenSubtitlesCom extends BaseProvider {
    use_hash: boolean;
  }

  interface Addic7ed extends BaseProvider {}

  interface Legandasdivx extends BaseProvider {
    skip_wrong_fps: boolean;
  }

  interface Napisy24 extends BaseProvider {}

  interface Titlovi extends BaseProvider {}

  interface Ktuvit {
    email?: string;
    hashed_password?: string;
  }

  interface Betaseries {
    token?: string;
  }

  interface Assrt {
    token?: string;
  }
}

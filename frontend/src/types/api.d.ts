interface Badge {
  episodes: number;
  movies: number;
  source_episodes?: number;
  source_movies?: number;
  sports?: number;
  providers: number;
  status: number;
  sonarr_signalr: string;
  radarr_signalr: string;
  /** Live state of the Sportarr event stream, the sports counterpart of the
   *  SignalR indicators above. */
  sportarr_sse?: string;
  announcements: number;
}

declare namespace Language {
  type CodeType = string;
  interface Server {
    code2: CodeType;
    code3: CodeType;
    name: string;
    enabled: boolean;
  }

  interface Info {
    code2: CodeType;
    name: string;
    hi?: boolean;
    forced?: boolean;
  }

  interface ProfileItem {
    id: number;
    audio_exclude: PythonBoolean;
    audio_only_include: PythonBoolean;
    forced: PythonBoolean;
    hi: PythonBoolean;
    language: CodeType;
    translate_from: CodeType | null;
  }

  interface CombineRule {
    languages: CodeType[];
    format: "srt" | "ass";
  }

  interface Profile {
    name: string;
    profileId: number;
    cutoff: number | null;
    items: ProfileItem[];
    mustContain: string[];
    mustNotContain: string[];
    originalFormat: boolean | null;
    tag: string | undefined;
    combine?: CombineRule | null;
    plugin_options?: Record<string, string> | null;
    prefer_ass?: boolean;
    ignore_signs_only_tracks?: boolean;
    avoid_dubtitles?: boolean;
    provisional_ai_upgrade?: boolean;
  }
}

interface Subtitle {
  code2: Language.CodeType;
  name: string;
  language?: string;
  modifier?: string | null;
  forced: boolean;
  hi: boolean;
  path: string | null | undefined; // TODO: FIX ME!!!!!!
  /** Embedded tracks only: knowit's format lowercased ("pgs", "subrip"), or
   *  null when it is unknown or the row was indexed before it was stored. */
  codec?: string | null;
  /** Embedded tracks only: true when the row was indexed before codecs were
   *  stored, so one Scan Disk fills the codec in. Never set for a current
   *  entry whose codec is null. */
  codec_pending?: boolean;
  /** Embedded tracks only: the track's own title, such as "English SDH" or
   *  "Signs and Songs", when the file names it. */
  title?: string | null;
  /** Embedded tracks only: 0-based subtitle stream index within the container
   *  (matching ffmpeg's 0:s:N). Null or omitted for older listings before
   *  re-indexing. */
  stream_index?: number | null;
  /** External sidecars only: true while awaiting automatic human upgrade. */
  provisional_ai?: boolean;
}

interface AudioTrack {
  stream: string;
  name: string;
  language: string;
}

interface SubtitleTrack {
  stream: string;
  name: string;
  language: string;
  forced: boolean;
  hearing_impaired: boolean;
}

interface ExternalSubtitle {
  name: string;
  path: string;
  language: string;
  forced: boolean;
  hearing_impaired: boolean;
}

interface PathType {
  path: string;
}

interface SubtitlePathType {
  subtitles_path: string;
}

interface MonitoredType {
  monitored: boolean;
}

interface SubtitleType {
  subtitles: Subtitle[];
}

interface MissingSubtitleType {
  missing_subtitles: Subtitle[];
}

interface SceneNameType {
  sceneName?: string;
}

interface TagType {
  tags: string[];
}

interface SeriesIdType {
  // Canonical local id (#156); arr_instance_id is the owning Sonarr instance.
  // sonarrSeriesId is the upstream id, no longer globally unique.
  id: number;
  arr_instance_id?: number;
  sonarrSeriesId: number;
}

// Episode's own local id, distinct from the series' id (Omit avoids inheriting
// the series id). series_id is the local ref to the owning show (table_shows.id).
type EpisodeIdType = Omit<SeriesIdType, "id"> & {
  id: number;
  series_id: number;
  sonarrEpisodeId: number;
};

interface EpisodeTitleType {
  seriesTitle: string;
  episodeTitle: string;
}

interface MovieIdType {
  id: number;
  arr_instance_id?: number;
  radarrId: number;
}

interface TitleType {
  title: string;
}

interface AudioLanguageType {
  audio_language: Language.Info[];
}

interface ItemHistoryType {
  language: Language.Info;
  provider: string;
}

declare namespace Item {
  type Base = PathType &
    TitleType &
    TagType &
    MonitoredType &
    AudioLanguageType & {
      profileId: number | null;
      fanart: string;
      overview: string;
      imdbId: string;
      alternativeTitles: string[];
      poster: string;
      year: string;
      // Lowest current-subtitle score (float percentage 0-100) across the item,
      // present only when the list is requested with scores=1. null when the
      // item has no current subtitle with a known score; absent otherwise.
      lowest_subtitle_score?: number | null;
      whisper_fallback?: boolean | null;
      effective_whisper_fallback?: boolean;
    };

  type Series = Base &
    SeriesIdType & {
      episodeFileCount: number;
      episodeMissingCount: number;
      ended: boolean;
      lastAired: string;
      seriesType: SonarrSeriesType;
      tvdbId: number;
    };

  type Movie = Base &
    MovieIdType &
    SubtitleType &
    MissingSubtitleType &
    SceneNameType;

  type Episode = PathType &
    TitleType &
    MonitoredType &
    EpisodeIdType &
    SubtitleType &
    MissingSubtitleType &
    SceneNameType &
    AudioLanguageType & {
      season: number;
      episode: number;
      // True while a duplicate search is requested for this episode and no run
      // has finished it yet. Absent from an older backend.
      forced_search_pending?: boolean;
      whisper_fallback?: boolean | null;
      effective_whisper_fallback?: boolean;
    };

  type RefTracks = {
    audio_tracks: AudioTrack[];
    embedded_subtitles_tracks: SubtitleTrack[];
    external_subtitles_tracks: ExternalSubtitle[];
  };
}

type MediaSourceKey = `arr:${number}` | `source:${number}` | "source:removed";
type MediaSourceKind = "folder" | "jellyfin" | "emby";

type ArrRowOwner = {
  origin?: "arr";
  source_key?: MediaSourceKey | null;
  arr_instance_id?: number;
};

type MediaSourceOwner = {
  origin: "source";
  source_key: MediaSourceKey;
  source_name: string | null;
  source_kind?: MediaSourceKind | null;
};

declare namespace Wanted {
  type SourceRow = MediaSourceOwner & {
    arr_instance_id: null;
    source_id: number;
    source_kind: MediaSourceKind;
    identity_state: "identified" | "parsed" | "ambiguous" | "unmatched";
  };
  type RowOwner = ArrRowOwner | SourceRow;
  type Range = Parameter.Range & { sourceKeys?: MediaSourceKey[] };
  type Base = MonitoredType &
    TagType &
    SceneNameType & {
      hearing_impaired: boolean;
      missing_subtitles: Subtitle[];
      // Set when a release-type mismatch was recorded for the item: its own
      // release type has no acceptable subtitle while another one does.
      release_mismatch?: boolean;
    };

  type Episode = Base &
    EpisodeIdType &
    EpisodeTitleType &
    AudioLanguageType & {
      episode_number: string;
      seriesType: SonarrSeriesType;
    };

  type Movie = Base & MovieIdType & TitleType & AudioLanguageType;

  type EpisodeRow =
    | (Episode & ArrRowOwner)
    | (Omit<
        Episode,
        "sonarrEpisodeId" | "sonarrSeriesId" | "arr_instance_id" | "seriesType"
      > &
        SourceRow & {
          sonarrEpisodeId: null;
          sonarrSeriesId: null;
          seriesType: null;
        });
  type MovieRow =
    | (Movie & ArrRowOwner)
    | (Omit<Movie, "radarrId" | "arr_instance_id"> &
        SourceRow & { radarrId: null });

  // The wanted episodes page. `forced_pending` counts episodes with a pending
  // duplicate search; they are not in `data` unless something is also missing.
  type EpisodePage<Row = Episode> = DataWrapperWithTotal<Row> & {
    forced_pending?: number;
  };
}

declare namespace Blacklist {
  type Base = ItemHistoryType & {
    parsed_timestamp: string;
    timestamp: string;
    subs_id: string;
  };

  type SourceRow = MediaSourceOwner & {
    id: number;
    removal_key: string;
    source_id: number | null;
    source_item_id: number | null;
    video_path: string | null;
  };

  type Movie = Base &
    (
      | (MovieIdType & TitleType & ArrRowOwner)
      | (SourceRow & { title: string | null })
    );

  type Episode = Base &
    (
      | (EpisodeTitleType &
          SeriesIdType &
          ArrRowOwner & { episode_number: string })
      | (SourceRow & {
          seriesTitle: string | null;
          episodeTitle: string | null;
          episode_number: string | null;
        })
    );

  type Scope = { includeSources?: boolean; sourceKeys?: MediaSourceKey[] };

  type SourceOption = { key: MediaSourceKey; name: string };

  type Removal =
    | ({ all: true } & Scope)
    | { all: false; form: FormType.DeleteBlacklist }
    | { sourceBlacklistId: number; sourceBlacklistKey: string };
}

declare namespace History {
  type Base = SubtitlePathType &
    TagType &
    MonitoredType &
    Partial<ItemHistoryType> & {
      action: number;
      ai_translated?: boolean;
      machine_translated?: boolean;
      blacklisted: boolean;
      score?: string;
      subs_id?: string;
      parsed_timestamp: string;
      timestamp: string;
      history_id?: number;
      timestamp_iso?: string | null;
      description: string;
      upgradable: boolean;
      matches: string[];
      dont_matches: string[];
    };

  type Movie = History.Base & MovieIdType & TitleType;

  type Episode = History.Base &
    EpisodeIdType &
    EpisodeTitleType & {
      episode_number: string;
    };

  type SourceOwner = {
    origin: "source";
    source_key: MediaSourceKey;
    source_id: number | null;
    source_name: string | null;
    source_kind: Wanted.SourceRow["source_kind"] | null;
  };

  type OriginalEvent = {
    origin: "arr" | "source";
    source_key: MediaSourceKey | null;
    history_id: number;
    timestamp_iso: string | null;
    action: number;
    provider: string | null;
    description: string | null;
  };

  type UpgradeLink = {
    upgradedFromId?: number | null;
    original_id?: number | null;
    original?: OriginalEvent | null;
  };

  type SourceRow = Omit<Base, "monitored" | "description" | "subtitles_path"> &
    SourceOwner &
    UpgradeLink & {
      id: number | null;
      item_id: number | null;
      item_title: string | null;
      group_title: string | null;
      video_path: string | null;
      description: string | null;
      subtitles_path: string | null;
      history_id: number;
    };

  type MovieRow = (Movie & ArrRowOwner & UpgradeLink) | SourceRow;
  type EpisodeRow =
    | (Episode & ArrRowOwner & UpgradeLink)
    | (SourceRow & { episode_number: string | null });

  type PageOptions = {
    includeSources?: boolean;
    sourceKeys?: MediaSourceKey[];
    provider?: string;
    origin?: string;
  };

  type Range = Parameter.Range & { includeEmbedded?: boolean } & PageOptions;
  type Page<T> = DataWrapperWithTotal<T> & { source_keys?: MediaSourceKey[] };

  type StatItem = {
    count: number;
    date: string;
  };

  type Stat = {
    movies: StatItem[];
    series: StatItem[];
    sports?: StatItem[];
    sources?: StatItem[];
  };

  type MetricsTotals = {
    downloads: number;
    series: number;
    movies: number;
    sports: number;
    sources?: number;
    dailyAverage: number;
    /** Local calendar date of the busiest day, or null when nothing matched. */
    peakDate: string | null;
    peakCount: number;
    /** Share of downloads that arrived without anyone clicking search. */
    automaticPct: number;
  };

  type MetricsProvider = {
    provider: string;
    count: number;
    /** Mean match quality, normalised per media type. May exceed 100 on a hash match. */
    avgScorePct: number | null;
  };

  type MetricsReliability = {
    provider: string;
    downloads: number;
    blacklisted: number;
    ratePct: number;
  };

  type MetricsLanguage = { language: string; count: number };
  type MetricsAction = { action: number; count: number };
  /** bucket 0-9 are ten-point bands; 10 is ">= 100%", where hash matches land. */
  type MetricsBucket = { bucket: number; count: number };

  type Metrics = {
    totals: MetricsTotals;
    byProvider: MetricsProvider[];
    /** Null with an action filter set: an exclusion does not record which kind of download it undid. */
    providerReliability: MetricsReliability[] | null;
    byLanguage: MetricsLanguage[];
    byAction: MetricsAction[];
    scoreHistogram: MetricsBucket[];
  };

  type TimeFrameOptions = "week" | "month" | "trimester" | "year";
  type ActionOptions = 1 | 2 | 3;
}

declare namespace Parameter {
  interface Range {
    start: number;
    length: number;
  }
}

declare namespace Plex {
  interface Pin {
    pinId: string;
    code: string;
    clientId: string;
    state: string;
    authUrl: string;
  }

  interface ValidationResult {
    valid: boolean;
    auth_method?: string;
    username?: string;
    email?: string;
    error?: string;
    code?: string;
  }

  interface PinCheckResult {
    authenticated: boolean;
    username?: string;
    email?: string;
    error?: string;
  }

  interface ServerConnection {
    uri: string;
    protocol: string;
    address: string;
    port: number;
    local: boolean;
    available?: boolean;
    latency?: number;
  }

  interface Server {
    name: string;
    machineIdentifier: string;
    connections: ServerConnection[];
    version: string;
    platform: string;
    device: string;
    bestConnection?: ServerConnection | null;
  }

  interface Library {
    key: string;
    title: string;
    type: string;
    count: number;
    agent: string;
    scanner: string;
    language: string;
    uuid: string;
    updatedAt: number;
    createdAt: number;
    locations: string[];
  }

  interface WebhookResult {
    success: boolean;
    message: string;
    webhook_url?: string;
    total_webhooks?: number;
  }

  interface WebhookInfo {
    url: string;
  }

  interface PlexPassSubscription {
    active: boolean;
    has_webhooks_feature: boolean;
    plan: string | null;
  }

  interface WebhookList {
    webhooks: WebhookInfo[];
    count: number;
    plexPassSubscription?: PlexPassSubscription;
  }

  interface AutopulseResult {
    success: boolean;
    message: string;
  }

  interface AutopulseConfig {
    config_yaml: string;
    server_name: string;
    rewrite_detected?: boolean;
    rewrite_suggestion?: string;
    template_info?: string;
  }

  interface AutopulseLibrary {
    key: string;
    title: string;
    type: string;
    locations: string[];
  }
}

interface ManualSearchResponse {
  data: SearchResultType[];
  providers: System.ProviderSearchOutcome[];
}

interface SearchResultType {
  matches: string[];
  dont_matches: string[];
  language: string;
  forced: PythonBoolean;
  hearing_impaired: PythonBoolean;
  orig_score: number;
  provider: string;
  release_info: string[];
  score: number;
  score_without_hash: number;
  subtitle: unknown;
  uploader?: string;
  url?: string;
  ai_translated?: boolean;
  machine_translated?: boolean;
  original_format: PythonBoolean;
}

interface ReleaseInfo {
  current: boolean;
  date: string;
  name: string;
  prerelease: boolean;
  body: string | string[];
  repo?: string;
}

interface SubtitleInfo {
  filename: string;
  episode: number;
  season: number;
}

declare namespace SubtitleContents {
  interface LineTime {
    hours: number;
    minutes: number;
    seconds: number;
    total_seconds: number;
    microseconds: number;
  }

  interface Line {
    index: number;
    content: string;
    proprietary: string;
    start: LineTime;
    end: LineTime;
    // duration: LineTime;
  }

  // interface Contents extends Array<Line> {}
}

type ItemSearchResult = Partial<SeriesIdType> &
  Partial<MovieIdType> & {
    title: string;
    year: string;
    poster: string | null;
    id?: number;
    arr_instance_id?: number;
    /** Present on a sports league. A league has a sport, not a year. */
    sportarrLeagueId?: number;
    sport?: string | null;
  } & (
    | { origin?: "arr"; source_kind?: never }
    | {
        origin: "source";
        source_kind: "show" | "movie" | "league";
        id: number;
        arr_instance_id?: never;
        sonarrSeriesId?: never;
        radarrId?: never;
        sportarrLeagueId?: never;
      }
  );

type BackendError = {
  code: number;
  message: string;
};

declare namespace Api {
  interface CombineRequest {
    languages?: string[];
    format?: "srt" | "ass";
    inputs?: { path: string; language: string }[];
  }

  interface CombineResult {
    status:
      | "built"
      | "skipped"
      | "failed"
      | "batch_complete"
      | "not_found"
      | "queued";
    // A series or league combine is queued as one job and reports through it.
    // null when an identical combine is already queued.
    job_id?: number | null;
    path?: string;
    alignment?: string;
    reason?: string;
    error?: string;
    built?: number;
    skipped?: number;
    failed?: number;
    // Built, but a follow-up step (most often the index refresh) failed. Part
    // of `built`, not a fourth outcome: the file is on disk either way.
    warnings?: number;
    details?: Array<{
      episodeId: number;
      status: string;
      path?: string;
      reason?: string;
      error?: string;
    }>;
  }
}

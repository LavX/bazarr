declare namespace FormType {
  interface ModifyItem {
    id: number[];
    profileid?: (number | null)[];
    whisper_fallback?: (boolean | null)[];
  }

  type SeriesAction = OneSeriesAction | SearchWantedAction | ScanWantedAction;

  type MoviesAction = OneMovieAction | SearchWantedAction | ScanWantedAction;

  interface OneMovieAction {
    action: "search-missing" | "scan-disk" | "sync";
    radarrid: number;
    arr_instance_id?: number;
  }

  interface OneSeriesAction {
    action: "search-missing" | "scan-disk" | "sync";
    seriesid: number;
    arr_instance_id?: number;
  }

  interface SearchWantedAction {
    action: "search-wanted";
    sources?: 1;
  }

  interface ScanWantedAction {
    action: "scan-wanted";
  }

  interface Subtitle {
    language: string;
    hi: boolean;
    forced: boolean;
  }

  interface WhisperTranscribe extends Subtitle {
    translate: boolean;
  }

  interface UploadSubtitle extends Subtitle {
    file: File;
  }

  interface DeleteSubtitle extends Subtitle {
    path: string;
  }

  interface ModifySubtitle {
    /** episodeId, radarrId, or the local sports event or source item id. */
    id: number;
    type: "episode" | "movie" | "sports" | "source";
    /** Client-only check of the source item's current action availability. */
    validateSource?: (readByLanguage?: boolean) => Promise<void>;
    /** Client-only editor language key for the indexed source subtitle. */
    sourceLanguage?: string;
    language: string;
    /** File path. Empty string signals an embedded track, backend extracts it. */
    path: string;
    forced?: PythonBoolean;
    hi?: PythonBoolean;
    original_format?: PythonBoolean;
    reference?: string;
    max_offset_seconds?: string;
    no_fix_framerate?: PythonBoolean;
    gss?: PythonBoolean;
    output_mode?: "overwrite" | "keep_all";
    /** Source language code2; required when path is empty (embedded track). */
    from_language?: string;
    /** Translate only: the one back end of the new translator to run the job on. */
    connection_id?: number;
    /** Translate only: the one engine with no back ends to run the job on. */
    engine_id?: number;
    /** HI flag of the embedded source track (defaults to hi when omitted). */
    from_hi?: PythonBoolean;
    /** Forced flag of the embedded source track (defaults to forced when omitted). */
    from_forced?: PythonBoolean;
    /** Owning Sonarr/Radarr instance id (#156); routes the action to the right server. */
    arr_instance_id?: number;
    /** Codec the embedded track's row shows; Extract to file picks the track by it. */
    codec?: string | null;
    /** 0-based subtitle stream index within the container for embedded tracks. */
    stream_index?: number | null;
  }

  interface DownloadSeries {
    episodePath: string;
    sceneName?: string;
    language: string;
    hi: boolean;
    forced: boolean;
    sonarrSeriesId: number;
    sonarrEpisodeId: number;
    title: string;
  }

  interface AddBlacklist {
    provider: string;
    subs_id: string;
    language: Language.CodeType;
    subtitles_path: string;
    /** Owning Sonarr/Radarr instance id (#156); routes the action to the right server. */
    arr_instance_id?: number;
  }

  interface DeleteBlacklist {
    provider: string;
    subs_id: string;
    /** Owning Sonarr/Radarr instance id (#156); scopes the removal to one instance. */
    arr_instance_id?: number;
  }

  interface ManualDownload {
    language: string;
    hi: PythonBoolean;
    forced: PythonBoolean;
    provider: string;
    subtitle: unknown;
    original_format: PythonBoolean;
  }

  interface AddAnnouncementsDismiss {
    hash: number;
  }

  interface PlexSelectServer {
    machineIdentifier: string;
    name: string;
    uri: string;
    local: boolean;
    connections?: string[];
  }
}

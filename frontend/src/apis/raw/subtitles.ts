import type { QueuedSearch } from "@/utilities/jobs";
import type { SubtitleSyncStatus } from "@/utilities/subtitles";
import BaseApi from "./base";
import client from "./client";
import { withInlineErrors } from "./inlineWrites";

export interface SubtitleContentResponse {
  exists?: boolean;
  content: string;
  encoding: string;
  format: string;
  language: string;
  size: number;
  lastModified: number;
  mediaTitle?: string;
  mediaId?: number;
  mediaUpstreamId?: number;
  episodeId?: number;
  episodeUpstreamId?: number;
  arrInstanceId?: number;
  episodeTitle?: string;
  // Set when the text came out of the video file (?source=embedded): the
  // track's codec and the name Save gives the file next to the video.
  source?: SubtitleSource;
  codec?: string | null;
  fileName?: string;
}

// "embedded" reads the track inside the video file instead of the file on
// disk that shares its language key. Nothing is written until Save.
export type SubtitleSource = "embedded";

export type BatchAction =
  | "sync"
  | "translate"
  | "OCR_fixes"
  | "common"
  | "remove_HI"
  | "remove_tags"
  | "fix_uppercase"
  | "reverse_rtl"
  | "scan-disk"
  | "search-missing"
  | "upgrade"
  | "extract"
  | "ocr";

/** One manual score for a listed subtitle file. */
export interface ScoreOverrideForm {
  type: "movie" | "episode" | "sports";
  /** radarrId, sonarrEpisodeId, or the local sports event id. */
  id: number;
  path: string;
  /** A whole percentage from 0 to 100. */
  score: number;
  arr_instance_id?: number;
}

/** What Extract to file answers: the queued job and the file it will write. */
export interface PinProvisionalSubtitleForm {
  media_type: "movie" | "episode" | "sports" | "source";
  media_id: number;
  arr_instance_id?: number | null;
  language?: string;
  path?: string;
}

export interface EmbeddedExtractResult {
  job_id: number | null;
  path: string;
}

export interface BatchItem {
  // "sports" names an event, as it does everywhere else in the sports code,
  // and "sportsLeague" names a league the way "series" names a show.
  type: "episode" | "movie" | "series" | "sports" | "sportsLeague";
  sonarrSeriesId?: number;
  sonarrEpisodeId?: number;
  radarrId?: number;
  // Local ids, not upstream ones: sports rows are addressed by primary key.
  sportsEventId?: number;
  sportsLeagueId?: number;
  // Owning Sonarr/Radarr/Sportarr instance id (#156) so the batch routes per
  // instance. Required for sports: a sports path mapping is always per
  // instance, with no global mapping to fall back on.
  arr_instance_id?: number;
}

export interface BatchOptions {
  maxOffsetSeconds?: number;
  noFixFramerate?: boolean;
  gss?: boolean;
  forceResync?: boolean;
  outputMode?: "overwrite" | "keep_all";
  fromLang?: string;
  toLang?: string;
  /** Translate only: the one back end of the new translator every item runs on. */
  connectionId?: number;
  /** Translate only: the one engine with no back ends every item runs on. */
  engineId?: number;
}

export interface SubtitleTrashEntry {
  id: number;
  original_path: string;
  filename: string;
  media_path: string;
  media_type:
    | "series"
    | "movie"
    | "sports"
    | "source_series"
    | "source_movie"
    | "source_sports";
  arr_instance_id: number | null;
  sonarr_series_id: number | null;
  sonarr_episode_id: number | null;
  radarr_id: number | null;
  sports_event_id: number | null;
  source_item_id: number | null;
  language: string;
  forced: boolean;
  hi: boolean;
  action_type:
    | "manual_delete"
    | "blacklist_delete"
    | "upgrade_replace"
    | "undo_replace"
    | "cleanup";
  size_bytes: number;
  deleted_at: string | null;
  expires_at: string | null;
}

export interface SubtitleTrashPage {
  data: SubtitleTrashEntry[];
  total: number;
  total_size_bytes: number;
}

export interface SubtitleTrashRestoreResult {
  restored: boolean;
  id: number;
  path: string;
  original_path: string;
  media_type: string;
  language: string;
}

export interface SubtitleTrashPurgeResult {
  purged: number;
  freed_bytes: number;
}

/* eslint-disable camelcase -- backend API contract */
interface BatchPayload {
  max_offset_seconds?: number;
  no_fix_framerate?: boolean;
  gss?: boolean;
  force_resync?: boolean;
  output_mode?: "overwrite" | "keep_all";
  from_lang?: string;
  to_lang?: string;
  connection_id?: number;
  engine_id?: number;
}

function toBatchPayload(options: BatchOptions): BatchPayload {
  return {
    max_offset_seconds: options.maxOffsetSeconds,
    no_fix_framerate: options.noFixFramerate,
    gss: options.gss,
    force_resync: options.forceResync,
    output_mode: options.outputMode,
    from_lang: options.fromLang,
    to_lang: options.toLang,
    connection_id: options.connectionId,
    engine_id: options.engineId,
  };
}
/* eslint-enable camelcase */

export interface BatchResponse {
  queued: number;
  skipped: number;
  errors: string[];
  job_id?: number;
}

interface UpgradableMovieKey {
  radarrId: number;
  arr_instance_id?: number | null;
}

interface UpgradableSeriesKey {
  sonarrSeriesId: number;
  arr_instance_id?: number | null;
}

export interface UpgradableSportsKey {
  sportsLeagueId: number;
  arr_instance_id?: number | null;
}

export interface UpgradableResponse {
  movies: number[];
  series: number[];
  sports?: number[];
  movieKeys?: UpgradableMovieKey[];
  seriesKeys?: UpgradableSeriesKey[];
  sportsKeys?: UpgradableSportsKey[];
}

export type HiddenTrackMediaType = "movie" | "episode" | "sports" | "source";

export interface EmbeddedHiddenTrack {
  media_type: HiddenTrackMediaType;
  /** Local id of the movie, episode or sports event. */
  media_id: number;
  arr_instance_id: number | null;
  /** The stored key, such as "en" or "en:hi". */
  language: string;
  code2: string;
  name: string;
  hi: boolean;
  forced: boolean;
  codec: string | null;
  stream_index?: number | null;
  hidden_at: string | null;
}

export interface EmbeddedTrackForm {
  media_type: HiddenTrackMediaType;
  media_id: number;
  arr_instance_id?: number | null;
  language: string;
  hi: PythonBoolean;
  forced: PythonBoolean;
  stream_index?: number | null;
}

export interface TrackLanguage {
  code2: string;
  name: string;
  hi: boolean;
  forced: boolean;
}

/** The stored Wanted and subtitle results after a hide re-indexes the title. */
export interface HideTrackResult {
  /** Legacy flag for a missing variant of the same language and forced status after the hide. */
  wanted: boolean;
  /** Legacy list of remaining standalone subtitles of the same language and forced status. */
  covered_by: (TrackLanguage & { embedded: boolean })[];
  hidden: TrackLanguage;
  /** The variants added to Wanted by the re-index. */
  newly_wanted: TrackLanguage[];
  /** Variants of the hidden track's language that were already in Wanted and remain there. */
  still_wanted: TrackLanguage[];
  /** Other standalone subtitles of the hidden track's language that remain indexed. */
  remaining_subtitles: (TrackLanguage & { embedded: boolean })[];
  /** Remaining subtitles counted toward coverage with the same actual forced status. */
  covering_subtitles: (TrackLanguage & { embedded: boolean })[];
}

/**
 * How many ids one listing request carries. A series or league page can hold
 * over a thousand, and each adds about 21 characters to the URL: 400 already
 * pass the 8 KB request line a stock nginx reverse proxy accepts.
 */
export const HIDDEN_TRACKS_BATCH = 100;

export interface ArchiveExtractedFile {
  name: string;
  // base64-encoded file content
  content: string;
}

export interface ArchiveExtractResponse {
  files: ArchiveExtractedFile[];
  count: number;
}

// One place mapping a media type to its subtitle route segment. It used to be
// an inline "episode ? episodes : movies" in each caller, which silently sent
// a sports event to the movies route.
type SubtitleMediaType = "episode" | "movie" | "sports" | "source";

const SUBTITLE_ROUTE_BASE: Record<SubtitleMediaType, string> = {
  episode: "episodes",
  movie: "movies",
  sports: "sports/events",
  source: "sources/items",
};

function subtitleRouteBase(mediaType: string): string {
  if (
    mediaType === "episode" ||
    mediaType === "movie" ||
    mediaType === "sports" ||
    mediaType === "source"
  ) {
    return SUBTITLE_ROUTE_BASE[mediaType];
  }
  throw new Error(`Unsupported subtitle media type: ${mediaType}`);
}

class SubtitlesApi extends BaseApi {
  constructor() {
    super("/subtitles");
  }

  // Upload a compressed archive (.zip/.rar/.7z) and get back the contained
  // subtitle files (non-subtitle entries discarded) so they can be added to
  // the manual-upload flow. See LavX/bazarr issue #233.
  async extractArchive(file: File): Promise<ArchiveExtractResponse> {
    const response = await this.post<ArchiveExtractResponse>("/archive", {
      file,
    });
    return response.data;
  }

  async getRefTracksByEpisodeId(
    subtitlesPath: string,
    sonarrEpisodeId: number,
    arrInstanceId?: number,
  ) {
    const response = await this.get<DataWrapper<Item.RefTracks>>("", {
      subtitlesPath,
      sonarrEpisodeId,
      arr_instance_id: arrInstanceId,
    });
    return response.data;
  }

  async getRefTracksByMovieId(
    subtitlesPath: string,
    radarrMovieId?: number | undefined,
    arrInstanceId?: number,
  ) {
    const response = await this.get<DataWrapper<Item.RefTracks>>("", {
      subtitlesPath,
      radarrMovieId,
      arr_instance_id: arrInstanceId,
    });
    return response.data;
  }

  async getRefTracksBySportsEventId(
    subtitlesPath: string,
    sportsEventId: number,
    arrInstanceId?: number,
  ) {
    const response = await this.get<DataWrapper<Item.RefTracks>>("", {
      subtitlesPath,
      sportsEventId,
      arr_instance_id: arrInstanceId,
    });
    return response.data;
  }

  async getRefTracksBySourceItemId(
    subtitlesPath: string,
    sourceItemId: number,
  ) {
    const response = await this.get<DataWrapper<Item.RefTracks>>("", {
      subtitlesPath,
      sourceItemId,
    });
    return response.data;
  }

  async info(names: string[]) {
    const response = await this.get<DataWrapper<SubtitleInfo[]>>(`/info`, {
      filenames: names,
    });
    return response.data;
  }

  async modify(action: string, form: FormType.ModifySubtitle) {
    const { validateSource, ...payload } = form;
    delete payload.sourceLanguage;
    if (form.type === "source") {
      await validateSource?.(action.startsWith("two_point_fit("));
    }
    const write = () =>
      this.patch<QueuedSearch | undefined>("", payload, {
        action,
      });
    const response = await (form.type === "source"
      ? withInlineErrors(write)
      : write());
    return response.data;
  }

  /**
   * Pin a score from 0 to 100 on one listed subtitle file. The id follows
   * the media type, as in a modify form.
   */
  async setScoreOverride(form: ScoreOverrideForm) {
    await this.post("/score-override", {
      subtitlesPath: form.path,
      score: form.score,
      radarrMovieId: form.type === "movie" ? form.id : undefined,
      sonarrEpisodeId: form.type === "episode" ? form.id : undefined,
      sportsEventId: form.type === "sports" ? form.id : undefined,
      // eslint-disable-next-line camelcase
      arr_instance_id: form.arr_instance_id,
    });
  }

  /** Extract an embedded track to a file next to the video, as a queued job. */
  async extractEmbedded(
    form: FormType.ModifySubtitle,
  ): Promise<EmbeddedExtractResult> {
    const payload = { ...form };
    delete payload.validateSource;
    delete payload.sourceLanguage;
    const response = await this.patch<EmbeddedExtractResult>("", payload, {
      action: "extract",
    });
    return response.data;
  }

  /** Read an embedded image-based track into an SRT next to the video, as a queued job. */
  async ocrEmbedded(
    form: FormType.ModifySubtitle,
  ): Promise<EmbeddedExtractResult> {
    const payload = { ...form };
    delete payload.validateSource;
    delete payload.sourceLanguage;
    const response = await this.patch<EmbeddedExtractResult>("", payload, {
      action: "ocr",
    });
    return response.data;
  }

  async batch(
    items: BatchItem[],
    action: BatchAction,
    options?: BatchOptions,
  ): Promise<BatchResponse> {
    const response = await this.postRaw<BatchResponse>("/batch", {
      items,
      action,
      options: options ? toBatchPayload(options) : undefined,
    });
    return response.data;
  }

  async upgradable(): Promise<UpgradableResponse> {
    const response = await this.get<UpgradableResponse>("/upgradable");
    return response;
  }

  async downloadFile(
    mediaType: "episode" | "movie" | "sports",
    mediaId: number,
    language: string,
    arrInstanceId?: number,
    source?: SubtitleSource,
    codec?: string,
    streamIndex?: number,
  ) {
    // language is the viewer/editor language key ("en", "en:hi", ...).
    // mediaId is the upstream id for episodes and movies, the local event id
    // for sports. source "embedded" streams the track inside the video, and
    // codec/streamIndex pick between tracks that share one language key.
    const base = SUBTITLE_ROUTE_BASE[mediaType];
    return client.axios.get<Blob>(
      `/${base}/${mediaId}/subtitles/${encodeURIComponent(language)}/download`,
      {
        params: {
          // eslint-disable-next-line camelcase
          arr_instance_id: arrInstanceId,
          source,
          codec,
          // eslint-disable-next-line camelcase
          stream_index: streamIndex,
        },
        responseType: "blob",
      },
    );
  }

  async getContent(
    mediaType: string,
    mediaId: number,
    language: string,
    arrInstanceId?: number,
    source?: SubtitleSource,
    codec?: string,
    streamIndex?: number,
    subtitlesPath?: string,
  ) {
    const base = subtitleRouteBase(mediaType);
    const url = `/${base}/${mediaId}/subtitles/${encodeURIComponent(language)}/content`;
    const response = await client.axios.get<SubtitleContentResponse>(url, {
      // undefined params are dropped, so a file read is unchanged.
      params: {
        // eslint-disable-next-line camelcase
        arr_instance_id: arrInstanceId,
        source,
        codec,
        // eslint-disable-next-line camelcase
        stream_index: streamIndex,
        // eslint-disable-next-line camelcase
        subtitles_path: subtitlesPath,
      },
    });
    return {
      data: response.data,
      etag: response.headers["etag"] as string | undefined,
    };
  }

  async saveContent(
    mediaType: string,
    mediaId: number,
    language: string,
    content: string,
    encoding: string,
    etag?: string,
    arrInstanceId?: number,
    subtitlesPath?: string,
  ) {
    const base = subtitleRouteBase(mediaType);
    const url = `/${base}/${mediaId}/subtitles/${encodeURIComponent(language)}/content`;
    const headers: Record<string, string> = {};
    if (etag) {
      headers["If-Match"] = etag;
    }
    const response = await client.axios.put(
      url,
      { content, encoding },
      {
        headers,
        params: {
          arr_instance_id: arrInstanceId,
          subtitles_path: subtitlesPath,
        },
      },
    );
    return { etag: response.headers["etag"] as string | undefined };
  }

  async promoteSyncOutput(
    mediaType: string,
    mediaId: number,
    targetLanguage: string,
    sourceLanguage: string,
    arrInstanceId?: number,
  ) {
    const base = subtitleRouteBase(mediaType);
    const url = `/${base}/${mediaId}/subtitles/${encodeURIComponent(targetLanguage)}/promote`;
    const response = await client.axios.post<{
      sourceLanguage: string;
      targetLanguage: string;
      targetPath: string;
    }>(url, { sourceLanguage }, { params: { arr_instance_id: arrInstanceId } });
    return response.data;
  }

  async getSyncStatus(
    mediaType: string,
    mediaId: number,
    language: string,
    arrInstanceId?: number,
  ): Promise<SubtitleSyncStatus> {
    const base = subtitleRouteBase(mediaType);
    const url = `/${base}/${mediaId}/subtitles/${encodeURIComponent(language)}/sync-status`;
    const response = await client.axios.get<SubtitleSyncStatus>(url, {
      params: { arr_instance_id: arrInstanceId },
    });
    return response.data;
  }

  async createSubtitle(
    mediaType: string,
    mediaId: number,
    content: string,
    language: string,
    format: string,
    forced: boolean,
    hi: boolean,
    arrInstanceId?: number,
    overwrite = false,
  ) {
    if (mediaType === "source") {
      throw new Error("Creating subtitles for source items is not supported");
    }
    const base = subtitleRouteBase(mediaType);
    // /sports/events/<id>/subtitles is the indexer's own POST, so creating a
    // subtitle there needs its own path rather than a second handler on that one.
    const suffix = mediaType === "sports" ? "subtitles/create" : "subtitles";
    const url = `/${base}/${mediaId}/${suffix}`;
    const response = await client.axios.post<{
      path: string;
      language: string;
    }>(
      url,
      {
        content,
        language,
        format,
        forced,
        hi,
        // Only after the user confirmed the overwrite dialog: the server
        // then replaces the file it refused with a 409 a moment ago.
        ...(overwrite ? { overwrite: true } : {}),
      },
      {
        params: { arr_instance_id: arrInstanceId },
      },
    );
    return response.data;
  }

  async hiddenTracks(
    mediaType: HiddenTrackMediaType,
    mediaIds: number[],
  ): Promise<EmbeddedHiddenTrack[]> {
    const batches: number[][] = [];
    for (let at = 0; at < mediaIds.length; at += HIDDEN_TRACKS_BATCH) {
      batches.push(mediaIds.slice(at, at + HIDDEN_TRACKS_BATCH));
    }
    const responses = await Promise.all(
      batches.map((batch) =>
        this.get<DataWrapper<EmbeddedHiddenTrack[]>>(
          "/embedded-hidden",
          // eslint-disable-next-line camelcase
          { media_type: mediaType, media_id: batch },
        ),
      ),
    );
    return responses.flatMap((response) => response.data);
  }

  async hideTrack(form: EmbeddedTrackForm): Promise<HideTrackResult> {
    const response = await this.post<DataWrapper<HideTrackResult>>(
      "/embedded-hidden",
      form,
    );
    return response.data.data;
  }

  async unhideTrack(form: EmbeddedTrackForm) {
    await this.delete("/embedded-hidden", form);
  }

  async pinProvisionalSubtitle(
    form: PinProvisionalSubtitleForm,
  ): Promise<{ pinned: boolean }> {
    const response = await this.post<{ pinned: boolean }>(
      "/provisional/pin",
      form,
    );
    return response.data;
  }

  async contents(subtitlePath: string) {
    const response = await this.get<DataWrapper<SubtitleContents.Line[]>>(
      "/contents",
      {
        subtitlePath,
      },
    );
    return response.data;
  }

  async listTrash(params?: {
    start?: number;
    length?: number;
    media_type?: string;
    action_type?: string;
    search?: string;
  }): Promise<SubtitleTrashPage> {
    return this.get<SubtitleTrashPage>("/trash", params);
  }

  async restoreTrash(
    trashId: number,
    overwrite = false,
  ): Promise<SubtitleTrashRestoreResult> {
    const response = await this.postRaw<SubtitleTrashRestoreResult>(
      `/trash/${trashId}/restore`,
      { overwrite },
    );
    return response.data;
  }

  async deleteTrash(
    trashId: number,
  ): Promise<{ deleted: boolean; id: number; freed_bytes: number }> {
    const response = await this.delete<{
      deleted: boolean;
      id: number;
      freed_bytes: number;
    }>(`/trash/${trashId}`);
    return response.data;
  }

  async purgeTrash(
    mode: "expired" | "all" = "expired",
  ): Promise<SubtitleTrashPurgeResult> {
    const response = await this.postRaw<SubtitleTrashPurgeResult>(
      "/trash/purge",
      {
        mode,
      },
    );
    return response.data;
  }
}

const subtitlesApi = new SubtitlesApi();
export default subtitlesApi;

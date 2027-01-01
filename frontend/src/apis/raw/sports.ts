/* eslint-disable camelcase */
import type { QueuedSearch } from "@/utilities/jobs";
import type { SubtitleSyncStatus } from "@/utilities/subtitles";
import BaseApi from "./base";
import client from "./client";

export interface SportsSourceFields {
  origin?: "arr" | "source";
  source_key?: MediaSourceKey;
  source_name?: string | null;
  source_kind?: MediaSourceKind | null;
  source_id?: number | null;
  source_library_id?: number;
  identity_state?: Wanted.SourceRow["identity_state"];
  source_item_id?: number | null;
  source_group_id?: number | null;
}

export interface SportsLeague extends SportsSourceFields {
  id: number;
  arr_instance_id: number;
  sportarrLeagueId: number;
  externalId: string | null;
  title: string;
  sortTitle: string | null;
  overview: string | null;
  path: string | null;
  poster: string | null;
  fanart: string | null;
  sport: string | null;
  monitored: boolean;
  tags: string[];
  audio_language: string[];
  profileId: number | null;
  eventCount: number;
  eventFileCount: number;
  /** Events whose missing_subtitles list is non-empty, aggregated in the
   * leagues query. The league list renders it only when non-zero. */
  missingLanguageCount: number;
}

export interface SportsEventReference extends SportsSourceFields {
  id: number;
  arr_instance_id: number;
  league_id: number;
  sportarrEventId: number;
  file_id: number;
  partNumber: number | null;
  partName: string | null;
  season: number | null;
  episode: number | null;
  path: string;
}

export interface SportsEvent extends SportsEventReference {
  sceneName?: string;
  title: string;
  /** Tags inherited from the owning Sportarr league, included on wanted rows. */
  tags?: string[];
  eventDate: string | null;
  broadcastDate: string | null;
  hasFile: boolean;
  /** The real monitored state synced from Sportarr; gates automatic search.
   * Not the same as hasFile, which the events serializer always sets true. */
  monitored: boolean;
  mapped_path: string;
  file_size: number;
  profileId: number | null;
  /** Audio languages the indexer read off the file, as bare codes. */
  audio_language: string[];
  /** An embedded track carries codec, title, and 0-based stream_index in slots
   * 3..5; legacy rows and external files carry fewer elements. */
  subtitles: [
    language: string,
    path: string | null,
    size: number | null,
    codec?: string | null,
    title?: string | null,
    stream_index?: number | null,
  ][];
  missing_subtitles: string[];
  sync_status?: Record<string, SubtitleSyncStatus>;
  /** Current manual percentages, keyed by the exact indexed subtitle path. */
  manual_subtitle_scores?: Record<string, number>;
  whisper_fallback?: boolean | null;
  effective_whisper_fallback?: boolean;
}

export interface SportsPublication {
  published: boolean;
  status: "published" | "published_with_warnings";
  processing: "not_started" | "completed" | "failed" | "cancelled";
  artifact: "not_started" | "completed" | "failed" | "cancelled";
  history: "not_started" | "committed" | "failed" | "uncertain";
  index:
    | "not_attempted"
    | "completed"
    | "failed"
    | "cancelled"
    | "owner_changed";
  refresh_attempts: number;
  refresh_queued: false;
  failed_phase: string | null;
  cancelled: boolean;
  message: string;
}
/**
 * A manual download is queued as a backend job, like the library's. The
 * publication outcome is the job's result, and a failure fails the job.
 */
export interface SportsDownloadResult {
  job_id: number | null;
}

export interface SportsRecord extends SportsSourceFields {
  id: number;
  removal_key?: string;
  arr_instance_id: number;
  league_id: number;
  event_id: number;
  title: string;
  /** The event's season and episode, as the events listing sends them. */
  season?: number | null;
  episode?: number | null;
  /** The part of the event this row names ("Part N" when unnamed), so two
   * parts of one event are distinguishable in a listing. */
  partNumber?: number | null;
  partName?: string | null;
  /** Relative form for the column, as the episodes and movies endpoints send. */
  timestamp: string | null;
  /** Exact date, shown in the column's popover. */
  parsed_timestamp?: string | null;
  language: string | null;
  provider: string | null;
  subs_id: string | null;
  action?: number;
  ai_translated?: boolean;
  machine_translated?: boolean;
  description?: string;
  score?: number | null;
  score_out_of?: number | null;
  subtitles_path?: string | null;
  /** True when this release is in the sports exclusion table for its owner. */
  blacklisted?: boolean;
  /** The upgrade run's display-level check; it refines this before acting. */
  upgradable?: boolean;
  /** Parsed criteria the release matched, as the other history endpoints send.
   * The stored columns are Python-repr strings; the endpoint parses them. */
  matches?: string[];
  /** Parsed criteria the release did not match. */
  dont_matches?: string[];
}
export interface SportsJob {
  queued: boolean;
  job_id: number | null;
  /** The backend run that owns the job, which ids restart with. */
  session?: string;
  message: string;
}
export interface SportsJobStatus {
  job_id: number;
  arr_instance_id: number;
  status: "pending" | "running" | "completed" | "failed" | "cancelled";
  cancelled: boolean;
  message: string;
  result: {
    message?: string;
    file_status?: "deleted" | "absent" | "preserved";
    replacement?: { message?: string };
    data?: {
      status?: string;
      message?: string;
      downloads?: number;
      publication?: SportsPublication;
      cancelled?: boolean;
    }[];
  } | null;
}
export interface SportsFilters {
  includeSources?: boolean;
  sourceKeys?: MediaSourceKey[];
  owner?: number;
  eventId?: number;
  /** Restrict to one league's events; the league toolbox History button sets it. */
  leagueId?: number;
  language?: string;
  provider?: string;
  origin?: string;
  action?: string;
  page?: number;
  /** Include Embedded Source (action 7) history rows; hidden by default. */
  includeEmbedded?: boolean;
}

class SportsApi extends BaseApi {
  constructor() {
    super("/sports");
  }
  jobStatus(id: number, owner: number) {
    return this.get<SportsJobStatus>(`/jobs/${id}`, { arr_instance_id: owner });
  }
  // start/length rather than a page number, which is the contract every other
  // paginated endpoint speaks and what usePaginationQuery sends. length -1 asks
  // for the whole list, which the shared views use for library-wide filtering.
  activity(
    kind: "wanted" | "history" | "blacklist",
    filters: SportsFilters,
    start = 0,
    length = 100,
  ) {
    return this.get<{ data: (SportsEvent | SportsRecord)[]; total: number }>(
      `/${kind}`,
      {
        sources: filters.includeSources ? 1 : undefined,
        "source_key[]": filters.sourceKeys,
        arr_instance_id: filters.owner,
        event_id: filters.eventId,
        league_id: filters.leagueId,
        language: filters.language || undefined,
        provider: filters.provider || undefined,
        origin: filters.origin || undefined,
        action: filters.action || undefined,
        include_embedded: filters.includeEmbedded || undefined,
        start,
        length,
      },
    );
  }
  async runAction(path: string, owner: number, language?: string) {
    return (
      await this.postRaw<SportsJob>(path, {
        arr_instance_id: owner,
        // Only when asked for: omitted, the event-wide search is unchanged.
        ...(language ? { language } : {}),
      })
    ).data;
  }
  excludeSourceHistory(
    historyId: number,
    row: {
      source_id: number;
      source_item_id: number;
      provider: string;
      subs_id: string;
      language: string;
    },
  ) {
    return this.postRaw(`/history/${historyId}/blacklist`, row, {
      sources: 1,
      origin: "source",
    });
  }

  async removeExclusion(owner: number, id?: number) {
    return (
      await this.delete<{ removed: boolean | number }>(
        id ? `/blacklist/${id}` : "/blacklist",
        undefined,
        { arr_instance_id: owner },
      )
    ).data;
  }
  async removeSourceExclusion(
    scope:
      | { id: number; removalKey: string }
      | { sourceKey: MediaSourceKey }
      | { all: true },
  ) {
    if ("sourceKey" in scope && !scope.sourceKey.startsWith("source:"))
      throw new Error("Select a source first");
    const entry = "id" in scope;
    return (
      await this.delete<{ removed: boolean | number }>(
        entry ? `/blacklist/${scope.id}` : "/blacklist",
        undefined,
        entry
          ? {
              sources: 1,
              origin: "source",
              source_blacklist_key: scope.removalKey,
            }
          : {
              sources: 1,
              "source_key[]":
                "sourceKey" in scope ? [scope.sourceKey] : undefined,
            },
      )
    ).data;
  }

  async sourceWanted(sourceKeys: MediaSourceKey[]) {
    if (
      sourceKeys.length === 0 ||
      sourceKeys.some((key) => !key.startsWith("source:"))
    ) {
      throw new Error("Select at least one source");
    }
    return (
      await this.postRaw<SportsJob>(
        "/wanted",
        {},
        { sources: 1, "source_key[]": sourceKeys },
      )
    ).data;
  }
  list(owner?: number, start = 0, length = 100, filters: SportsFilters = {}) {
    return this.get<{ data: SportsLeague[]; total: number }>("/leagues", {
      sources: filters.includeSources ? 1 : undefined,
      "source_key[]": filters.sourceKeys,
      arr_instance_id: owner,
      start,
      length,
    });
  }
  getOne(id: number, owner?: number) {
    return this.get<SportsLeague>(`/leagues/${id}`, { arr_instance_id: owner });
  }
  events(id: number, owner: number, start = 0, length = 100) {
    return this.get<{ data: SportsEvent[]; total: number }>(
      `/leagues/${id}/events`,
      {
        arr_instance_id: owner,
        start,
        length,
      },
    );
  }
  assignProfile(id: number, owner: number, profileId: number | null) {
    return this.patchRaw(`/leagues/${id}`, {
      arr_instance_id: owner,
      profileId,
    });
  }
  /** One request for a whole selection, in a single backend transaction. */
  assignProfiles(
    assignments: { id: number; owner: number; profileId: number | null }[],
  ) {
    return this.postRaw("/leagues/profiles", {
      id: assignments.map((item) => item.id),
      arr_instance_id: assignments.map((item) => item.owner),
      profileId: assignments.map((item) => item.profileId),
    });
  }
  sync(owner: number) {
    return this.postRaw("/leagues/sync", { arr_instance_id: owner });
  }
  /**
   * Queue the manual search for a sports event as a job. The rows are the
   * job's result, read once it finishes.
   */
  async searchSubtitles(
    event: Pick<SportsEventReference, "id" | "arr_instance_id">,
    language: string,
    hi: boolean,
    forced: boolean,
  ): Promise<QueuedSearch> {
    const response = await this.postRaw<QueuedSearch>(
      `/events/${event.id}/search`,
      {
        arr_instance_id: event.arr_instance_id,
        language,
        hi,
        forced,
      },
    );
    return response.data;
  }
  async downloadSubtitle(
    event: Pick<SportsEventReference, "id" | "arr_instance_id">,
    candidate: SearchResultType,
  ) {
    const response = await this.postRaw<SportsDownloadResult>(
      `/events/${event.id}/download`,
      {
        arr_instance_id: event.arr_instance_id,
        candidate,
      },
    );
    return response.data;
  }
  // Removing a subtitle Bazarr placed on an event. DELETE on the indexer's own
  // path, which owns it: a second Resource registered there would shadow the
  // index POST.
  async removeSubtitle(
    id: number,
    owner: number,
    form: { language: string; path: string; hi?: boolean; forced?: boolean },
  ) {
    // client.axios directly rather than the BaseApi helper: that one encodes
    // its body as FormData, and this route reads a JSON object.
    await client.axios.delete(`/sports/events/${id}/subtitles`, {
      data: { arr_instance_id: owner, ...form },
    });
  }

  // Zip of a league's external subtitle files, optionally narrowed to one
  // season and/or one base language. The counterpart of the series route; a
  // sports season is the year rather than a run of a show.
  downloadSubtitlesArchive(
    leagueId: number,
    options: {
      season?: number;
      language?: string;
      arrInstanceId?: number;
    } = {},
  ) {
    return client.axios.get<Blob>(
      `/sports/leagues/${leagueId}/subtitles/download`,
      {
        params: {
          season: options.season,
          language: options.language,

          arr_instance_id: options.arrInstanceId,
        },
        responseType: "blob",
      },
    );
  }

  // Multipart upload for one event. Its own path: /events/<id>/subtitles is
  // the indexer's POST, and a second Resource there would shadow it.
  async uploadSubtitle(
    eventId: number,
    owner: number,
    form: { file: File; language: string; hi: boolean; forced: boolean },
  ) {
    await this.post(`/events/${eventId}/subtitles/upload`, {
      ...form,

      arr_instance_id: owner,
    });
  }

  indexSubtitles(id: number, owner: number) {
    return this.postRaw<SportsEvent>(`/events/${id}/subtitles`, {
      arr_instance_id: owner,
    });
  }

  setWhisperFallback(
    eventId: number,
    whisperFallback: boolean | null,
    owner?: number,
  ) {
    return this.patchRaw(`/events/${eventId}`, {
      whisper_fallback: whisperFallback,
      ...(owner !== undefined ? { arr_instance_id: owner } : {}),
    });
  }

  async transcribeWithWhisper(
    event: Pick<SportsEventReference, "id" | "arr_instance_id">,
    form: FormType.WhisperTranscribe,
  ): Promise<SportsJob> {
    const response = await this.postRaw<SportsJob>(
      `/events/${event.id}/whisper`,
      {
        arr_instance_id: event.arr_instance_id,
        ...form,
      },
    );
    return response.data;
  }
}
export default new SportsApi();

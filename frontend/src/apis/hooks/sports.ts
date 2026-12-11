import { useSearchParams } from "react-router";
import { showNotification } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { isAxiosError } from "axios";
import { usePaginationQuery } from "@/apis/queries/hooks";
import { QueryKeys } from "@/apis/queries/keys";
import sports, {
  SportsEvent,
  SportsEventReference,
  SportsFilters,
  SportsJobStatus,
  SportsLeague,
  SportsRecord,
  SportsSourceFields,
} from "@/apis/raw/sports";
import { isSameRun } from "@/utilities/jobs";
import { useArrKindAvailability } from "./arrInstances";
import { refreshWhenJobFinishes } from "./jobWatch";
import {
  mediaSourcesKey,
  useSourceAvailability,
  useSourceFilter,
} from "./mediaSources";
import { useSystemJobs } from "./system";

export function useSportsAvailability() {
  const arr = useArrKindAvailability("sportarr");
  const { availability, isLoading } = useSourceAvailability();
  const sources = availability?.sports;
  const enabled = arr.enabled || sources?.browsable === true;
  return {
    arrEnabled: arr.enabled,
    instances: arr.enabled ? arr.instances : [],
    enabled,
    sourceBrowsable: sources?.browsable === true,
    sourceSearchable: sources?.searchable === true,
    sourceActivity: sources?.browsable === true || sources?.retained === true,
    activity: enabled || sources?.retained === true,
    searchable: arr.enabled || sources?.searchable === true,
    isLoading: arr.isLoading || (!arr.enabled && isLoading),
  };
}

export function useSportsActivityScope(includeRetainedSources = false) {
  const [params] = useSearchParams();
  const scope = useSourceFilter("sports", "sportarr", {
    includeDisabledSources: true,
    includeRetainedSources,
    clearOnChange: ["event_id", "league"],
  });
  const legacy = params.get("instance");
  const owner = legacy
    ? Number(legacy)
    : scope.selected?.startsWith("arr:")
      ? Number(scope.selected.slice(4))
      : undefined;
  return { ...scope, owner };
}

export function sportsRowOwner(
  row: SportsSourceFields & { arr_instance_id: number | null },
): ArrRowOwner | MediaSourceOwner {
  return row.origin === "source" && row.source_key
    ? {
        origin: "source",
        source_key: row.source_key,
        source_name: row.source_name ?? null,
        source_kind: row.source_kind,
      }
    : { arr_instance_id: row.arr_instance_id ?? undefined };
}

export function sportsActivityLink(
  row: SportsSourceFields & {
    arr_instance_id: number | null;
    league_id: number;
  },
) {
  return row.origin === "source"
    ? row.source_group_id
      ? `/sports/source/${row.source_group_id}`
      : undefined
    : `/sports/${row.league_id}?instance=${row.arr_instance_id}`;
}
// A league in the shape the shared ItemView table expects, so Sports renders
// through the same component as Series and Movies instead of a bespoke grid.
// The sports API sends audio_language as names collected from owned events and
// omits the fields Item.Base carries for an arr-managed title, so the gap is
// filled here rather than by widening the shared type for one caller.
export type SportsLeagueRow = Omit<
  SportsLeague,
  "audio_language" | "tags" | "path" | "poster" | "fanart" | "overview"
> &
  Item.Base;

export function toSportsLeagueRow(
  league: SportsLeague,
  nameToCode: ReadonlyMap<string, string> = EMPTY_AUDIO_LANGUAGE_MAP,
): SportsLeagueRow {
  return {
    ...league,
    // ItemOverview reads item.tags.length unguarded, so a league synced
    // without tags would crash the whole detail page.
    tags: league.tags ?? [],
    path: league.path ?? "",
    poster: league.poster ?? "",
    fanart: league.fanart ?? "",
    overview: league.overview ?? "",
    imdbId: "",
    alternativeTitles: [],
    year: "",
    audio_language: (league.audio_language ?? []).map((name) => ({
      code2: nameToCode.get(name) ?? name,
      name,
    })),
  };
}

// The table-backed leagues query. Paginates through the same start/length
// contract the series and movies endpoints use, so usePaginationQuery drives it
// unchanged.
export function useSportsLeaguesPagination(
  fetchAll = false,
  nameToCode: ReadonlyMap<string, string> = EMPTY_AUDIO_LANGUAGE_MAP,
  filters: SportsFilters = {},
) {
  const { instances, enabled } = useSportsAvailability();
  return usePaginationQuery(
    [
      QueryKeys.Sports,
      "leagues",
      filters,
      instances.map((instance) => instance.id),
      Array.from(nameToCode.entries()).sort(([a], [b]) => a.localeCompare(b)),
    ],
    async (param) => {
      const response = await sports.list(
        undefined,
        param.start,
        param.length,
        filters,
      );
      return {
        data: response.data.map((league) =>
          toSportsLeagueRow(league, nameToCode),
        ),
        total: response.total,
      };
    },
    false,
    // The library page filters by title, audio language and instance on the
    // client, over query.data only. Without fetch-all those filters silently
    // searched one page, exactly as the Series and Movies pages would if they
    // did not request every row while a filter is active.
    fetchAll,
    enabled,
  );
}

export function useSportsLeagues(owner?: number, page = 1) {
  const { arrEnabled, instances } = useSportsAvailability();
  return useQuery({
    queryKey: [
      QueryKeys.Sports,
      "leagues",
      owner,
      page,
      instances.map((instance) => instance.id),
    ],
    queryFn: () => sports.list(owner, (page - 1) * 100),
    enabled:
      arrEnabled &&
      (owner === undefined ||
        instances.some((instance) => instance.id === owner)),
  });
}
export function useSportsLeague(id: number, owner?: number) {
  const { arrEnabled, instances } = useSportsAvailability();
  return useQuery({
    queryKey: [
      QueryKeys.Sports,
      "league",
      id,
      owner,
      instances.map((instance) => instance.id),
    ],
    queryFn: () => sports.getOne(id, owner),
    enabled:
      arrEnabled &&
      Number.isInteger(id) &&
      id > 0 &&
      (owner === undefined ||
        instances.some((instance) => instance.id === owner)),
  });
}
export function useSportsProfile() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      owner,
      profileId,
    }: {
      id: number;
      owner: number;
      profileId: number | null;
    }) => sports.assignProfile(id, owner, profileId),
    onSuccess: () => client.invalidateQueries({ queryKey: [QueryKeys.Sports] }),
  });
}
export function useSportsProfiles() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (
      assignments: { id: number; owner: number; profileId: number | null }[],
    ) => sports.assignProfiles(assignments),
    onSuccess: () => client.invalidateQueries({ queryKey: [QueryKeys.Sports] }),
  });
}
export function useSportsEvents(id: number, owner?: number, page = 1) {
  const { instances } = useSportsAvailability();
  return useQuery({
    queryKey: [
      QueryKeys.Sports,
      "events",
      id,
      owner,
      page,
      instances.map((instance) => instance.id),
    ],
    // Every event, not the first hundred. The detail page never exposed a page
    // control, and its table, upload picker, subtitle-tools payload and
    // archive language/season choices are all derived from this one list, so a
    // league with more than one page of playable files silently lost the rest
    // from every one of them. -1 is the fetch-all length the shared endpoints
    // already speak.
    queryFn: () => sports.events(id, owner!, (page - 1) * 100, -1),
    refetchInterval: (query) =>
      query.state.status !== "error" &&
      query.state.data?.data.some((event) =>
        Object.values(event.sync_status ?? {}).some(
          (status) =>
            status.jobStatus === "pending" || status.jobStatus === "running",
        ),
      )
        ? 2000
        : false,
    enabled:
      Number.isInteger(id) &&
      id > 0 &&
      instances.some((instance) => instance.id === owner),
  });
}
export function useSyncSports() {
  return useMutation({
    mutationFn: (owners: number[]) =>
      Promise.all(owners.map((owner) => sports.sync(owner))),
  });
}

export function useIndexSportsSubtitles() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, owner }: { id: number; owner: number }) =>
      sports.indexSubtitles(id, owner),
    onSettled: () => client.invalidateQueries({ queryKey: [QueryKeys.Sports] }),
  });
}

// A sports event in the shape the shared WantedView table expects. The sports
// API sends missing_subtitles as bare language keys ("en", "hu:hi") while
// Wanted.Base carries Subtitle objects, so the gap is closed here rather than by
// widening the shared type for one caller.
export type SportsWantedRow = Wanted.Base &
  Omit<SportsEventReference, "origin" | "arr_instance_id"> &
  (Wanted.SourceRow | (ArrRowOwner & { arr_instance_id: number })) & {
    title: string;
    // Carried so a row can open the manual search, which offers languages from
    // the event's profile.
    profileId: number | null;
    // Bare code2s, not the raw names the sports API stores: the indexer reads
    // audio tracks off the file as names ("Hungarian") so the audio profile
    // rules can resolve them, while the wanted filters and the Audio column
    // speak code2. toSportsWantedRow translates through the library-wide
    // language catalogue; an unmapped name is kept as-is so no entry silently
    // vanishes.
    audio_language: string[];
  };

// The empty default keeps the mapper usable without a catalogue, and the
// ReadonlyMap shape matches what useAudioLanguages-derived maps provide.
const EMPTY_AUDIO_LANGUAGE_MAP: ReadonlyMap<string, string> = new Map();

function toSubtitle(key: string): Subtitle {
  const [code2, ...modifiers] = key.split(":");
  const lower = modifiers.map((modifier) => modifier.toLowerCase());
  return {
    code2,
    name: code2,
    hi: lower.includes("hi"),
    forced: lower.includes("forced"),
    // A wanted language names a file that does not exist yet.
    path: null,
  };
}

export function toSportsWantedRow(
  event: Omit<
    SportsEvent,
    "missing_subtitles" | "audio_language" | "arr_instance_id"
  > & {
    missing_subtitles: (string | Subtitle)[];
    audio_language: (string | Language.Info)[];
    arr_instance_id: number | null;
  },
  nameToCode: ReadonlyMap<string, string> = EMPTY_AUDIO_LANGUAGE_MAP,
): SportsWantedRow {
  const common = {
    ...event,
    title: event.title,
    monitored: true,
    tags: event.tags ?? [],
    sceneName: event.sceneName ?? undefined,
    hearing_impaired: false,
    missing_subtitles: (event.missing_subtitles ?? []).map((key) =>
      typeof key === "string" ? toSubtitle(key) : { ...key, path: null },
    ),
    audio_language: (event.audio_language ?? []).map((name) =>
      typeof name === "string" ? (nameToCode.get(name) ?? name) : name.code2,
    ),
    release_mismatch: (event as typeof event & { release_mismatch?: boolean })
      .release_mismatch,
  };
  if (event.origin === "source") {
    if (!event.source_key || !event.source_id || !event.source_kind)
      throw new Error("Sports source ownership is missing");
    return {
      ...common,
      origin: "source",
      arr_instance_id: null,
      source_key: event.source_key,
      source_id: event.source_id,
      source_kind: event.source_kind,
      source_name: event.source_name ?? null,
      identity_state: event.identity_state ?? "unmatched",
    };
  }
  if (event.arr_instance_id === null)
    throw new Error("Sportarr ownership is missing");
  return { ...common, origin: "arr", arr_instance_id: event.arr_instance_id };
}

// A sports history or exclusion record in the shape the shared HistoryView and
// blacklist tables expect.
export type SportsActivityRow = Omit<
  SportsRecord,
  "language" | "description" | "provider" | "score" | "subs_id"
> &
  History.Base & {
    league_id: number;
    event_id: number;
    title: string;
    score_out_of?: number | null;
    /** The raw indexed key ("en", "en:hi"), which the filter matches on. */
    language_key: string | null;
    /** The raw provider score, which the percentage column divides. */
    score_value: number | null;
  };

export function toSportsActivityRow(record: SportsRecord): SportsActivityRow {
  return {
    ...record,
    action: record.action ?? -1,
    description: record.description ?? "",
    // The shared History columns render a Language.Info, while the sports
    // tables store the indexed key. Both are kept: the badge needs the object,
    // the filter matches the key.
    language: record.language ? toSubtitle(record.language) : undefined,
    language_key: record.language,
    provider: record.provider ?? undefined,
    // History.Base types score as the display string; the raw number stays
    // beside it because the sports column shows a percentage of score_out_of.
    score:
      record.score != null && record.score_out_of
        ? `${Math.round((record.score * 100) / record.score_out_of)}%`
        : undefined,
    score_value: record.score ?? null,
    subs_id: record.subs_id ?? undefined,
    // The API sends these two now: blacklisted is an exact match against the
    // sports exclusion table on (provider, subs_id, owner), and upgradable is
    // the display-level check the upgrade run refines. They were hardcoded
    // false, so an already-excluded entry still offered an active Blacklist
    // action and re-posting it queued a duplicate exclusion.
    blacklisted: record.blacklisted ?? false,
    upgradable: record.upgradable ?? false,
    // The API parses the stored criteria reprs into these lists, matching the
    // episodes and movies endpoints; the shared Match cell reads them.
    matches: record.matches ?? [],
    dont_matches: record.dont_matches ?? [],
    // The rest the sports tables genuinely do not record. Stated rather than
    // left undefined so a shared column reaching for a `.length` cannot crash.
    monitored: true,
    tags: [],
    parsed_timestamp: record.parsed_timestamp ?? "",
    timestamp: record.timestamp ?? "",
    subtitles_path: record.subtitles_path ?? "",
  };
}

function useSportsActivityPagination<T extends object>(
  kind: "wanted" | "history" | "blacklist",
  filters: SportsFilters,
  map: (row: never) => T,
  fetchAll = false,
  keySignatures: unknown[] = [],
) {
  const { arrEnabled, activity, instances } = useSportsAvailability();
  const ownerKnown =
    filters.owner === undefined ||
    instances.some((instance) => instance.id === filters.owner);
  return usePaginationQuery<T>(
    [
      QueryKeys.Sports,
      kind,
      filters,
      ...keySignatures,
      instances.map((instance) => instance.id),
    ],
    async (param) => {
      const response = await sports.activity(
        kind,
        filters,
        param.start,
        param.length,
      );
      return {
        data: response.data.map(map as (row: unknown) => T),
        total: response.total,
      };
    },
    false,
    fetchAll,
    ownerKnown && (arrEnabled || Boolean(filters.includeSources && activity)),
  );
}

export function useSportsWantedPagination(
  filters: SportsFilters,
  fetchAll = false,
  nameToCode: ReadonlyMap<string, string> = EMPTY_AUDIO_LANGUAGE_MAP,
) {
  // toSportsWantedRow derives code2s at fetch time, so the derivation is part
  // of the cached rows. On a cold cache the wanted rows can resolve before
  // /system/languages/audio lands; the signature changes when the catalogue
  // does, re-fetching the rows through the real map instead of caching
  // unmapped names until the next refetch.
  const nameToCodeSignature = Array.from(nameToCode.entries()).sort(
    ([aKey, aVal], [bKey, bVal]) =>
      aKey.localeCompare(bKey) || aVal.localeCompare(bVal),
  );
  return useSportsActivityPagination<SportsWantedRow>(
    "wanted",
    filters,
    ((event) => toSportsWantedRow(event, nameToCode)) as (
      row: never,
    ) => SportsWantedRow,
    fetchAll,
    // A plain-data signature rather than the Map object: same content, same
    // cache key across renders, and a change to the catalogue is a new key.
    [nameToCodeSignature],
  );
}

export function useSportsHistoryPagination(filters: SportsFilters) {
  return useSportsActivityPagination<SportsActivityRow>(
    "history",
    filters,
    toSportsActivityRow as (row: never) => SportsActivityRow,
  );
}

export function useSportsBlacklistPagination(filters: SportsFilters) {
  return useSportsActivityPagination<SportsActivityRow>(
    "blacklist",
    filters,
    toSportsActivityRow as (row: never) => SportsActivityRow,
  );
}

export function useSportsAction() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      path,
      owner,
      language,
    }: {
      path: string;
      owner: number;
      language?: string;
    }) => sports.runAction(path, owner, language),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
    },
  });
}
export function useRemoveSportsExclusion() {
  const client = useQueryClient();
  const refresh = () =>
    Promise.all([
      client.invalidateQueries({ queryKey: [QueryKeys.Sports] }),
      client.invalidateQueries({ queryKey: mediaSourcesKey, exact: true }),
    ]);
  return useMutation({
    mutationFn: (
      scope:
        | { owner: number; id?: number }
        | { origin: "source"; id: number; removalKey: string }
        | { origin: "source"; sourceKey: MediaSourceKey }
        | { origin: "source"; all: true },
    ) =>
      "origin" in scope
        ? sports.removeSourceExclusion(scope)
        : sports.removeExclusion(scope.owner, scope.id),
    onSuccess: () => {
      void refresh();
    },
    onError: (error, scope) => {
      if (
        "removalKey" in scope &&
        isAxiosError(error) &&
        error.response?.status === 409
      ) {
        showNotification({
          color: "yellow",
          message:
            "This exclusion changed or was removed. Check the list before trying again.",
        });
        return refresh();
      }
    },
  });
}

export function useSportsSourceWanted() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (sourceKeys: MediaSourceKey[]) =>
      sports.sourceWanted(sourceKeys),
    onSuccess: (job) =>
      refreshWhenJobFinishes(client, job.job_id, async () => {
        await Promise.all([
          client.invalidateQueries({ queryKey: [QueryKeys.Sports] }),
          client.invalidateQueries({
            queryKey: [QueryKeys.System, QueryKeys.Badges],
          }),
        ]);
      }),
  });
}

// The per-subtitle actions the shared Subtitle Tools modal needs: search for a
// specific language, and remove a file Bazarr placed. Named to match
// useEpisodeSubtitleModification and useMovieSubtitleModification, because the
// modal picks one of the three by media type.
export function useSportsSubtitleModification() {
  const client = useQueryClient();
  const invalidate = () => {
    void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
  };
  return {
    download: useMutation({
      mutationKey: [QueryKeys.Sports, QueryKeys.Subtitles, "download"],
      mutationFn: ({ eventId, owner }: { eventId: number; owner: number }) =>
        sports.runAction(`/events/${eventId}/automatic`, owner),
      onSuccess: invalidate,
    }),
    upload: useMutation({
      mutationKey: [QueryKeys.Sports, QueryKeys.Subtitles, "upload"],
      mutationFn: ({
        eventId,
        owner,
        form,
      }: {
        eventId: number;
        owner: number;
        form: { file: File; language: string; hi: boolean; forced: boolean };
      }) => sports.uploadSubtitle(eventId, owner, form),
      onSuccess: invalidate,
    }),
    remove: useMutation({
      mutationKey: [QueryKeys.Sports, QueryKeys.Subtitles, "remove"],
      mutationFn: ({
        eventId,
        owner,
        form,
      }: {
        eventId: number;
        owner: number;
        form: {
          language: string;
          path: string;
          hi?: boolean;
          forced?: boolean;
        };
      }) => sports.removeSubtitle(eventId, owner, form),
      onSuccess: invalidate,
    }),
  };
}

const SPORTS_JOB_ENDED = new Set(["completed", "failed", "cancelled"]);

/**
 * Follow one queued sports job the standard way. Its status and message come
 * from the jobs cache the socket keeps current, the same entry the Jobs drawer
 * shows, so nothing is polled while it runs. Once it has ended, the owner's own
 * job endpoint is read one time for what it produced (the file status, the
 * replacement and each outcome), which the jobs list never carries.
 */
export function useSportsJob(
  id?: number | null,
  owner?: number,
  session?: string,
) {
  const { instances } = useSportsAvailability();
  const jobs = useSystemJobs();
  // Ids restart with the backend, so a row of another run that shares the id
  // is not the job that was queued.
  const cached = id
    ? jobs.data?.find(
        (job) => job.job_id === id && isSameRun(session, job.session),
      )
    : undefined;
  const ended = cached !== undefined && SPORTS_JOB_ENDED.has(cached.status);
  const owned =
    !!id && !!owner && instances.some((instance) => instance.id === owner);
  const detail = useQuery({
    queryKey: [QueryKeys.Sports, "job", id, owner],
    queryFn: () => sports.jobStatus(id!, owner!),
    enabled: owned && ended,
    retry: false,
  });
  const data: SportsJobStatus | undefined =
    owned && cached !== undefined
      ? {
          job_id: cached.job_id,
          arr_instance_id: owner,
          status: cached.status,
          cancelled: cached.status === "cancelled",
          message:
            (cached.status === "failed" ? cached.error?.message : undefined) ||
            cached.progress_message,
          result: detail.data?.result ?? null,
        }
      : undefined;
  return { data, isError: detail.isError };
}

export function useSportsEventWhisperOverride() {
  const client = useQueryClient();

  return useMutation({
    mutationKey: [QueryKeys.Sports, "whisper-override"],
    mutationFn: ({
      eventId,
      whisperFallback,
      owner,
    }: {
      eventId: number;
      whisperFallback: boolean | null;
      owner?: number;
    }) => sports.setWhisperFallback(eventId, whisperFallback, owner),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
    },
  });
}

export function useSportsEventWhisperTranscribe() {
  const client = useQueryClient();

  return useMutation({
    mutationKey: [QueryKeys.Sports, "whisper-transcribe"],
    mutationFn: ({
      event,
      form,
    }: {
      event: Pick<SportsEventReference, "id" | "arr_instance_id">;
      form: FormType.WhisperTranscribe;
    }) => sports.transcribeWithWhisper(event, form),
    onSuccess: (data) =>
      refreshWhenJobFinishes(client, data?.job_id, () => {
        void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
      }),
  });
}

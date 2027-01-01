import { useMemo } from "react";
import { showNotification } from "@mantine/notifications";
import {
  QueryClient,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { AxiosError } from "axios";
import { refreshWhenJobFinishes } from "@/apis/hooks/jobWatch";
import { invalidateEpisodeHistory } from "@/apis/queries/episodeHistory";
import { QueryKeys, subtitleContentsQueryKeys } from "@/apis/queries/keys";
import { invalidateSportsSource } from "@/apis/queries/sourceDetails";
import { scheduleSubtitleScoresRefresh } from "@/apis/queries/subtitleScores";
import api from "@/apis/raw";
import {
  BatchAction,
  BatchItem,
  BatchOptions,
  EmbeddedHiddenTrack,
  EmbeddedTrackForm,
  HiddenTrackMediaType,
  PinProvisionalSubtitleForm,
  ScoreOverrideForm,
  SubtitleSource,
} from "@/apis/raw/subtitles";
import { notification } from "@/modules/notification";
import { filenameFromContentDisposition, saveBlobAs } from "@/utilities/files";
import { waitForJob, waitForJobs } from "@/utilities/jobs";
import { hiddenTrackOutcome } from "@/utilities/subtitles";

const shownSubtitleActionErrors = new WeakSet<Error>();

/** Whether the action hook has already shown this failure to the user. */
export function isShownSubtitleActionError(error: unknown): boolean {
  return error instanceof Error && shownSubtitleActionErrors.has(error);
}

function refreshSourceSubtitleOwner(client: QueryClient, id: number) {
  return Promise.all([
    client.invalidateQueries({ queryKey: ["source-detail"] }),
    client.invalidateQueries({
      queryKey: [QueryKeys.Subtitles, "content", "source", id],
    }),
    client.invalidateQueries({
      queryKey: subtitleContentsQueryKeys.media("source", id),
    }),
    client.invalidateQueries({
      queryKey: [QueryKeys.Subtitles, "source", id],
    }),
    client.invalidateQueries({
      predicate: ({ queryKey }) =>
        (queryKey[0] === QueryKeys.Movies ||
          queryKey[0] === QueryKeys.Series) &&
        queryKey.some(
          (part) =>
            typeof part === "object" &&
            part !== null &&
            "includeSources" in part &&
            part.includeSources === true,
        ),
    }),
    client.invalidateQueries({
      queryKey: [QueryKeys.System, QueryKeys.Badges],
    }),
    invalidateSportsSource(client, {}),
  ]).then(() => undefined);
}

/** Refresh the tables a subtitle of this media type is listed in. */
function refreshSubtitleOwner(
  client: ReturnType<typeof useQueryClient>,
  form: FormType.ModifySubtitle,
) {
  if (form.type === "source") {
    void refreshSourceSubtitleOwner(client, form.id);
  } else if (form.type === "episode") {
    void client.invalidateQueries({ queryKey: [QueryKeys.Episodes, form.id] });
    void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
  } else if (form.type === "sports") {
    void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
  } else {
    void client.invalidateQueries({ queryKey: [QueryKeys.Movies] });
  }
}

/**
 * A 409 from a subtitle action, which the action hooks show with the
 * backend's reason. Forms that catch the failure themselves skip their own
 * generic toast for it, so the user sees one toast, not two.
 */
export function isShownConflict(error: unknown): boolean {
  return error instanceof AxiosError && error.response?.status === 409;
}

// The client shows no toast for a 409 and leaves it to the caller. A tool on
// an embedded track answers 409 when the file its extraction would write is
// already there, and that refusal is the only thing the user would otherwise
// not see.
function toastConflict(title: string) {
  return (error: Error) => {
    if (isShownConflict(error)) {
      showNotification(notification.error(title, error.message));
    }
  };
}

export function useSubtitleAction() {
  const client = useQueryClient();
  interface Param {
    action: string;
    form: FormType.ModifySubtitle;
  }
  return useMutation({
    mutationKey: [QueryKeys.Subtitles],
    mutationFn: (param: Param) =>
      api.subtitles.modify(param.action, param.form),
    // A translation's 409 is the translation gate's refusal, which its callers
    // show with useTranslationRefusal; every other action's 409 shows here.
    onError: (error, param) => {
      if (param.form.type === "source") {
        if (param.action === "translate" && isShownConflict(error)) return;
        shownSubtitleActionErrors.add(error);
        showNotification(notification.error("Not started", error.message));
      } else if (param.action !== "translate") {
        toastConflict("Not started")(error);
      }
    },

    onSuccess: (data, param) => {
      if (param.form.type === "source") {
        const refresh = () => refreshSourceSubtitleOwner(client, param.form.id);
        if (typeof data?.job_id === "number") {
          void waitForJob(client, data.job_id, data.session).then(
            () => {
              void refresh();
            },
            (error: Error) => {
              void refresh();
              showNotification(
                notification.error(
                  "Subtitle tool did not finish",
                  error.message,
                ),
              );
            },
          );
          return;
        }
        return refresh();
      }
      const invalidateSubtitleContents = () => {
        if (param.form.path) {
          void client.invalidateQueries({
            queryKey: subtitleContentsQueryKeys.media(
              param.form.type,
              param.form.id,
            ),
          });
        }
      };
      const refreshMediaOwner = () => {
        // TODO: Query less
        const { type, id } = param.form;
        if (type === "episode") {
          // id is the sonarrEpisodeId, the upstream id. Keep it: the ref-track
          // query is keyed [Episodes, sonarrEpisodeId, Subtitles, ...], so this
          // prefix-matches and refreshes it, and those queries are active exactly
          // when this mutation fires. It does NOT reach the [Episodes, localId]
          // entries primed by cacheEpisodes, which are read directly rather than
          // through a query, so nothing there needs invalidating.
          void client.invalidateQueries({
            queryKey: [QueryKeys.Episodes, id],
          });
          void client.invalidateQueries({
            queryKey: [QueryKeys.Series],
          });
          return invalidateEpisodeHistory(client, {
            episodeId: id,
            arrInstanceId: param.form.arr_instance_id,
          });
        } else if (type === "sports") {
          // Sports library, wanted, history and exclusion queries all live under
          // this one root, as the batch hook already invalidates them. Falling
          // through to the Movies prefix refreshed nothing here: it matched no
          // sports query and left the lists stale until the socket event arrived.
          void client.invalidateQueries({
            queryKey: [QueryKeys.Sports],
          });
        } else {
          // The prefix, not [Movies, id]. Movie queries are cached under the
          // canonical LOCAL id while this id is the upstream radarrId, so a key
          // built from it matches nothing once the two diverge, which is any
          // install with a second Radarr. Worse than a no-op: it can match a
          // different movie that happens to hold that local id.
          // One call: react-query matches by key prefix, so [Movies] already
          // covers [Movies, History] and every per-movie entry. The separate
          // history invalidation this replaces was needed only while the first
          // key was [Movies, id].
          void client.invalidateQueries({
            queryKey: [QueryKeys.Movies],
          });
        }
      };
      // The episode modify answers with a job to wait on, and so does a tool
      // on an embedded track (no path), whatever the media type; movie and
      // sports file mods keep their immediate list refresh while deferring
      // subtitle-contents invalidation until any queued job finishes.
      const jobId = typeof data?.job_id === "number" ? data.job_id : undefined;
      if (param.form.type === "episode" || !param.form.path) {
        return refreshWhenJobFinishes(client, jobId, () => {
          invalidateSubtitleContents();
          return refreshMediaOwner();
        });
      }
      void refreshMediaOwner();
      return refreshWhenJobFinishes(client, jobId, invalidateSubtitleContents);
    },
  });
}

/**
 * Pin a manual score on one subtitle file. The write is a history row, so the
 * history and the score lists refresh with the media tables.
 */
export function useSubtitleScoreOverride() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "score-override"],
    mutationFn: (form: ScoreOverrideForm) =>
      api.subtitles.setScoreOverride(form),
    onSuccess: (_, form) => {
      showNotification(
        notification.info("Score set", `The score is now ${form.score}%`),
      );
      if (form.type === "episode") {
        void invalidateEpisodeHistory(client, {
          episodeId: form.id,
          arrInstanceId: form.arr_instance_id,
        });
      }
      refreshSubtitleOwner(client, {
        id: form.id,
        type: form.type,
        path: form.path,
        language: "",
      });
      if (form.type !== "sports") {
        scheduleSubtitleScoresRefresh(
          client,
          form.type === "episode" ? QueryKeys.Series : QueryKeys.Movies,
        );
      }
    },
  });
}

/**
 * Extract to file: the embedded track is written next to the video as a new
 * subtitle file by a queued job. The toast names the file; the tables refresh
 * once the job has written it.
 */
export function useEmbeddedTrackExtract() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "extract"],
    mutationFn: (form: FormType.ModifySubtitle) =>
      api.subtitles.extractEmbedded(form),
    onSuccess: (result, form) => {
      const name = result.path.split(/[\\/]/).pop();
      showNotification(
        notification.info("Extracting to file", `Writing ${name}`),
      );
      return refreshWhenJobFinishes(client, result.job_id, () =>
        refreshSubtitleOwner(client, form),
      );
    },
    onError: toastConflict("Not extracted"),
  });
}

/**
 * OCR to text: an embedded image-based track is read into an SRT next to the
 * video by a queued job. The job is the feedback; the toast names the file it
 * will write, and the tables refresh once it has.
 */
export function useEmbeddedTrackOcr() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "ocr"],
    mutationFn: (form: FormType.ModifySubtitle) =>
      api.subtitles.ocrEmbedded(form),
    onSuccess: (result, form) => {
      const name = result.path.split(/[\\/]/).pop();
      showNotification(
        notification.info(
          "OCR to text",
          `Reading the track into ${name}. Follow it in Jobs.`,
        ),
      );
      return refreshWhenJobFinishes(client, result.job_id, () =>
        refreshSubtitleOwner(client, form),
      );
    },
    onError: toastConflict("Not started"),
  });
}

export function useEpisodeSubtitleModification() {
  const client = useQueryClient();

  interface Param<T> {
    seriesId: number;
    episodeId: number;
    // Owning Sonarr instance id (#156) so the action routes to the right server.
    arrInstanceId?: number;
    form: T;
  }

  const download = useMutation({
    mutationKey: [QueryKeys.Subtitles, QueryKeys.Episodes],

    mutationFn: (param: Param<FormType.Subtitle>) =>
      api.episodes.downloadSubtitles(
        param.seriesId,
        param.episodeId,
        param.form,
        param.arrInstanceId,
      ),

    onSuccess: (data, param) => {
      const refresh = () => {
        // Invalidate by prefix. Series queries are cached under the canonical
        // LOCAL series id, while seriesId here is the upstream one, so a key
        // built from it never matched a series cache entry.
        void client.invalidateQueries({
          queryKey: [QueryKeys.Series],
        });
        return invalidateEpisodeHistory(client, param);
      };
      return refreshWhenJobFinishes(client, data?.job_id, refresh);
    },
  });

  const remove = useMutation({
    mutationKey: [QueryKeys.Subtitles, QueryKeys.Episodes],

    mutationFn: (param: Param<FormType.DeleteSubtitle>) =>
      api.episodes.deleteSubtitles(
        param.seriesId,
        param.episodeId,
        param.form,
        param.arrInstanceId,
      ),

    onSuccess: (_, param) => {
      // Invalidate by prefix. Series queries are cached under the canonical
      // LOCAL series id, while seriesId here is the upstream one, so a key
      // built from it never matched a series cache entry.
      void client.invalidateQueries({
        queryKey: [QueryKeys.Series],
      });
      return invalidateEpisodeHistory(client, param);
    },
  });

  const upload = useMutation({
    mutationKey: [QueryKeys.Subtitles, QueryKeys.Episodes],

    mutationFn: (param: Param<FormType.UploadSubtitle>) =>
      api.episodes.uploadSubtitles(
        param.seriesId,
        param.episodeId,
        param.form,
        param.arrInstanceId,
      ),

    onSuccess: (_, param) => {
      // Invalidate by prefix. A previous targeted invalidation keyed on the
      // upstream seriesId never matched, because series queries are cached
      // under the LOCAL id; it was redundant as well as wrong, since this
      // prefix already covers every series query.
      void client.invalidateQueries({
        queryKey: [QueryKeys.Series],
      });
      return invalidateEpisodeHistory(client, param);
    },
  });

  return { download, remove, upload };
}

export function useMovieSubtitleModification() {
  const client = useQueryClient();

  interface Param<T> {
    radarrId: number;
    // Owning Radarr instance id (#156) so the action routes to the right server.
    arrInstanceId?: number;
    form: T;
  }

  const download = useMutation({
    mutationKey: [QueryKeys.Subtitles, QueryKeys.Movies],

    mutationFn: (param: Param<FormType.Subtitle>) =>
      api.movies.downloadSubtitles(
        param.radarrId,
        param.form,
        param.arrInstanceId,
      ),

    onSuccess: () => {
      // Invalidate by prefix. Movie queries are cached under the canonical
      // LOCAL id, while radarrId here is the upstream one, so a key built from
      // it never matched a movie cache entry.
      void client.invalidateQueries({
        queryKey: [QueryKeys.Movies],
      });
    },
  });

  const remove = useMutation({
    mutationKey: [QueryKeys.Subtitles, QueryKeys.Movies],

    mutationFn: (param: Param<FormType.DeleteSubtitle>) =>
      api.movies.deleteSubtitles(
        param.radarrId,
        param.form,
        param.arrInstanceId,
      ),

    onSuccess: () => {
      // Invalidate by prefix. Movie queries are cached under the canonical
      // LOCAL id, while radarrId here is the upstream one, so a key built from
      // it never matched a movie cache entry.
      void client.invalidateQueries({
        queryKey: [QueryKeys.Movies],
      });
    },
  });

  const upload = useMutation({
    mutationKey: [QueryKeys.Subtitles, QueryKeys.Movies],

    mutationFn: (param: Param<FormType.UploadSubtitle>) =>
      api.movies.uploadSubtitles(
        param.radarrId,
        param.form,
        param.arrInstanceId,
      ),

    onSuccess: () => {
      // Invalidate by prefix. Movie queries are cached under the canonical
      // LOCAL id, while radarrId here is the upstream one, so a key built from
      // it never matched a movie cache entry.
      void client.invalidateQueries({
        queryKey: [QueryKeys.Movies],
      });
    },
  });

  return { download, remove, upload };
}

export function useSubtitleInfos(names: string[]) {
  return useQuery({
    queryKey: [QueryKeys.Subtitles, QueryKeys.Infos, names],

    queryFn: () => api.subtitles.info(names),
    // Skip the request when there are no files yet (e.g. while an initial
    // archive selection is still being extracted).
    enabled: names.length > 0,
  });
}

export function useSubtitleContents(
  target:
    | string
    | Pick<FormType.ModifySubtitle, "type" | "id" | "path">
    | undefined,
  enabled = true,
) {
  const subtitlePath =
    typeof target === "string" ? target : (target?.path ?? "");
  const queryKey =
    typeof target === "string" || !target
      ? subtitleContentsQueryKeys.path(subtitlePath)
      : subtitleContentsQueryKeys.file(target.type, target.id, subtitlePath);
  return useQuery({
    queryKey,
    queryFn: () => api.subtitles.contents(subtitlePath),
    placeholderData: undefined,
    staleTime: Infinity,
    refetchOnMount: "always",
    enabled: enabled && Boolean(subtitlePath),
  });
}

export function useSubtitleSyncStatus(
  mediaType: "episode" | "movie" | "sports",
  mediaId: number | undefined,
  language: string,
  enabled: boolean,
  arrInstanceId?: number,
) {
  return useQuery({
    queryKey: [
      QueryKeys.Subtitles,
      "sync-status",
      mediaType,
      mediaId,
      language,
      arrInstanceId,
    ],
    queryFn: () =>
      api.subtitles.getSyncStatus(mediaType, mediaId!, language, arrInstanceId),
    enabled: enabled && mediaId !== undefined,
    refetchOnWindowFocus: false,
    refetchInterval: (query) => {
      const status = query.state.data?.jobStatus;
      return status === "pending" || status === "running" ? 2000 : false;
    },
  });
}

export function useRefTracksByEpisodeId(
  subtitlesPath: string,
  sonarrEpisodeId: number,
  isEpisode: boolean,
  arrInstanceId?: number,
) {
  return useQuery({
    queryKey: [
      QueryKeys.Episodes,
      sonarrEpisodeId,
      QueryKeys.Subtitles,
      subtitlesPath,
      arrInstanceId,
    ],
    queryFn: () =>
      api.subtitles.getRefTracksByEpisodeId(
        subtitlesPath,
        sonarrEpisodeId,
        arrInstanceId,
      ),
    enabled: isEpisode,
  });
}

export function useRefTracksByMovieId(
  subtitlesPath: string,
  radarrMovieId: number,
  isMovie: boolean,
  arrInstanceId?: number,
) {
  return useQuery({
    queryKey: [
      QueryKeys.Movies,
      radarrMovieId,
      QueryKeys.Subtitles,
      subtitlesPath,
      arrInstanceId,
    ],
    queryFn: () =>
      api.subtitles.getRefTracksByMovieId(
        subtitlesPath,
        radarrMovieId,
        arrInstanceId,
      ),
    enabled: isMovie,
  });
}

export function useRefTracksBySportsEventId(
  subtitlesPath: string,
  sportsEventId: number,
  isSportsEvent: boolean,
  arrInstanceId?: number,
) {
  return useQuery({
    queryKey: [
      QueryKeys.Sports,
      sportsEventId,
      QueryKeys.Subtitles,
      subtitlesPath,
      arrInstanceId,
    ],
    queryFn: () =>
      api.subtitles.getRefTracksBySportsEventId(
        subtitlesPath,
        sportsEventId,
        arrInstanceId,
      ),
    enabled: isSportsEvent,
  });
}

export function useRefTracksBySourceItemId(
  subtitlesPath: string,
  sourceItemId: number,
  isSource: boolean,
) {
  return useQuery({
    queryKey: [
      QueryKeys.Subtitles,
      "source",
      sourceItemId,
      "references",
      subtitlesPath,
    ],
    queryFn: () =>
      api.subtitles.getRefTracksBySourceItemId(subtitlesPath, sourceItemId),
    enabled: isSource,
    retry: false,
  });
}

export function useUpgradableItems() {
  return useQuery({
    queryKey: [QueryKeys.Subtitles, "upgradable"],
    queryFn: () => api.subtitles.upgradable(),
    refetchInterval: 60000,
  });
}

export function useBatchAction() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "batch"],
    mutationFn: (params: {
      items: BatchItem[];
      action: BatchAction;
      options?: BatchOptions;
    }) => api.subtitles.batch(params.items, params.action, params.options),
    onSuccess: (data, params) => {
      // The request only queues the batch, so refreshing now would refetch the
      // tables before anything changed. Refresh when the job finishes instead.
      const refresh = () => {
        params.items.forEach((item) => {
          if (item.type === "episode" || item.type === "series") {
            void invalidateEpisodeHistory(client, {
              episodeId: item.sonarrEpisodeId,
              seriesId: item.sonarrSeriesId,
              arrInstanceId: item.arr_instance_id,
            });
          }
        });
        void client.invalidateQueries({
          queryKey: [QueryKeys.Series],
        });
        void client.invalidateQueries({
          queryKey: [QueryKeys.Movies],
        });
        // Score history has its own key and is refreshed per owner above.
        void client.invalidateQueries({
          queryKey: [QueryKeys.System, QueryKeys.History],
        });
        // Sports rows can be in a batch now, and their library, wanted,
        // history and exclusion queries all live under this one root.
        void client.invalidateQueries({
          queryKey: [QueryKeys.Sports],
        });
        void client.invalidateQueries({
          queryKey: [QueryKeys.Translator],
        });
      };
      const jobId = data?.job_id;
      return refreshWhenJobFinishes(client, jobId, () => {
        if (params.action === "translate" && typeof jobId === "number") {
          // A translate batch ends once it has queued one translation job per
          // item, so its own end says nothing about the tables. It publishes
          // those jobs' ids; refresh when they have ended too.
          return waitForBatchChildren(client, jobId).then(refresh);
        }
        refresh();
        return undefined;
      });
    },
  });
}

/**
 * Wait for the translation jobs a finished translate batch queued. Every child
 * is followed to its own end, whether it completed, failed or was stopped, so
 * one that ended early never cuts the wait for the ones still running. What
 * cannot be known at all (the batch published nothing, or its result left the
 * history) ends the wait at once: the caller refreshes either way.
 */
async function waitForBatchChildren(client: QueryClient, batchJobId: number) {
  try {
    const outcome = await api.system.jobResult<{ child_jobs?: number[] }>(
      batchJobId,
    );
    const children = outcome.result?.child_jobs ?? [];
    // One registration pass and one cache read for all of them: a batch can
    // queue thousands of children.
    await waitForJobs(client, children, outcome.session);
  } catch {
    // Nothing to wait on.
  }
}

function subtitleContentQueryKey(
  mediaType: string | undefined,
  mediaId: number | undefined,
  language: string | undefined,
  arrInstanceId?: number,
  source?: SubtitleSource,
  codec?: string,
  streamIndex?: number,
  subtitlesPath?: string,
) {
  // The source, codec and stream index go last, so invalidating the key without
  // them still reaches both the file and every embedded track of a language.
  return [
    QueryKeys.Subtitles,
    "content",
    mediaType,
    mediaId,
    language,
    arrInstanceId,
    source ?? null,
    codec ?? null,
    streamIndex ?? null,
    ...(subtitlesPath ? [subtitlesPath] : []),
  ] as const;
}

export function useSubtitleContent(
  mediaType: string | undefined,
  mediaId: number | undefined,
  language: string | undefined,
  arrInstanceId?: number,
  source?: SubtitleSource,
  codec?: string,
  validateSource?: () => Promise<void>,
  streamIndex?: number,
  subtitlesPath?: string,
) {
  return useQuery({
    queryKey: subtitleContentQueryKey(
      mediaType,
      mediaId,
      language,
      arrInstanceId,
      source,
      codec,
      streamIndex,
      subtitlesPath,
    ),
    queryFn: async () => {
      if (!mediaType || mediaId === undefined || !language) {
        throw new Error("Missing parameters");
      }
      if (mediaType === "source") await validateSource?.();
      return api.subtitles.getContent(
        mediaType,
        mediaId,
        language,
        arrInstanceId,
        source,
        codec,
        streamIndex,
        subtitlesPath,
      );
    },
    enabled: !!mediaType && mediaId !== undefined && !!language,
    staleTime: mediaType === "source" && validateSource ? 0 : 5 * 60 * 1000,
    ...(mediaType === "source" && { placeholderData: () => undefined }),
    retry: (failureCount, error) => {
      if (
        mediaType === "source" &&
        validateSource &&
        !(error instanceof AxiosError)
      ) {
        return false;
      }
      // A 4xx is an answer, not a hiccup: 404 is a subtitle that does not
      // exist yet, and 415 or 422 is an embedded track that is not text.
      // Asking again would only run ffmpeg again.
      const status = (error as unknown as { response?: { status?: number } })
        .response?.status;
      if (status !== undefined && status >= 400 && status < 500) {
        return false;
      }
      return failureCount < 3;
    },
  });
}

export function useSubtitleSave() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "save"],
    mutationFn: (params: {
      mediaType: string;
      mediaId: number;
      language: string;
      content: string;
      encoding: string;
      etag?: string;
      arrInstanceId?: number;
      subtitlesPath?: string;
    }) =>
      api.subtitles.saveContent(
        params.mediaType,
        params.mediaId,
        params.language,
        params.content,
        params.encoding,
        params.etag,
        params.arrInstanceId,
        params.subtitlesPath,
      ),
    onSuccess: async (result, params) => {
      if (params.mediaType !== "source") return;
      const queryKey = subtitleContentQueryKey(
        params.mediaType,
        params.mediaId,
        params.language,
        params.arrInstanceId,
        undefined,
        undefined,
        undefined,
        params.subtitlesPath,
      );
      const queryState = client.getQueryState(queryKey);
      const wasFetching = queryState?.fetchStatus === "fetching";
      const originalEtag = params.etag?.replace(/^"|"$/g, "");
      const savedEtag = result.etag?.replace(/^"|"$/g, "");
      // A background read may still contain the version before this save.
      // Cancel it before pairing the saved text with its new version, and
      // finish before the editor clears dirty and checks the cached version.
      await client.cancelQueries({ queryKey, exact: true });
      // A read may already have established that this file was deleted after
      // the PUT wrote it. Preserve that HTTP error until an authoritative read
      // succeeds, rather than replacing it with the delayed save response.
      if (
        queryState?.status === "error" ||
        client.getQueryState(queryKey)?.status === "error"
      ) {
        void client.invalidateQueries({ queryKey, exact: true });
        return;
      }
      const savedSize =
        params.encoding.toLowerCase().replace(/[-_]/g, "") === "utf8"
          ? new TextEncoder().encode(params.content).byteLength
          : undefined;
      const previous =
        client.getQueryData<
          Awaited<ReturnType<typeof api.subtitles.getContent>>
        >(queryKey);
      const cachedEtag = previous?.etag?.replace(/^"|"$/g, "");
      // A different revision was read after the PUT wrote its file but
      // before its response arrived. Keep that external replacement.
      const externalRevision =
        cachedEtag && cachedEtag !== originalEtag && cachedEtag !== savedEtag;
      if (previous && !externalRevision) {
        client.setQueryData(queryKey, {
          ...previous,
          data: {
            ...previous.data,
            content: params.content,
            encoding: params.encoding,
            ...(savedSize !== undefined && { size: savedSize }),
          },
          etag: result.etag,
        });
      }
      // Recheck canceled reads for external changes, and fetch the byte size
      // for encodings the browser cannot encode.
      if (wasFetching || savedSize === undefined) {
        void client.invalidateQueries({ queryKey, exact: true });
      }
    },
  });
}

export function usePromoteSyncSubtitle() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "promote-sync-output"],
    mutationFn: (params: {
      mediaType: string;
      mediaId: number;
      targetLanguage: string;
      sourceLanguage: string;
      arrInstanceId?: number;
    }) =>
      api.subtitles.promoteSyncOutput(
        params.mediaType,
        params.mediaId,
        params.targetLanguage,
        params.sourceLanguage,
        params.arrInstanceId,
      ),
    onSuccess: (_, params) => {
      if (params.mediaType === "episode") {
        void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
        void invalidateEpisodeHistory(client, {
          episodeId: params.mediaId,
          arrInstanceId: params.arrInstanceId,
        });
      } else if (params.mediaType === "sports") {
        // Same reason as useSubtitleAction: every sports query hangs off this
        // one root, while the Movies prefix that used to take this branch
        // matched none of them.
        void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
      } else {
        void client.invalidateQueries({ queryKey: [QueryKeys.Movies] });
      }
      // Also refresh the general history statistics.
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.History],
      });
      void client.invalidateQueries({
        queryKey: [
          QueryKeys.Subtitles,
          "content",
          params.mediaType,
          params.mediaId,
          params.targetLanguage,
          params.arrInstanceId,
        ],
      });
    },
  });
}

export function useSubtitleCreate() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "create"],
    mutationFn: (params: {
      mediaType: string;
      mediaId: number;
      content: string;
      language: string;
      format: string;
      forced: boolean;
      hi: boolean;
      arrInstanceId?: number;
      // Set only after the user confirmed the overwrite dialog.
      overwrite?: boolean;
    }) =>
      api.subtitles.createSubtitle(
        params.mediaType,
        params.mediaId,
        params.content,
        params.language,
        params.format,
        params.forced,
        params.hi,
        params.arrInstanceId,
        params.overwrite,
      ),
    onSuccess: (_, params) => {
      if (params.mediaType === "episode") {
        void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
        return invalidateEpisodeHistory(client, {
          episodeId: params.mediaId,
          arrInstanceId: params.arrInstanceId,
        });
      } else if (params.mediaType === "sports") {
        // Same reason as useSubtitleAction: every sports query hangs off this
        // one root, while the Movies prefix that used to take this branch
        // matched none of them.
        void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
      } else {
        void client.invalidateQueries({ queryKey: [QueryKeys.Movies] });
      }
    },
  });
}

// An unmatched route is served by the SPA catch-all as 200 text/html, so a
// "successful" blob can actually be the app shell (seen live when a backend
// without these endpoints sat behind a browser whose service worker kept the
// newer UI). Never save that as a subtitle: fail loudly instead.
function assertDownloadPayload(blob: Blob): void {
  if (blob.type.includes("text/html")) {
    throw new Error(
      "The server returned a page instead of a file; is the backend up to date?",
    );
  }
}

// The error body of a blob request is itself a Blob; read it back to get the
// backend's actual message (a JSON-encoded string like "No subtitle files
// found") instead of a generic one.
async function downloadErrorMessage(
  error: unknown,
  fallback: string,
): Promise<string> {
  const response = (error as { response?: { status?: number; data?: unknown } })
    .response;
  if (!response && error instanceof Error && error.message) {
    return error.message;
  }
  const data = response?.data;
  let text: string | undefined;
  if (data instanceof Blob) {
    try {
      text = (await data.text()).trim();
    } catch {
      // Unreadable body; keep the fallback.
    }
  } else if (typeof data === "string") {
    text = data;
  }
  if (text) {
    try {
      const parsed = JSON.parse(text);
      if (typeof parsed === "string") {
        return parsed;
      }
      if (parsed && typeof parsed.message === "string") {
        return parsed.message;
      }
    } catch {
      return text.slice(0, 200);
    }
  }
  return fallback;
}

export function useSubtitleFileDownload() {
  interface Param {
    type: "episode" | "movie" | "sports";
    // Upstream id for episodes and movies, the local event id for sports.
    mediaId: number;
    // Viewer/editor language key ("en", "en:hi", "en:forced", ...).
    language: string;
    arrInstanceId?: number;
    // "embedded" streams the track inside the video under the name Save
    // would give it; nothing is written next to the video.
    source?: SubtitleSource;
    // The codec the embedded row showed, to pick between two text tracks of
    // one language key.
    codec?: string;
    // 0-based subtitle stream index within the container.
    streamIndex?: number;
  }
  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "download-file"],
    mutationFn: async (param: Param) => {
      const response = await api.subtitles.downloadFile(
        param.type,
        param.mediaId,
        param.language,
        param.arrInstanceId,
        param.source,
        param.codec,
        param.streamIndex,
      );
      assertDownloadPayload(response.data);
      saveBlobAs(
        response.data,
        filenameFromContentDisposition(
          response.headers["content-disposition"],
          "subtitle.srt",
        ),
      );
    },
    onError: async (error) => {
      showNotification(
        notification.error(
          "Download failed",
          await downloadErrorMessage(
            error,
            "The subtitle file could not be downloaded",
          ),
        ),
      );
    },
  });
}

export function useSubtitleArchiveDownload() {
  type Param =
    | {
        kind: "series";
        seriesId: number;
        season?: number;
        language?: string;
        arrInstanceId?: number;
      }
    | {
        kind: "movie";
        radarrId: number;
        language?: string;
        arrInstanceId?: number;
      }
    | {
        kind: "sports";
        leagueId: number;
        season?: number;
        language?: string;
        arrInstanceId?: number;
      };
  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "download-archive"],
    mutationFn: async (param: Param) => {
      // A lookup on the kind rather than a ternary, so a third one cannot be
      // silently routed to the movies endpoint.
      const response = await {
        series: () =>
          api.series.downloadSubtitlesArchive(
            (param as { seriesId: number }).seriesId,
            {
              season: (param as { season?: number }).season,
              language: param.language,
              arrInstanceId: param.arrInstanceId,
            },
          ),
        movie: () =>
          api.movies.downloadSubtitlesArchive(
            (param as { radarrId: number }).radarrId,
            {
              language: param.language,
              arrInstanceId: param.arrInstanceId,
            },
          ),
        sports: () =>
          api.sports.downloadSubtitlesArchive(
            (param as { leagueId: number }).leagueId,
            {
              season: (param as { season?: number }).season,
              language: param.language,
              arrInstanceId: param.arrInstanceId,
            },
          ),
      }[param.kind]();
      assertDownloadPayload(response.data);
      saveBlobAs(
        response.data,
        filenameFromContentDisposition(
          response.headers["content-disposition"],
          "subtitles.zip",
        ),
      );
    },
    onError: async (error) => {
      showNotification(
        notification.error(
          "Download failed",
          await downloadErrorMessage(
            error,
            "The subtitle archive could not be downloaded",
          ),
        ),
      );
    },
  });
}

// The socket handlers refresh this listing per media type, under
// [...hiddenTracksKey, mediaType], along with the rows the tracks left.
const hiddenTracksKey = [QueryKeys.Subtitles, QueryKeys.EmbeddedHidden];

// Declared once rather than inline: TanStack Query then regroups the listing
// only when it changes, not on every render of every row that reads it.
function tracksByMediaId(tracks: EmbeddedHiddenTrack[]) {
  const byId = new Map<number, EmbeddedHiddenTrack[]>();
  tracks.forEach((track) => {
    const group = byId.get(track.media_id);
    if (group) {
      group.push(track);
    } else {
      byId.set(track.media_id, [track]);
    }
  });
  return byId;
}

/**
 * The embedded tracks hidden on these media rows, keyed by local id. One
 * query for a whole series or league page rather than one per row; the client
 * splits it into requests of HIDDEN_TRACKS_BATCH ids.
 */
export function useEmbeddedHiddenTracks(
  mediaType: HiddenTrackMediaType,
  mediaIds: number[],
) {
  const ids = useMemo(() => mediaIds.toSorted((a, b) => a - b), [mediaIds]);
  return useQuery({
    queryKey: [...hiddenTracksKey, mediaType, ...ids],
    queryFn: () => api.subtitles.hiddenTracks(mediaType, ids),
    enabled: ids.length > 0,
    select: tracksByMediaId,
  });
}

/** Hide and unhide. Both refresh the listing the row came from. */
export function useEmbeddedTrackVisibility() {
  const client = useQueryClient();

  const refresh = (form: EmbeddedTrackForm) => {
    void client.invalidateQueries({ queryKey: hiddenTracksKey });
    // The same roots the tools menu refreshes: movie queries are keyed by
    // local id under Movies, episodes under Series and Episodes, sports
    // under Sports.
    if (form.media_type === "source") {
      void refreshSourceSubtitleOwner(client, form.media_id);
    } else if (form.media_type === "movie") {
      void client.invalidateQueries({ queryKey: [QueryKeys.Movies] });
    } else if (form.media_type === "episode") {
      void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
      void client.invalidateQueries({ queryKey: [QueryKeys.Episodes] });
    } else {
      void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
    }
  };

  // The client shows no toast for a 409, it leaves that to the caller. Here
  // it is the refusal the user needs to see: the video file cannot be read,
  // or the re-index could not apply the hide, which was then taken back.
  const refused = (title: string) => (error: Error) => {
    if (error instanceof AxiosError && error.response?.status === 409) {
      showNotification(notification.error(title, error.message));
    }
  };

  // Refreshed after an error too: a hide whose re-index failed part way can
  // still have changed the row, and the page must show what is really there.
  const hide = useMutation({
    mutationKey: [...hiddenTracksKey, "hide"],
    mutationFn: (form: EmbeddedTrackForm) => api.subtitles.hideTrack(form),
    onSuccess: (result) => {
      showNotification(
        notification.info("Track hidden", hiddenTrackOutcome(result)),
      );
    },
    onError: refused("Track not hidden"),
    onSettled: (_result, _error, form) => refresh(form),
  });

  const unhide = useMutation({
    mutationKey: [...hiddenTracksKey, "unhide"],
    mutationFn: (form: EmbeddedTrackForm) => api.subtitles.unhideTrack(form),
    onError: refused("Track not unhidden"),
    onSettled: (_result, _error, form) => refresh(form),
  });

  return { hide, unhide };
}

/** Pin (approve) a provisional AI subtitle so automatic human upgrades leave it alone. */
export function usePinProvisionalSubtitle() {
  const client = useQueryClient();

  return useMutation({
    mutationKey: [QueryKeys.Subtitles, "provisional-pin"],
    mutationFn: (form: PinProvisionalSubtitleForm) =>
      api.subtitles.pinProvisionalSubtitle(form),
    onSuccess: (_result, form) => {
      showNotification(
        notification.info(
          "AI subtitle kept",
          "Future human subtitle upgrades will leave this translation in place.",
        ),
      );
      if (form.media_type === "source") {
        void refreshSourceSubtitleOwner(client, form.media_id);
      } else if (form.media_type === "movie") {
        void client.invalidateQueries({ queryKey: [QueryKeys.Movies] });
      } else if (form.media_type === "episode") {
        void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
        void client.invalidateQueries({ queryKey: [QueryKeys.Episodes] });
      } else {
        void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
      }
    },
    onError: (error: Error) => {
      showNotification(
        notification.error("Could not keep AI subtitle", error.message),
      );
    },
  });
}

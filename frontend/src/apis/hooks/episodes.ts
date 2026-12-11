import { useEffect } from "react";
import {
  QueryClient,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { invalidateEpisodeHistory } from "@/apis/queries/episodeHistory";
import { usePaginationQuery } from "@/apis/queries/hooks";
import { episodesHistoryKey, QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { useDeleteBlacklistMutation } from "./blacklistMutations";
import { refreshWhenJobFinishes, whenJobFinishes } from "./jobWatch";

const cacheEpisodes = (client: QueryClient, episodes: Item.Episode[]) => {
  episodes.forEach((item) => {
    // Key by canonical local ids (#156): episode local id + the parent show's
    // local id (series_id). Equal to the upstream ids on a single instance.
    client.setQueryData([QueryKeys.Episodes, item.id], item);

    client.setQueryData(
      [QueryKeys.Series, item.series_id, QueryKeys.Episodes, item.id],
      item,
    );
  });
};

export function useEpisodesBySeriesId(id: number) {
  const client = useQueryClient();

  const query = useQuery({
    queryKey: [QueryKeys.Series, id, QueryKeys.Episodes, QueryKeys.All],
    queryFn: () => api.episodes.bySeriesId([id]),
  });

  useEffect(() => {
    if (query.isSuccess && query.data) {
      cacheEpisodes(client, query.data);
    }
  }, [query.isSuccess, query.data, client]);

  return query;
}

export function useEpisodeWantedPagination(
  fetchAll = false,
  sourceKeys: MediaSourceKey[] = [],
  includeSources = false,
) {
  return usePaginationQuery(
    [QueryKeys.Series, QueryKeys.Wanted, { sourceKeys, includeSources }],
    (param) =>
      api.episodes.wanted(
        {
          ...param,
          sourceKeys: sourceKeys.length ? sourceKeys : undefined,
        },
        includeSources,
      ),
    false,
    fetchAll,
    true,
    false,
    true,
  );
}

export function useEpisodeBlacklist(scope: Blacklist.Scope = {}) {
  return useQuery({
    queryKey: [
      QueryKeys.Series,
      QueryKeys.Episodes,
      QueryKeys.Blacklist,
      scope,
    ],
    queryFn: ({ signal }) => api.episodes.blacklist(scope, signal),
    placeholderData: undefined,
  });
}

export function useEpisodeAddBlacklist() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Series, QueryKeys.Episodes, QueryKeys.Blacklist],

    mutationFn: (param: {
      seriesId: number;
      episodeId: number;
      form: FormType.AddBlacklist;
    }) => {
      const { seriesId, episodeId, form } = param;
      return api.episodes.addBlacklist(seriesId, episodeId, form);
    },

    onSuccess: (data, param) => {
      void client.invalidateQueries({
        queryKey: [QueryKeys.Series, QueryKeys.Episodes, QueryKeys.Blacklist],
      });

      // Prefix, not [Series, seriesId]. Series queries are cached under the
      // canonical LOCAL id while seriesId here is the upstream one, so the old
      // key matched nothing and the series detail kept showing a blacklisted
      // subtitle until something else happened to refresh it. Unlike the
      // sibling hooks there is no other broad invalidation here to cover it.
      void client.invalidateQueries({
        queryKey: [QueryKeys.Series],
      });
      const refreshHistory = () =>
        invalidateEpisodeHistory(client, {
          seriesId: param.seriesId,
          episodeId: param.episodeId,
          arrInstanceId: param.form.arr_instance_id,
        });
      // Clear the deleted subtitle's score immediately, then refresh again
      // when its replacement search finishes, including when the socket is down.
      if (typeof data?.job_id === "number") {
        whenJobFinishes(client, data.job_id, () => {
          void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
          void refreshHistory();
        });
      }
      return refreshHistory();
    },
  });
}

export function useEpisodeDeleteBlacklist() {
  return useDeleteBlacklistMutation(
    [QueryKeys.Series, QueryKeys.Episodes, QueryKeys.Blacklist],
    (removal) => api.episodes.deleteBlacklist(removal),
  );
}

export function useEpisodeHistoryPagination(
  includeEmbedded = false,
  options: History.PageOptions = {},
  enabled = true,
) {
  return usePaginationQuery(
    [
      QueryKeys.Series,
      QueryKeys.Episodes,
      QueryKeys.History,
      includeEmbedded,
      options,
    ],
    (param) =>
      api.episodes.history({
        ...param,
        includeEmbedded,
        ...options,
      }),
    false,
    false,
    enabled,
    false,
    true,
  );
}

export function useEpisodeHistory(episodeId?: number) {
  return useQuery({
    queryKey: [
      QueryKeys.Series,
      QueryKeys.Episodes,
      QueryKeys.History,
      episodeId,
    ],

    queryFn: () => {
      if (episodeId) {
        return api.episodes.historyBy(episodeId);
      }

      return [];
    },
  });
}

// One request per series detail page: the whole show's episode history, which
// the episodes table maps to per-subtitle scores. Distinct from
// useEpisodeHistory (a single episode) above.
export function useEpisodesHistory(seriesId?: number) {
  return useQuery({
    queryKey: episodesHistoryKey(seriesId),
    queryFn: ({ signal }) => api.episodes.historyBySeriesId(seriesId!, signal),
    enabled: seriesId !== undefined && seriesId > 0,
    staleTime: 5 * 60 * 1000,
    // Do not show the previous series' scores while navigating between shows.
    placeholderData: undefined,
  });
}

type ForcedSearchParam = {
  seriesId: number;
  episodeId: number;
  arrInstanceId?: number;
};

/**
 * Set and clear the duplicate-search flag on one episode. Both refresh the
 * series pages, which read the flag off the episode.
 */
export function useEpisodeForcedSearch() {
  const client = useQueryClient();

  const refresh = () => {
    void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
    void client.invalidateQueries({ queryKey: [QueryKeys.Episodes] });
  };

  const set = useMutation({
    mutationKey: [QueryKeys.Series, QueryKeys.Episodes, "forced-search", "set"],
    mutationFn: ({ seriesId, episodeId, arrInstanceId }: ForcedSearchParam) =>
      api.episodes.setForcedSearch(seriesId, episodeId, arrInstanceId),
    onSettled: refresh,
  });

  const clear = useMutation({
    mutationKey: [
      QueryKeys.Series,
      QueryKeys.Episodes,
      "forced-search",
      "clear",
    ],
    mutationFn: ({ seriesId, episodeId, arrInstanceId }: ForcedSearchParam) =>
      api.episodes.clearForcedSearch(seriesId, episodeId, arrInstanceId),
    onSettled: refresh,
  });

  return { set, clear };
}

export function useEpisodeWhisperOverride() {
  const client = useQueryClient();

  return useMutation({
    mutationKey: [QueryKeys.Series, QueryKeys.Episodes, "whisper-override"],
    mutationFn: ({
      id,
      whisperFallback,
      arrInstanceId,
    }: {
      id: number;
      whisperFallback: boolean | null;
      arrInstanceId?: number;
    }) => api.episodes.setWhisperFallback(id, whisperFallback, arrInstanceId),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
      void client.invalidateQueries({ queryKey: [QueryKeys.Episodes] });
    },
  });
}

export function useEpisodeWhisperTranscribe() {
  const client = useQueryClient();

  return useMutation({
    mutationKey: [QueryKeys.Series, QueryKeys.Episodes, "whisper-transcribe"],
    mutationFn: ({
      seriesId,
      episodeId,
      form,
      arrInstanceId,
    }: {
      seriesId: number;
      episodeId: number;
      form: FormType.WhisperTranscribe;
      arrInstanceId?: number;
    }) =>
      api.episodes.transcribeWithWhisper(
        seriesId,
        episodeId,
        form,
        arrInstanceId,
      ),
    onSuccess: (data, param) =>
      refreshWhenJobFinishes(client, data?.job_id, () => {
        void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
        void client.invalidateQueries({ queryKey: [QueryKeys.Episodes] });
        void invalidateEpisodeHistory(client, {
          seriesId: param.seriesId,
          arrInstanceId: param.arrInstanceId,
        });
      }),
  });
}

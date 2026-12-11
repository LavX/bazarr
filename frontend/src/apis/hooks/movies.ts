import { useEffect } from "react";
import {
  QueryClient,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { refreshWhenJobFinishes } from "@/apis/hooks/jobWatch";
import { usePaginationQuery } from "@/apis/queries/hooks";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { useDeleteBlacklistMutation } from "./blacklistMutations";

const cacheMovies = (client: QueryClient, movies: Item.Movie[]) => {
  movies.forEach((item) => {
    // Key by the canonical local id (#156) so a detail fetch by local id hits
    // the list-populated cache. id == radarrId on a single default instance.
    client.setQueryData([QueryKeys.Movies, item.id], item);
  });
};

export function useMovieById(id: number) {
  return useQuery({
    queryKey: [QueryKeys.Movies, id],

    queryFn: async () => {
      const response = await api.movies.movies([id]);
      return response.length > 0 ? response[0] : undefined;
    },
  });
}

export function useMovies() {
  const client = useQueryClient();

  const query = useQuery({
    queryKey: [QueryKeys.Movies, QueryKeys.All],
    queryFn: () => api.movies.movies(),
  });

  useEffect(() => {
    if (query.isSuccess && query.data) {
      cacheMovies(client, query.data);
    }
  }, [query.isSuccess, query.data, client]);

  return query;
}

export function useMoviesPagination(fetchAll = false, includeScores = false) {
  return usePaginationQuery(
    [QueryKeys.Movies],
    (param) => api.movies.moviesBy(param, includeScores),
    true,
    fetchAll,
    true,
    includeScores,
  );
}

export function useMovieModification() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Movies],
    mutationFn: (form: FormType.ModifyItem) => api.movies.modify(form),

    onSuccess: (_, form) => {
      form.id.forEach((v) => {
        void client.invalidateQueries({
          queryKey: [QueryKeys.Movies, v],
        });
      });

      // TODO: query less
      void client.invalidateQueries({
        queryKey: [QueryKeys.Movies],
      });
    },
  });
}

export function useMovieAction() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Actions, QueryKeys.Movies],
    mutationFn: (form: FormType.MoviesAction) => api.movies.action(form),

    // Scan disk and sync are queued jobs, and what they change is only there
    // once they have finished. The actions that answer at once refresh now.
    onSuccess: (data) =>
      refreshWhenJobFinishes(client, data?.job_id, () => {
        void client.invalidateQueries({
          queryKey: [QueryKeys.Movies],
        });
      }),
  });
}

export function useMovieWantedPagination(
  fetchAll = false,
  sourceKeys: MediaSourceKey[] = [],
  includeSources = false,
) {
  return usePaginationQuery(
    [QueryKeys.Movies, QueryKeys.Wanted, { sourceKeys, includeSources }],
    (param) =>
      api.movies.wanted(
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

export function useMovieBlacklist(scope: Blacklist.Scope = {}) {
  return useQuery({
    queryKey: [QueryKeys.Movies, QueryKeys.Blacklist, scope],
    queryFn: ({ signal }) => api.movies.blacklist(scope, signal),
    placeholderData: undefined,
  });
}

export function useMovieAddBlacklist() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Movies, QueryKeys.Blacklist],

    mutationFn: (param: { id: number; form: FormType.AddBlacklist }) => {
      const { id, form } = param;
      return api.movies.addBlacklist(id, form);
    },

    onSuccess: () => {
      void client.invalidateQueries({
        queryKey: [QueryKeys.Movies, QueryKeys.Blacklist],
      });

      // Prefix, not [Movies, id]. Movies are cached under the canonical LOCAL
      // id while callers pass the upstream radarrId, so the old key matched
      // nothing and the detail page kept showing a blacklisted subtitle. Unlike
      // the sibling movie hooks there is no other broad invalidation here.
      void client.invalidateQueries({
        queryKey: [QueryKeys.Movies],
      });
    },
  });
}

export function useMovieDeleteBlacklist() {
  return useDeleteBlacklistMutation(
    [QueryKeys.Movies, QueryKeys.Blacklist],
    (removal) => api.movies.deleteBlacklist(removal),
  );
}

export function useMovieHistoryPagination(
  includeEmbedded = false,
  options: History.PageOptions = {},
  enabled = true,
) {
  return usePaginationQuery(
    [QueryKeys.Movies, QueryKeys.History, includeEmbedded, options],
    (param) =>
      api.movies.history({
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

export function useMovieHistory(movieId?: number) {
  return useQuery({
    queryKey: [QueryKeys.Movies, QueryKeys.History, movieId],

    queryFn: () => {
      if (movieId) {
        return api.movies.historyBy(movieId);
      }

      return [];
    },
  });
}

export function useMovieWhisperTranscribe() {
  const client = useQueryClient();

  return useMutation({
    mutationKey: [QueryKeys.Movies, "whisper-transcribe"],
    mutationFn: ({
      radarrId,
      form,
      arrInstanceId,
    }: {
      radarrId: number;
      form: FormType.WhisperTranscribe;
      arrInstanceId?: number;
    }) => api.movies.transcribeWithWhisper(radarrId, form, arrInstanceId),
    onSuccess: (data) =>
      refreshWhenJobFinishes(client, data?.job_id, () => {
        void client.invalidateQueries({ queryKey: [QueryKeys.Movies] });
      }),
  });
}

import {
  QueryClient,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { refreshWhenJobFinishes } from "@/apis/hooks/jobWatch";
import { QueryKeys } from "@/apis/queries/keys";
import client from "@/apis/raw/client";

export type CombineScope =
  | { kind: "movie"; radarrId: number; arrInstanceId?: number }
  | { kind: "episode"; episodeId: number; arrInstanceId?: number }
  | { kind: "series"; seriesId: number; arrInstanceId?: number }
  | { kind: "sports"; eventId: number; arrInstanceId?: number }
  | { kind: "sportsLeague"; leagueId: number; arrInstanceId?: number }
  | {
      kind: "source";
      itemId: number;
      validate: (body: Api.CombineRequest) => Promise<void>;
    };

function buildPath(scope: CombineScope): string {
  switch (scope.kind) {
    case "movie":
      return `/movies/${scope.radarrId}/subtitles/combine`;
    case "episode":
      return `/episodes/${scope.episodeId}/subtitles/combine`;
    case "series":
      return `/series/${scope.seriesId}/subtitles/combine`;
    case "sports":
      return `/sports/events/${scope.eventId}/subtitles/combine`;
    case "sportsLeague":
      return `/sports/leagues/${scope.leagueId}/subtitles/combine`;
    case "source":
      return `/sources/items/${scope.itemId}/subtitles/combine`;
  }
}

export function useCombineSubtitles() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (params: {
      scope: CombineScope;
      body: Api.CombineRequest;
    }) => {
      const { scope, body } = params;
      if (scope.kind === "source") await scope.validate(body);
      const response = await client.axios.post<Api.CombineResult>(
        buildPath(scope),
        body,
        scope.kind === "source"
          ? undefined
          : { params: { arr_instance_id: scope.arrInstanceId } },
      );
      return response.data;
    },
    onSuccess: (data, variables) => {
      // A series or league combine is queued as one job: refresh when it
      // finishes rather than now, before anything was built.
      if (data?.status === "queued") {
        return refreshWhenJobFinishes(qc, data.job_id, () =>
          invalidateScope(qc, variables.scope),
        );
      } else {
        invalidateScope(qc, variables.scope);
        return undefined;
      }
    },
  });
}

function invalidateScope(qc: QueryClient, scope: CombineScope) {
  switch (scope.kind) {
    case "movie":
      // The prefix alone. Movie queries are cached under the canonical
      // LOCAL id while the scope carries the upstream radarrId, so a key
      // built from it matched nothing, and the prefix below covers every
      // movie query anyway.
      void qc.invalidateQueries({ queryKey: [QueryKeys.Movies] });
      break;
    case "episode":
      // The single-episode cache is keyed [Episodes, episodeId], but the
      // episodes table is keyed [Series, seriesId, Episodes, All], which the
      // former does not prefix-match, so the new combined subtitle stayed
      // invisible until a broader refetch. The episode scope carries no
      // seriesId, so invalidate the Series tree too; only the active series'
      // episode query refetches immediately, the rest just go stale.
      void qc.invalidateQueries({
        queryKey: [QueryKeys.Episodes, scope.episodeId],
      });
      void qc.invalidateQueries({ queryKey: [QueryKeys.Series] });
      break;
    case "series":
      // Likewise: the scope carries the upstream sonarrSeriesId and series
      // queries are cached under the local id.
      void qc.invalidateQueries({ queryKey: [QueryKeys.Series] });
      break;
    case "sports":
    case "sportsLeague":
      // The events table is keyed under the league, which the event scope
      // does not carry, so invalidate the whole sports tree the way the
      // episode case invalidates the series tree.
      void qc.invalidateQueries({ queryKey: [QueryKeys.Sports] });
      break;
    case "source":
      void qc.invalidateQueries({ queryKey: ["source-detail"] });
      break;
  }
}

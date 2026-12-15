import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { invalidateEpisodeHistory } from "@/apis/queries/episodeHistory";
import { usePaginationQuery } from "@/apis/queries/hooks";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { refreshWhenJobFinishes } from "./jobWatch";

export function useSeriesById(id: number) {
  return useQuery({
    queryKey: [QueryKeys.Series, id],

    queryFn: async () => {
      const response = await api.series.series([id]);
      return response.length > 0 ? response[0] : undefined;
    },
  });
}

export function useSeriesPagination(fetchAll = false, includeScores = false) {
  return usePaginationQuery(
    [QueryKeys.Series],
    (param) => api.series.seriesBy(param, includeScores),
    true,
    fetchAll,
    true,
    includeScores,
  );
}

export function useSeriesModification() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Series],
    mutationFn: (form: FormType.ModifyItem) => api.series.modify(form),

    onSuccess: (_, form) => {
      form.id.forEach((v) => {
        void client.invalidateQueries({
          queryKey: [QueryKeys.Series, v],
        });
      });
      void client.invalidateQueries({
        queryKey: [QueryKeys.Series],
      });
    },
  });
}

export function useSeriesAction() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [QueryKeys.Actions, QueryKeys.Series],
    mutationFn: (form: FormType.SeriesAction) => api.series.action(form),

    onSuccess: (data, form) => {
      const refresh = () => {
        void client.invalidateQueries({
          queryKey: [QueryKeys.Series],
        });
        if ("seriesid" in form) {
          return invalidateEpisodeHistory(client, {
            seriesId: form.seriesid,
            arrInstanceId: form.arr_instance_id,
          });
        }
      };
      return refreshWhenJobFinishes(client, data?.job_id, refresh);
    },
  });
}

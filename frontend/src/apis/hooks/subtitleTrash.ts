import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";

export function useSubtitleTrash(params?: {
  start?: number;
  length?: number;
  media_type?: string;
  action_type?: string;
  search?: string;
}) {
  return useQuery({
    queryKey: [QueryKeys.SubtitleTrash, params ?? {}],
    queryFn: () => api.subtitles.listTrash(params),
  });
}

export function useRestoreSubtitleTrash() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      trashId,
      overwrite = false,
    }: {
      trashId: number;
      overwrite?: boolean;
    }) => api.subtitles.restoreTrash(trashId, overwrite),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: [QueryKeys.SubtitleTrash] });
      void client.invalidateQueries({ queryKey: [QueryKeys.History] });
      void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
      void client.invalidateQueries({ queryKey: [QueryKeys.Movies] });
      void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
    },
  });
}

export function useDeleteSubtitleTrash() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (trashId: number) => api.subtitles.deleteTrash(trashId),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: [QueryKeys.SubtitleTrash] });
    },
  });
}

export function usePurgeSubtitleTrash() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (mode: "expired" | "all") => api.subtitles.purgeTrash(mode),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: [QueryKeys.SubtitleTrash] });
    },
  });
}

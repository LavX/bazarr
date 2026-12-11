import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSystemStatus } from "@/apis/hooks/system";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import type { WhisperSavePayload } from "@/apis/raw/whisper";

export function useWhisperPluginInstalled(): boolean {
  const { data } = useSystemStatus();
  return data?.whisper_plugin_installed === true;
}

export function useWhisperSettings(enabled = true) {
  return useQuery({
    queryKey: [QueryKeys.Whisper, QueryKeys.Settings],
    queryFn: () => api.whisper.settings(),
    enabled,
  });
}

export function useSaveWhisperSettings() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (payload: WhisperSavePayload) =>
      api.whisper.saveSettings(payload),
    onSuccess: (data) => {
      client.setQueryData([QueryKeys.Whisper, QueryKeys.Settings], data);
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, "status"],
      });
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Settings],
      });
    },
  });
}

export function useTestWhisperConnection() {
  return useMutation({
    mutationFn: (draft: WhisperSavePayload) =>
      api.whisper.testConnection(draft),
  });
}

export function useWhisperModels() {
  return useMutation({
    mutationFn: (draft: WhisperSavePayload) => api.whisper.listModels(draft),
  });
}

export function useDownloadWhisperModel() {
  return useMutation({
    mutationFn: ({
      model,
      draft,
      customModelName,
    }: {
      model: string;
      draft?: WhisperSavePayload;
      customModelName?: string;
    }) => api.whisper.downloadModel(model, draft, customModelName),
  });
}

export function useDeleteWhisperModel() {
  return useMutation({
    mutationFn: ({
      model,
      draft,
    }: {
      model: string;
      draft?: WhisperSavePayload;
    }) => api.whisper.deleteModel(model, draft),
  });
}

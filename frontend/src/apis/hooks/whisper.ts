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
  const client = useQueryClient();
  return useMutation({
    mutationFn: (draft: WhisperSavePayload) =>
      api.whisper.testConnection(draft),
    onSettled: () => {
      void client.invalidateQueries({
        queryKey: [QueryKeys.Whisper, "gpu-status"],
      });
    },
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

export function useWhisperGpuStatus(
  serviceId: string | undefined,
  enabled: boolean,
  pollActive: boolean,
) {
  return useQuery({
    queryKey: [QueryKeys.Whisper, "gpu-status", serviceId ?? ""],
    queryFn: () => api.whisper.getGpuStatus(serviceId || undefined),
    enabled,
    refetchInterval: (query) => {
      const svcs = query.state.data?.gpu_services ?? [];
      const busy = svcs.some(
        (s) =>
          s.prepare?.phase === "pulling" || s.prepare?.phase === "starting",
      );
      return pollActive || busy ? 1500 : false;
    },
  });
}

export function usePrepareWhisperGpu() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (serviceId?: string) =>
      api.whisper.prepareGpuService(serviceId),
    onSuccess: (data, serviceId) => {
      const targetKey = serviceId ?? "";
      client.setQueryData([QueryKeys.Whisper, "gpu-status", targetKey], data);
      if (targetKey !== "") {
        client.setQueryData([QueryKeys.Whisper, "gpu-status", ""], data);
      }
      if (data.selected?.id && data.selected.id !== targetKey) {
        client.setQueryData(
          [QueryKeys.Whisper, "gpu-status", data.selected.id],
          data,
        );
      }
      void client.invalidateQueries({
        queryKey: [QueryKeys.Whisper, "gpu-status"],
      });
    },
  });
}

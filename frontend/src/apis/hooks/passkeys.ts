import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";

export const PASSKEYS_QUERY_KEY = [
  QueryKeys.System,
  QueryKeys.Passkeys,
] as const;

export function usePasskeys(enabled = true) {
  return useQuery({
    queryKey: PASSKEYS_QUERY_KEY,
    queryFn: () => api.passkeys.list(),
    enabled,
  });
}

export function useRenamePasskey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, nickname }: { id: string; nickname: string }) =>
      api.passkeys.rename(id, nickname),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: PASSKEYS_QUERY_KEY });
    },
  });
}

export function useDeletePasskey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.passkeys.remove(id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: PASSKEYS_QUERY_KEY });
    },
  });
}

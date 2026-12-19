import {
  QueryClient,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { refreshWhenJobFinishes } from "@/apis/hooks/jobWatch";
import { QueryKeys, subtitleContentsQueryKeys } from "@/apis/queries/keys";
import { invalidateSportsSource } from "@/apis/queries/sourceDetails";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import type {
  PluginActionPreviewRequest,
  PluginActionRunRequest,
} from "@/apis/raw/pluginTools";

export const pluginActionsQueryKey = [
  QueryKeys.Plugins,
  QueryKeys.Actions,
] as const;

export const PLUGIN_ACTIONS_STALE_TIME = 30_000;

function refreshPluginActionTarget(
  client: QueryClient,
  payload: PluginActionRunRequest,
) {
  const { media_type: mediaType, id } = payload;
  void client.invalidateQueries({
    queryKey: subtitleContentsQueryKeys.media(mediaType, id),
  });
  if (mediaType === "episode") {
    void client.invalidateQueries({ queryKey: [QueryKeys.Episodes, id] });
    void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
  } else if (mediaType === "sports") {
    void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
  } else if (mediaType === "source") {
    void client.invalidateQueries({ queryKey: ["source-detail"] });
    void client.invalidateQueries({
      queryKey: [QueryKeys.Subtitles, "content", "source", id],
    });
    void client.invalidateQueries({
      queryKey: [QueryKeys.Subtitles, "source", id],
    });
    void invalidateSportsSource(client, {});
  } else {
    void client.invalidateQueries({ queryKey: [QueryKeys.Movies] });
  }
}

export function usePluginActions() {
  return useQuery({
    queryKey: pluginActionsQueryKey,
    queryFn: ({ signal }) =>
      withInlineErrors(() => api.pluginTools.list(signal)),
    staleTime: PLUGIN_ACTIONS_STALE_TIME,
    retry: false,
  });
}

export function useRunPluginAction() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...pluginActionsQueryKey, "run"],
    mutationFn: (payload: PluginActionRunRequest) =>
      withInlineErrors(() => api.pluginTools.run(payload)),
    onSuccess: (result, payload) => {
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Jobs],
      });
      void refreshWhenJobFinishes(client, result.job_id, () =>
        refreshPluginActionTarget(client, payload),
      );
    },
  });
}

export function usePreviewPluginAction() {
  return useMutation({
    mutationKey: [...pluginActionsQueryKey, "preview"],
    mutationFn: (payload: PluginActionPreviewRequest) =>
      withInlineErrors(() => api.pluginTools.preview(payload)),
  });
}

export function normalizeSubtitleFormat(value: string): string {
  return value.trim().replace(/^\./, "").toLowerCase();
}

export function extractSubtitleFormat(
  path: string | null | undefined,
): string | null {
  if (!path) return null;
  const trimmed = path.trim();
  const dot = trimmed.lastIndexOf(".");
  const slash = Math.max(trimmed.lastIndexOf("/"), trimmed.lastIndexOf("\\"));
  if (dot <= slash || dot === trimmed.length - 1) return null;
  const ext = trimmed.slice(dot + 1).toLowerCase();
  return ext || null;
}

export function actionMatchesMediaTypes(
  action: { media_types: readonly string[] },
  mediaTypes: readonly string[],
): boolean {
  if (mediaTypes.length === 0) return false;
  if (action.media_types.length === 0) return true;
  const allowed = new Set(action.media_types.map((t) => t.toLowerCase()));
  return mediaTypes.every((type) => allowed.has(type.toLowerCase()));
}

export function actionMatchesFormats(
  action: { formats: readonly string[] },
  formats: readonly string[],
): boolean {
  if (action.formats.length === 0 || formats.length === 0) return true;
  const allowed = new Set(action.formats.map(normalizeSubtitleFormat));
  return formats.every((fmt) => allowed.has(normalizeSubtitleFormat(fmt)));
}

export function groupPluginActions<T extends { group: string }>(
  actions: readonly T[],
): { group: string; actions: T[] }[] {
  const buckets = new Map<string, T[]>();
  for (const action of actions) {
    const label = action.group.trim() || "Plugin Tools";
    const existing = buckets.get(label);
    if (existing) {
      existing.push(action);
    } else {
      buckets.set(label, [action]);
    }
  }
  return Array.from(buckets, ([group, items]) => ({ group, actions: items }));
}

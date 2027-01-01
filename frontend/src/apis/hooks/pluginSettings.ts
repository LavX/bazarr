import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { pluginActionsQueryKey } from "@/apis/hooks/pluginTools";
import { usePermissions } from "@/apis/hooks/session";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import type {
  LinkedServices,
  PluginActionPayload,
  PluginActionResult,
  PluginSettingsDraft,
  PluginSettingsSavePayload,
} from "@/apis/raw/pluginSettings";

const pagesKey = [QueryKeys.PluginSettings, "pages"] as const;
const settingsKey = (pluginId: string) =>
  [QueryKeys.PluginSettings, pluginId, QueryKeys.Settings] as const;
const serviceStatusKey = (pluginId: string, serviceId: string) =>
  [QueryKeys.PluginSettings, pluginId, "service-status", serviceId] as const;

// Every failure here is reported next to the control that caused it (or, for the nav and the status
// poll, not at all), so none of these requests raise the client's generic toast.
const quiet = withInlineErrors;

/** Built-in host actions every page with a service picker may call. */
export const PREPARE_SERVICE_ACTION = "prepare_service";
export const SERVICE_STATUS_ACTION = "service_status";

/** Every installed plugin that declares a settings page, in the order the server lists them. */
export function usePluginSettingsPages() {
  const { can } = usePermissions();
  return useQuery({
    queryKey: pagesKey,
    queryFn: () => quiet(() => api.pluginSettings.pages()),
    enabled: can("admin"),
    staleTime: 30_000,
  });
}

export function usePluginSettings(pluginId: string) {
  return useQuery({
    queryKey: settingsKey(pluginId),
    queryFn: () => quiet(() => api.pluginSettings.settings(pluginId)),
    enabled: pluginId !== "",
    retry: false,
  });
}

export function useSavePluginSettings(pluginId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (payload: PluginSettingsSavePayload) =>
      quiet(() => api.pluginSettings.save(pluginId, payload)),
    onSuccess: (data) => {
      client.setQueryData(settingsKey(pluginId), data);
      void client.invalidateQueries({ queryKey: pagesKey });
      void client.invalidateQueries({ queryKey: pluginActionsQueryKey });
      void client.invalidateQueries({ queryKey: [QueryKeys.System, "status"] });
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Settings],
      });
    },
  });
}

export function useTestPluginSettings(pluginId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (draft: PluginSettingsDraft) =>
      quiet(() => api.pluginSettings.test(pluginId, draft)),
    onSuccess: (result) => {
      if (result?.pending) {
        void client.invalidateQueries({
          queryKey: [QueryKeys.System, QueryKeys.Jobs],
        });
      }
    },
    onSettled: () => {
      void client.invalidateQueries({
        queryKey: [QueryKeys.PluginSettings, pluginId, "service-status"],
      });
    },
  });
}

export function usePluginFieldOptions(pluginId: string) {
  return useMutation({
    mutationFn: ({
      field,
      draft,
    }: {
      field: string;
      draft: PluginSettingsDraft;
    }) => quiet(() => api.pluginSettings.options(pluginId, field, draft)),
  });
}

export function usePluginAction(pluginId: string) {
  return useMutation({
    mutationFn: ({
      actionId,
      payload,
    }: {
      actionId: string;
      payload: PluginActionPayload;
    }) =>
      quiet(() =>
        api.pluginSettings.action<PluginActionResult>(
          pluginId,
          actionId,
          payload,
        ),
      ),
  });
}

function isBusy(status: LinkedServices | undefined) {
  return (status?.services ?? []).some(
    (svc) =>
      svc.prepare?.phase === "pulling" || svc.prepare?.phase === "starting",
  );
}

/**
 * Live status of the services a page links to. Polls while a prepare runs or while the caller waits on
 * one (a test that came back pending).
 */
export function useLinkedServiceStatus(
  pluginId: string,
  serviceId: string,
  config: PluginSettingsDraft["config"],
  enabled: boolean,
  pollActive: boolean,
) {
  return useQuery({
    queryKey: serviceStatusKey(pluginId, serviceId),
    queryFn: () =>
      quiet(() =>
        api.pluginSettings.action<LinkedServices>(
          pluginId,
          SERVICE_STATUS_ACTION,
          {
            // eslint-disable-next-line camelcase -- backend API transport field name
            service_id: serviceId || undefined,
            config,
          },
        ),
      ),
    enabled,
    refetchInterval: (query) =>
      pollActive || isBusy(query.state.data) ? 1500 : false,
  });
}

export function usePrepareLinkedService(pluginId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      serviceId,
      config,
    }: {
      serviceId: string;
      config: PluginSettingsDraft["config"];
    }) =>
      quiet(() =>
        api.pluginSettings.action<LinkedServices>(
          pluginId,
          PREPARE_SERVICE_ACTION,
          // eslint-disable-next-line camelcase -- backend API transport field name
          { service_id: serviceId, config },
        ),
      ),
    onSuccess: (data, { serviceId }) => {
      client.setQueryData(serviceStatusKey(pluginId, serviceId), data);
      void client.invalidateQueries({
        queryKey: [QueryKeys.PluginSettings, pluginId, "service-status"],
      });
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Jobs],
      });
    },
  });
}

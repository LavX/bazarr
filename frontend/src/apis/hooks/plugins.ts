import {
  QueryClient,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { usePermissions } from "@/apis/hooks/session";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { inlineWhen, withInlineErrors } from "@/apis/raw/inlineWrites";
import type {
  MediaPanelType,
  PluginInstallRequest,
  PluginRollbackRequest,
  PluginUpdateApplyRequest,
} from "@/apis/raw/plugins";
import { waitForJob } from "@/utilities/jobs";

const pluginsKey = [QueryKeys.Plugins];
/** The second part of the key of every consent read. */
export const CONSENT = "consent";
const PLUGIN_UI_STALE_TIME = 30_000;

export const uiSlotsQueryKey = [QueryKeys.Plugins, "ui-slots"] as const;

export function mediaPanelsQueryKey(mediaType: MediaPanelType) {
  return [QueryKeys.Plugins, "media-panels", mediaType] as const;
}

/**
 * An install or an update changes what the plugin routes list, what the Subtitle Hub lists, the engines
 * the Translation page offers and the plugin settings pages, so all of them are asked again once one has
 * settled.
 */
function useRefreshAfterChange({
  awaitInstallState = false,
}: { awaitInstallState?: boolean } = {}) {
  const client = useQueryClient();
  return () => {
    const installationsRefresh = client.invalidateQueries({
      queryKey: [...pluginsKey, "installations"],
    });
    const jobsRefresh = client.invalidateQueries({
      queryKey: [...pluginsKey, QueryKeys.Jobs],
    });
    const providerHubProvidersRefresh = client.invalidateQueries({
      queryKey: [QueryKeys.ProviderHub],
      exact: true,
    });
    // What a dialog is showing is not asked again behind it: it was read for one set, and the dialog
    // asks again itself when the server says that set changed.
    void client.invalidateQueries({
      queryKey: pluginsKey,
      predicate: (query) =>
        query.queryKey[1] !== CONSENT &&
        query.queryKey[1] !== "installations" &&
        query.queryKey[1] !== QueryKeys.Jobs,
    });
    void client.invalidateQueries({
      queryKey: [QueryKeys.ProviderHub],
      predicate: (query) => query.queryKey.length > 1,
    });
    void client.invalidateQueries({ queryKey: [QueryKeys.Translation] });
    void client.invalidateQueries({ queryKey: [QueryKeys.PluginSettings] });
    void client.invalidateQueries({
      queryKey: [QueryKeys.System, "status"],
    });
    if (!awaitInstallState) {
      return;
    }
    return Promise.all([
      installationsRefresh,
      jobsRefresh,
      providerHubProvidersRefresh,
    ]).then(() => undefined);
  };
}

/**
 * Waits for a job the way every plugin action does, after the list of jobs has been read again, so the
 * cards say what the job is doing from its first moment and not only once it is over.
 */
function waitForPluginJob(
  client: QueryClient,
  jobId: Parameters<typeof waitForJob>[1],
) {
  void client.invalidateQueries({ queryKey: [...pluginsKey, QueryKeys.Jobs] });
  void client.invalidateQueries({
    queryKey: [QueryKeys.System, QueryKeys.Jobs],
  });
  return waitForJob(client, jobId);
}

/** The catalog, all of it, or one kind of it. */
export function usePluginCatalog(kind?: string) {
  return useQuery({
    queryKey: [...pluginsKey, "catalog", kind ?? QueryKeys.All],
    queryFn: () => api.plugins.catalog(kind),
  });
}

export function usePluginInstallations(kind?: string, enabled = true) {
  return useQuery({
    queryKey: [...pluginsKey, "installations", kind ?? QueryKeys.All],
    queryFn: () => api.plugins.installations(kind),
    enabled,
    refetchOnMount: "always",
    refetchInterval: 10_000,
  });
}

/** One installation, for the dialog that shows what an update changes in it. Null asks for nothing. */
export function usePluginInstallation(
  id: string | null,
  options?: { staleTime?: number; refetchOnMount?: "always" | boolean },
) {
  return useQuery({
    queryKey: [...pluginsKey, "installation", id],
    queryFn: () => withInlineErrors(() => api.plugins.installation(id!)),
    enabled: id !== null,
    retry: false,
    refetchOnWindowFocus: false,
    staleTime: options?.staleTime,
    refetchOnMount: options?.refetchOnMount,
  });
}

/** Active, enabled plugin sidebar pages and dashboard widgets. */
export function usePluginUiSlots() {
  const { can } = usePermissions();
  return useQuery({
    queryKey: uiSlotsQueryKey,
    queryFn: ({ signal }) =>
      withInlineErrors(() => api.plugins.fetchUiSlots(signal)),
    enabled: can("admin"),
    staleTime: PLUGIN_UI_STALE_TIME,
    retry: false,
  });
}

/** Active, enabled plugin media panels declared for one media type. */
export function usePluginMediaPanels(
  mediaType: MediaPanelType,
  enabled = true,
) {
  return useQuery({
    queryKey: mediaPanelsQueryKey(mediaType),
    queryFn: ({ signal }) =>
      withInlineErrors(() => api.plugins.fetchMediaPanels(mediaType, signal)),
    enabled,
    staleTime: PLUGIN_UI_STALE_TIME,
    retry: false,
  });
}

/** A job that has not finished. */
export const jobIsOpen = (job: { state?: string }) =>
  job.state === "pending" || job.state === "running";

export function usePluginJobs() {
  return useQuery({
    queryKey: [...pluginsKey, QueryKeys.Jobs],
    queryFn: () => api.plugins.jobs(),
    // Cards say "Installing" or "Rebuilding" while a job runs, so the list is read again until it ends.
    // A slow read while nothing is open finds a job somebody else started.
    refetchInterval: (query) =>
      query.state.data?.some(jobIsOpen) ? 3_000 : 15_000,
  });
}

/** The recent output of one plugin. Asked only while a person has the log open. */
export function usePluginLog(id: string | null) {
  return useQuery({
    queryKey: [...pluginsKey, "log", id],
    queryFn: () => api.plugins.log(id!),
    enabled: id !== null,
    gcTime: 0,
    refetchInterval: 5_000,
  });
}

/** What installing the entry and everything it needs would add. Asked once per set, never refetched behind the dialog. */
export function usePluginInstallConsent(
  request: { source: string; id: string; version: string } | null,
) {
  return useQuery({
    queryKey: [...pluginsKey, CONSENT, "install", request],
    // The dialog says why a read was refused, so the client's own toast would say it twice.
    queryFn: () =>
      withInlineErrors(() =>
        api.plugins.installConsent(
          request!.source,
          request!.id,
          request!.version,
        ),
      ),
    enabled: request !== null,
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

export function usePluginLocalInstallConsent(file: File | null) {
  const fileKey = file ? [file.name, file.size, file.lastModified] : null;
  return useQuery({
    queryKey: [...pluginsKey, CONSENT, "install-local", fileKey],
    queryFn: () =>
      withInlineErrors(() => api.plugins.localInstallConsent(file!)),
    enabled: file !== null,
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

export function usePluginUpdateConsent(id: string | null) {
  return useQuery({
    queryKey: [...pluginsKey, CONSENT, "update", id],
    queryFn: () => withInlineErrors(() => api.plugins.updateConsent(id!)),
    enabled: id !== null,
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/** A fresh rollback target and its access changes, kept stable until the person confirms or retries. */
export function usePluginRollbackPreview(id: string | null) {
  return useQuery({
    queryKey: [...pluginsKey, CONSENT, "rollback", id],
    queryFn: () => withInlineErrors(() => api.plugins.rollbackPreview(id!)),
    enabled: id !== null,
    staleTime: 0,
    gcTime: 0,
    placeholderData: undefined,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/**
 * Which of these plugins have an update that is held for the person's agreement: the server's own
 * summary of what the update adds says it needs consent. Read once per plugin and read again after any
 * install or update, because it is kept outside the keys a dialog reads under. A plugin whose summary
 * could not be read is left out, never guessed at.
 */
export function usePluginUpdatesNeedingConsent(ids: string[]): Set<string> {
  const results = useQueries({
    queries: ids.map((id) => ({
      queryKey: [...pluginsKey, "update-needs-consent", id],
      queryFn: () => withInlineErrors(() => api.plugins.updateConsent(id)),
      select: (delta: { needs_consent: boolean }) => delta.needs_consent,
      staleTime: 60_000,
      retry: false,
      refetchOnWindowFocus: false,
    })),
  });
  const needing = new Set<string>();
  ids.forEach((id, index) => {
    if (results[index]?.data === true) {
      needing.add(id);
    }
  });
  return needing;
}

export function usePluginRefreshCatalog({
  inlineErrors = false,
}: { inlineErrors?: boolean } = {}) {
  const refresh = useRefreshAfterChange();
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "refresh-catalog"],
    mutationFn: inlineWhen(inlineErrors, async () => {
      const { job_id: jobId } = await api.plugins.refreshCatalog();
      await waitForJob(client, jobId);
    }),
    onSettled: refresh,
  });
}

export function usePluginAddCatalogSource() {
  const refresh = useRefreshAfterChange();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "add-source"],
    mutationFn: (param: { name: string; url: string }) =>
      api.plugins.addCatalogSource(param.name, param.url),
    onSuccess: refresh,
  });
}

export function usePluginRemoveCatalogSource() {
  const refresh = useRefreshAfterChange();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "remove-source"],
    mutationFn: (name: string) => api.plugins.removeCatalogSource(name),
    onSuccess: refresh,
  });
}

export function usePluginPatchCatalogSource() {
  const refresh = useRefreshAfterChange();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "patch-source"],
    mutationFn: (param: { name: string; dev_ref?: string | null }) =>
      api.plugins.patchCatalogSource(param.name, {
        dev_ref: param.dev_ref,
      }),
    onSuccess: refresh,
  });
}

export function usePluginCheckUpdates() {
  const refresh = useRefreshAfterChange();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "check-updates"],
    mutationFn: () => api.plugins.checkUpdates(),
    onSuccess: refresh,
  });
}

/**
 * Resolves when the install job has finished and rejects with the request's refusal or the job's
 * reason. The caller reports it next to its own control.
 */
export function usePluginInstall({
  inlineErrors = false,
  onJobQueued,
}: {
  inlineErrors?: boolean;
  onJobQueued?: (jobId: number) => void;
} = {}) {
  const client = useQueryClient();
  const refresh = useRefreshAfterChange({ awaitInstallState: true });
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "install"],
    mutationFn: inlineWhen(
      inlineErrors,
      async (request: PluginInstallRequest) => {
        const { job_id: jobId } = await api.plugins.install(request);
        if (typeof jobId === "number") {
          onJobQueued?.(jobId);
        }
        await waitForPluginJob(client, jobId);
      },
    ),
    onSettled: refresh,
  });
}

export function usePluginInstallLocal({
  inlineErrors = false,
  onJobQueued,
}: {
  inlineErrors?: boolean;
  onJobQueued?: (jobId: number) => void;
} = {}) {
  const client = useQueryClient();
  const refresh = useRefreshAfterChange({ awaitInstallState: true });
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "install-local"],
    mutationFn: inlineWhen(
      inlineErrors,
      async ({ file, consent }: { file: File; consent?: string }) => {
        const { job_id: jobId } = await api.plugins.installLocal(file, consent);
        if (typeof jobId === "number") {
          onJobQueued?.(jobId);
        }
        await waitForPluginJob(client, jobId);
      },
    ),
    onSettled: refresh,
  });
}

export function usePluginApplyUpdate({
  inlineErrors = false,
  onJobQueued,
}: {
  inlineErrors?: boolean;
  onJobQueued?: (jobId: number) => void;
} = {}) {
  const client = useQueryClient();
  const refresh = useRefreshAfterChange({ awaitInstallState: true });
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "apply-update"],
    mutationFn: inlineWhen(
      inlineErrors,
      async (request: PluginUpdateApplyRequest) => {
        const { job_id: jobId } = await api.plugins.applyUpdate(request);
        if (typeof jobId === "number") {
          onJobQueued?.(jobId);
        }
        await waitForPluginJob(client, jobId);
      },
    ),
    // A failed update is recorded on the installation, so the lists are read again either way.
    onSettled: refresh,
  });
}

/** Turn a plugin on or off. A refusal (a plugin that needs it is on) is reported by the caller. */
export function usePluginSetEnabled() {
  const refresh = useRefreshAfterChange();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "set-enabled"],
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      withInlineErrors(() => api.plugins.setEnabled(id, enabled)),
    onSettled: refresh,
  });
}

/** Restore the exact previous release the person reviewed, through the normal activation path. */
export function usePluginRollback() {
  const refresh = useRefreshAfterChange();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "rollback"],
    mutationFn: ({ id, ...request }: PluginRollbackRequest & { id: string }) =>
      withInlineErrors(() => api.plugins.rollback(id, request)),
    retry: false,
    onSettled: refresh,
  });
}

/** Rebuild the plugin's environment. Resolves when the job has finished and rejects with its reason. */
export function usePluginRepair() {
  const client = useQueryClient();
  const refresh = useRefreshAfterChange();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "repair"],
    mutationFn: async (id: string) => {
      const { job_id: jobId } = await withInlineErrors(() =>
        api.plugins.repair(id),
      );
      await waitForPluginJob(client, jobId);
    },
    onSettled: refresh,
  });
}

export function usePluginRemove() {
  const client = useQueryClient();
  const refresh = useRefreshAfterChange();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "remove"],
    mutationFn: async ({ id, keepData }: { id: string; keepData: boolean }) => {
      const { job_id: jobId } = await withInlineErrors(() =>
        api.plugins.remove(id, keepData),
      );
      await waitForPluginJob(client, jobId);
    },
    onSettled: refresh,
  });
}

export function usePluginDismissReview() {
  const refresh = useRefreshAfterChange();
  return useMutation({
    mutationKey: [...pluginsKey, QueryKeys.Actions, "dismiss-review"],
    mutationFn: (id: string) => api.plugins.dismissReview(id),
    onSettled: refresh,
  });
}

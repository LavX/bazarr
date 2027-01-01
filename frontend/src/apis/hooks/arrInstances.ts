import { useEffect, useMemo } from "react";
import { showNotification } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AxiosError } from "axios";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import type {
  ArrInstance,
  ArrInstanceCreate,
  ArrInstanceDeleteConflict,
  ArrInstanceTest,
  ArrInstanceTestOverrides,
  ArrInstanceUpdate,
  ArrKind,
} from "@/apis/raw/arrInstances";
import { inlineWhen } from "@/apis/raw/inlineWrites";
import type { UiSettings } from "@/types/session";
// Imported from the defining module, not the barrel: index re-exports this
// file, so going through "." would close an import cycle.
import { usePermissions } from "./session";
import { useUiSettings } from "./system";

const arrKey = [QueryKeys.ArrInstances];
const arrLabelsKey = [QueryKeys.ArrInstances, "labels"];
const mixedBadgesKey = [QueryKeys.System, QueryKeys.Badges, true];
const wantedBadgeFields = {
  radarr: ["movies", "source_movies"],
  sonarr: ["episodes", "source_episodes"],
  sportarr: ["sports"],
} as const;

export function getArrInstanceErrorMessage(error: unknown, fallback: string) {
  if (error instanceof AxiosError) {
    const data = error.response?.data as { message?: string } | undefined;
    if (data?.message) {
      return data.message;
    }
  }
  return fallback;
}

export function isArrInstanceConflict(error: unknown) {
  return error instanceof AxiosError && error.response?.status === 409;
}

// The body of a refused delete, or null for any other error.
export function getArrInstanceDeleteConflict(
  error: unknown,
): ArrInstanceDeleteConflict | null {
  if (!isArrInstanceConflict(error)) {
    return null;
  }
  const data = (error as AxiosError).response?.data;
  return data && typeof data === "object"
    ? (data as ArrInstanceDeleteConflict)
    : null;
}

export function useArrInstances(enabled = true) {
  const { can } = usePermissions();
  return useQuery({
    queryKey: arrKey,
    queryFn: () => api.arrInstances.list(),
    enabled: enabled && can("admin"),
  });
}

export function useArrInstanceLabelsQuery(enabled = true) {
  const { can } = usePermissions();
  return useQuery({
    queryKey: arrLabelsKey,
    queryFn: () => api.arrInstances.labels(),
    enabled: enabled && can("library.read") && !can("admin"),
  });
}

// An absent list or kind leaves the connection's availability unknown.
export function getArrInstanceAvailability(
  kind: ArrKind,
  instances: ArrInstance[] | undefined,
) {
  const records = instances?.filter((instance) => instance.kind === kind);
  return records?.length
    ? records.some((instance) => instance.enabled)
    : undefined;
}

export function isArrMediaRouteEnabled(
  kind: ArrKind,
  settings: Settings | UiSettings | undefined,
  instances: ArrInstance[] | undefined,
) {
  if (!settings?.general?.[`use_${kind}`]) return false;
  if (!instances) return false;

  const available = getArrInstanceAvailability(kind, instances);
  if (available !== undefined) return available;
  if (kind === "sportarr") return false;

  // A legacy Sonarr or Radarr connection can predate instance records.
  const legacy = (settings as Partial<Settings>)[kind];
  return Boolean(legacy?.ip?.trim() && legacy.apikey?.trim());
}

/**
 * Whether one arr kind is actually in use. Both conditions matter: the master
 * toggle is the operator's intent, and an enabled instance is what there is to
 * actually query. Sports has gated its status row on this since it landed;
 * Sonarr and Radarr now use the same answer, so an install without them shows
 * no row for them instead of an empty one.
 */
export function useArrKindAvailability(kind: ArrKind) {
  const query = useArrInstances();
  const { data: settings, isLoading: settingsLoading } = useUiSettings();
  const master = settings?.general?.[`use_${kind}`] ?? false;
  const instances =
    query.data?.filter(
      (instance) => instance.kind === kind && instance.enabled,
    ) ?? [];
  return {
    instances,
    enabled: master && instances.length > 0,
    isLoading: query.isLoading || settingsLoading,
  };
}

/**
 * Multi-instance UI helpers (#156) for a given kind: a name lookup by
 * arr_instance_id, MultiSelect options for that kind's instances, and whether
 * there is more than one (so the instance badge/filter only show when relevant).
 */
export function useArrInstanceLabels(kind: ArrKind) {
  const { can } = usePermissions();
  const isAdmin = can("admin");
  const fullQuery = useArrInstances(isAdmin);
  const labelsQuery = useArrInstanceLabelsQuery(!isAdmin);
  return useMemo(() => {
    if (isAdmin) {
      const all = fullQuery.data ?? [];
      const ofKind = all.filter((i) => i.kind === kind);
      const nameById = new Map(all.map((i) => [i.id, i.name]));
      return {
        multiInstance: ofKind.length > 1,
        nameById,
        // The default instance of this kind: its rows are the common case and
        // are shown as a dim dash so only 2nd-instance items stand out.
        defaultId: ofKind.find((i) => i.is_default)?.id ?? null,
        options: ofKind.map((i) => ({ value: String(i.id), label: i.name })),
        enabledOptions: ofKind
          .filter((i) => i.enabled)
          .map((i) => ({ value: i.id, label: i.name })),
      };
    }
    const all = labelsQuery.data ?? [];
    const ofKind = all.filter((i) => i.kind === kind);
    const nameById = new Map(all.map((i) => [i.id, i.name]));
    return {
      multiInstance: ofKind.length > 1,
      nameById,
      defaultId: null,
      options: ofKind.map((i) => ({ value: String(i.id), label: i.name })),
      enabledOptions: ofKind.map((i) => ({ value: i.id, label: i.name })),
    };
  }, [isAdmin, fullQuery.data, labelsQuery.data, kind]);
}

// A caller that shows a failure next to the control that caused it says so,
// and neither this hook's toast nor the API client's "Error <code>" one is
// shown: the wizard's arr step had both, and the toast was the one drawn
// 750px from the button.
interface ArrInstanceMutationOptions {
  inlineErrors?: boolean;
}

export function useCreateArrInstance({
  inlineErrors = false,
}: ArrInstanceMutationOptions = {}) {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...arrKey, QueryKeys.Actions, "create"],
    mutationFn: inlineWhen(inlineErrors, (body: ArrInstanceCreate) =>
      api.arrInstances.create(body),
    ),
    onSuccess: (created) => {
      showNotification({
        color: "green",
        message: `Instance "${created.name}" created`,
      });
      void client.invalidateQueries({ queryKey: arrKey });
    },
    onError: (error) => {
      if (inlineErrors) {
        return;
      }
      showNotification({
        color: "red",
        message: getArrInstanceErrorMessage(
          error,
          "Failed to create the instance",
        ),
      });
    },
  });
}

export function useUpdateArrInstance({
  inlineErrors = false,
}: ArrInstanceMutationOptions = {}) {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...arrKey, QueryKeys.Actions, "update"],
    mutationFn: inlineWhen(
      inlineErrors,
      ({ id, body }: { id: number; body: ArrInstanceUpdate }) =>
        api.arrInstances.update(id, body),
    ),
    onSuccess: async (updated, { id, body }) => {
      if (
        typeof body.enabled === "boolean" &&
        typeof updated?.enabled === "boolean"
      ) {
        const { enabled } = updated;
        // A confirmed disable must reach route guards before a list refresh.
        await Promise.all([
          client.cancelQueries({ queryKey: arrKey, exact: true }),
          client.cancelQueries({ queryKey: mixedBadgesKey, exact: true }),
        ]);
        // The previous subtotal may include the old Arr owner or exclude its shadows.
        client.setQueryData<Partial<Badge>>(mixedBadgesKey, (badge) => {
          if (!badge) return undefined;
          const current = { ...badge };
          for (const field of wantedBadgeFields[updated.kind]) {
            delete current[field];
          }
          return current;
        });
        client.setQueryData<ArrInstance[]>(arrKey, (instances) =>
          instances?.map((instance) =>
            instance.id === id ? { ...instance, enabled } : instance,
          ),
        );
        void client.invalidateQueries({
          queryKey: mixedBadgesKey,
          exact: true,
        });
      }
      void client.invalidateQueries({ queryKey: arrKey });
    },
    onError: (error) => {
      if (inlineErrors) {
        return;
      }
      showNotification({
        color: "red",
        message: getArrInstanceErrorMessage(
          error,
          "Failed to update the instance",
        ),
      });
    },
  });
}

export function useDeleteArrInstance({
  inlineErrors = false,
}: ArrInstanceMutationOptions = {}) {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...arrKey, QueryKeys.Actions, "delete"],
    mutationFn: inlineWhen(
      inlineErrors,
      ({
        id,
        removeLibrary,
      }: {
        id: number;
        kind: ArrKind;
        removeLibrary?: boolean;
      }) => api.arrInstances.remove(id, removeLibrary),
    ),
    onSuccess: async (_, { kind }) => {
      showNotification({ color: "green", message: "Instance deleted" });
      // Deleting a kind's last instance switches that kind off on the server.
      await Promise.all([
        client.invalidateQueries({ queryKey: arrKey }),
        client.invalidateQueries({
          queryKey: [QueryKeys.System, QueryKeys.Settings],
        }),
        ...(kind === "sportarr"
          ? [client.invalidateQueries({ queryKey: [QueryKeys.Sports] })]
          : []),
      ]);
    },
    onError: (error) => {
      // A 409 (the instance still owns synced media, or its library sync is
      // running) is surfaced inline by the delete confirmation dialog.
      if (inlineErrors || isArrInstanceConflict(error)) {
        return;
      }
      showNotification({
        color: "red",
        message: getArrInstanceErrorMessage(
          error,
          "Failed to delete the instance",
        ),
      });
    },
  });
}

/**
 * The connection a test verdict belongs to. Pass the values the form currently
 * holds and the last verdict is dropped the moment any of them changes: a
 * green "Connected to Sonarr, version 4.0.0" that was measured against a
 * different address or a different key is worse than no verdict at all,
 * because it reads as an answer about what is on screen now.
 */
export interface ArrTestConnection {
  ip?: string;
  port?: number | string;
  baseUrl?: string;
  ssl?: boolean;
  apiKey?: string;
}

export function useTestArrInstanceConnection(
  connection: ArrTestConnection = {},
  { inlineErrors = false }: ArrInstanceMutationOptions = {},
) {
  const mutation = useMutation({
    // The key never appears here: mutation keys are static strings and the
    // request body is the only place credentials travel.
    mutationKey: [...arrKey, QueryKeys.Actions, "test"],
    mutationFn: inlineWhen(inlineErrors, (body: ArrInstanceTest) =>
      api.arrInstances.test(body),
    ),
  });
  const { reset } = mutation;
  const { ip, port, baseUrl, ssl, apiKey } = connection;
  useEffect(() => reset(), [ip, port, baseUrl, ssl, apiKey, reset]);
  return mutation;
}

// Tests a saved instance using its stored key (decrypted server-side). The key
// never reaches the browser, so this is how the card "Test" and the edit
// modal's "Keep current key" mode verify the connection.
export function useTestArrInstanceById() {
  return useMutation({
    mutationKey: [...arrKey, QueryKeys.Actions, "test-existing"],
    mutationFn: ({
      id,
      overrides,
    }: {
      id: number;
      overrides?: ArrInstanceTestOverrides;
    }) => api.arrInstances.testExisting(id, overrides),
  });
}

// Opt-in bulk fill: assigns the instance's default language profile to its media
// that has none yet. Deliberately separate from the instance save, because it
// writes to the library rather than to the instance.
export function useApplyArrInstanceDefaultProfile() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...arrKey, QueryKeys.Actions, "apply-default-profile"],
    mutationFn: (id: number) => api.arrInstances.applyDefaultProfile(id),
    onSuccess: (result) => {
      showNotification({
        color: "green",
        message:
          result.updated === 0
            ? "Every item on this instance already has a language profile"
            : `Assigned the default language profile to ${result.updated} item${
                result.updated === 1 ? "" : "s"
              }`,
      });
      void client.invalidateQueries({ queryKey: [QueryKeys.Series] });
      void client.invalidateQueries({ queryKey: [QueryKeys.Movies] });
      void client.invalidateQueries({ queryKey: [QueryKeys.Sports] });
    },
    onError: (error) =>
      showNotification({
        color: "red",
        message: getArrInstanceErrorMessage(
          error,
          "Failed to apply the default language profile",
        ),
      }),
  });
}

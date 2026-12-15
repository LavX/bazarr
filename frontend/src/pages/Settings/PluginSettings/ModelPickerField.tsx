import {
  FunctionComponent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
} from "react";
import {
  Autocomplete,
  Button,
  Group,
  Progress,
  Select,
  Stack,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  faDownload,
  faRotate,
  faTrash,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  usePluginAction,
  usePluginFieldOptions,
} from "@/apis/hooks/pluginSettings";
import type {
  PluginActionResult,
  PluginFieldOption,
  PluginFieldValue,
  PluginSettingsAction,
  PluginSettingsDraft,
  PluginSettingsField,
} from "@/apis/raw/pluginSettings";
import { Message } from "@/pages/Settings/components";
import { extractErrorMessage, formatBytes, mergeOptions } from "./schema";
import { useTrackedPluginJob } from "./useTrackedPluginJob";

interface ModelPickerFieldProps {
  pluginId: string;
  field: PluginSettingsField;
  value: PluginFieldValue | undefined;
  onChange: (value: string) => void;
  fetched: PluginFieldOption[] | undefined;
  onFetched: (depsKey: string, options: PluginFieldOption[]) => void;
  buildDraft: () => PluginSettingsDraft;
  actions: Record<string, PluginSettingsAction>;
  disabled: boolean;
  /** Bumped after any action that may change what the options list says. */
  refreshToken: number;
  /** Changes when a value the live options depend on changes. */
  depsKey: string;
  /** True when the field is backed by a managed container that may start on demand. */
  serviceModeActive?: boolean;
  onActionDone: (
    action: PluginSettingsAction,
    result: PluginActionResult,
  ) => void;
}

export const ModelPickerField: FunctionComponent<ModelPickerFieldProps> = ({
  pluginId,
  field,
  value,
  onChange,
  fetched,
  onFetched,
  buildDraft,
  actions,
  disabled,
  refreshToken,
  depsKey,
  serviceModeActive = false,
  onActionDone,
}) => {
  const optionsMutation = usePluginFieldOptions(pluginId);
  const actionMutation = usePluginAction(pluginId);
  const trackedJob = useTrackedPluginJob({ onDone: onActionDone });
  const current = typeof value === "string" ? value : "";
  const effective =
    current || (typeof field.default === "string" ? field.default : "");

  const options = useMemo(
    () => mergeOptions(field.options, fetched),
    [field.options, fetched],
  );
  const selected = options.find((option) => option.value === effective);

  const downloadAction = field.download_action
    ? actions[field.download_action]
    : undefined;
  const deleteAction = field.delete_action
    ? actions[field.delete_action]
    : undefined;

  const latestDepsRef = useRef(depsKey);
  latestDepsRef.current = depsKey;

  const loadOptions = useCallback(
    (announce: boolean, previous?: PluginFieldOption[]) => {
      if (!field.options_op) {
        return;
      }
      const requestDeps = depsKey;
      optionsMutation.mutate(
        { field: field.key, draft: buildDraft() },
        {
          onSuccess: (list) => {
            if (list.length > 0) {
              onFetched(requestDeps, list);
            }
            // A value picked from the old list that the new context does not offer is replaced by
            // what the new list recommends. A value the user typed is left alone.
            if (
              latestDepsRef.current === requestDeps &&
              previous &&
              list.length > 0 &&
              current !== "" &&
              previous.some((option) => option.value === current) &&
              !list.some((option) => option.value === current)
            ) {
              const recommended = list.find((option) => option.recommended);
              onChange(
                recommended?.value ?? (field.free_text ? "" : list[0].value),
              );
            }
            if (!announce) {
              return;
            }
            notifications.show(
              list.length > 0
                ? {
                    title: "Options Updated",
                    message: `Loaded ${list.length} options for ${field.label}.`,
                    color: "green",
                  }
                : {
                    title: "No Live Options Returned",
                    message: field.free_text
                      ? "Keeping the preset list. You can also type any value."
                      : "Keeping the preset list.",
                    color: "blue",
                  },
            );
          },
          onError: (error: unknown) => {
            if (!announce) {
              return;
            }
            notifications.show({
              title: "Option Lookup Failed",
              message: extractErrorMessage(
                error,
                `Could not fetch options for ${field.label}.`,
              ),
              color: "red",
            });
          },
        },
      );
    },
    [buildDraft, current, depsKey, field, onChange, onFetched, optionsMutation],
  );

  // Autoload once per mount, again after an action changed what is on disk, and again when a value
  // the options depend on changed.
  const loadedToken = useRef<number | null>(null);
  const loadedDeps = useRef<string | null>(null);
  const prevOptionsRef = useRef<PluginFieldOption[]>(options);
  const hasFetchedRef = useRef(fetched !== undefined);
  if (fetched !== undefined) {
    hasFetchedRef.current = true;
  }
  useEffect(() => {
    if (disabled || !field.options_op) {
      if (loadedDeps.current === depsKey) {
        prevOptionsRef.current = options;
      }
      return;
    }
    const depsChanged =
      loadedDeps.current !== null && loadedDeps.current !== depsKey;
    const previous = prevOptionsRef.current;
    loadedDeps.current = depsKey;
    prevOptionsRef.current = options;
    if (depsChanged && (field.options_autoload || hasFetchedRef.current)) {
      loadedToken.current = refreshToken;
      loadOptions(false, previous);
      return;
    }
    const shouldLoad =
      loadedToken.current === null
        ? field.options_autoload === true
        : loadedToken.current !== refreshToken;
    if (shouldLoad) {
      loadedToken.current = refreshToken;
      loadOptions(false);
    } else if (loadedToken.current === null) {
      loadedToken.current = refreshToken;
    }
  }, [
    depsKey,
    disabled,
    field.options_autoload,
    field.options_op,
    loadOptions,
    options,
    refreshToken,
  ]);

  const runAction = useCallback(
    (action: PluginSettingsAction, verb: string) => {
      const target = effective;
      const runAsync = Boolean(action.heavy || action.network);
      actionMutation.mutate(
        {
          actionId: action.id,
          payload: {
            ...buildDraft(),
            field: field.key,
            value: target,
            ...(runAsync ? { async: true } : {}),
          },
        },
        {
          onSuccess: (result) => {
            if (result?.queued && typeof result.job_id === "number") {
              trackedJob.track(result.job_id, action, verb, target);
              notifications.show({
                title: `${action.label} Started`,
                message:
                  result.message ||
                  `Running "${target}" in Jobs. Track progress or stop it in the Jobs drawer.`,
                color: "blue",
              });
              return;
            }
            const size = formatBytes(result?.size_bytes);
            notifications.show({
              title: `${action.label} Finished`,
              message:
                result?.message ||
                `${verb} "${result?.value || target}"${size ? ` (${size})` : ""}.`,
              color: "green",
            });
            onActionDone(action, result ?? {});
          },
          onError: (error: unknown) => {
            notifications.show({
              title: `${action.label} Failed`,
              message: extractErrorMessage(
                error,
                `Could not run ${action.label} for "${target}".`,
              ),
              color: "red",
            });
          },
        },
      );
    },
    [
      actionMutation,
      buildDraft,
      effective,
      field.key,
      onActionDone,
      trackedJob,
    ],
  );

  const showDelete = Boolean(deleteAction && selected?.downloaded);
  const showDownload = Boolean(downloadAction && !showDelete);
  const pendingId = actionMutation.isPending
    ? actionMutation.variables?.actionId
    : (trackedJob.activeActionId ?? undefined);
  const actionBusy = actionMutation.isPending || trackedJob.active;

  const selectedSize = formatBytes(selected?.size_bytes);

  return (
    <Stack gap={4}>
      <Group align="flex-end" gap="sm" wrap="nowrap">
        {field.free_text ? (
          <Autocomplete
            style={{ flex: 1, minWidth: 0 }}
            label={field.label}
            placeholder={field.placeholder}
            required={field.required}
            data={options.map((option) => option.value)}
            value={current}
            onChange={onChange}
          />
        ) : (
          <Select
            style={{ flex: 1, minWidth: 0 }}
            label={field.label}
            placeholder={field.placeholder}
            required={field.required}
            data={options.map((option) => ({
              value: option.value,
              label: option.label,
            }))}
            value={effective || null}
            onChange={(next) => {
              if (next !== null) {
                onChange(next);
              }
            }}
            searchable
            allowDeselect={false}
          />
        )}
        {field.options_op && (
          <Button
            variant="default"
            leftSection={<FontAwesomeIcon icon={faRotate} />}
            onClick={() => loadOptions(true)}
            loading={optionsMutation.isPending}
            disabled={disabled || optionsMutation.isPending}
          >
            Fetch
          </Button>
        )}
        {showDownload && downloadAction && (
          <Button
            variant="default"
            leftSection={<FontAwesomeIcon icon={faDownload} />}
            onClick={() => runAction(downloadAction, "Downloaded")}
            loading={pendingId === downloadAction.id}
            disabled={disabled || actionBusy || !effective}
          >
            {downloadAction.label}
          </Button>
        )}
        {showDelete && deleteAction && (
          <Button
            variant="default"
            color="red"
            leftSection={<FontAwesomeIcon icon={faTrash} />}
            onClick={() => runAction(deleteAction, "Removed")}
            loading={pendingId === deleteAction.id}
            disabled={disabled || actionBusy}
          >
            {deleteAction.label}
          </Button>
        )}
      </Group>
      {optionsMutation.isPending && (
        <Message>
          {serviceModeActive
            ? `Loading ${field.label.toLowerCase()} options from the managed container (starting the container if idle)...`
            : `Fetching available options for ${field.label}...`}
        </Message>
      )}
      {trackedJob.active && (
        <Stack gap={4}>
          <Progress
            value={trackedJob.percent ?? 100}
            animated
            size="sm"
            aria-label={trackedJob.message}
          />
          <Message>{trackedJob.message}</Message>
        </Stack>
      )}
      {selected?.downloaded && (
        <Message>
          {`"${selected.value}" is stored locally${selectedSize ? ` (${selectedSize})` : ""} and ready for offline use.`}
        </Message>
      )}
      {field.free_text && selected && selected.label !== selected.value && (
        <Message>{selected.label}</Message>
      )}
      {selected?.description && <Message>{selected.description}</Message>}
      {field.description && <Message>{field.description}</Message>}
    </Stack>
  );
};

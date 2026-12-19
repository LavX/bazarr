/* eslint-disable camelcase -- transport field names match backend API. */
import { FunctionComponent, useCallback, useMemo, useRef } from "react";
import {
  usePluginAction,
  usePluginFieldOptions,
  useSavePluginSettings,
  useTestPluginSettings,
} from "@/apis/hooks/pluginSettings";
import type {
  PluginFieldValue,
  PluginSettingsData,
  PluginSettingsSavePayload,
  PluginUiSettingsPanel,
} from "@/apis/raw/pluginSettings";
import {
  asRecord,
  extractPluginErrorCode,
  extractPluginErrorMessage,
  type PluginIframeMessageContext,
  PluginIframePanel,
} from "@/components/PluginIframePanel";

const VALID_ID_RE = /^[a-z0-9_]{1,64}$/i;

function asFieldRecord(value: unknown): Record<string, PluginFieldValue> {
  return asRecord(value) as Record<string, PluginFieldValue>;
}

function asStringRecord(value: unknown): Record<string, string> | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return undefined;
  }
  const out: Record<string, string> = {};
  for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
    if (typeof item === "string") {
      out[key] = item;
    }
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

interface PluginSettingsPanelProps {
  pluginId: string;
  data: PluginSettingsData;
  panel: PluginUiSettingsPanel;
}

/** Generic sandboxed iframe host for a plugin-bundled custom settings UI. */
export const PluginSettingsPanel: FunctionComponent<
  PluginSettingsPanelProps
> = ({ pluginId, data, panel }) => {
  const saveMutation = useSavePluginSettings(pluginId);
  const testMutation = useTestPluginSettings(pluginId);
  const actionMutation = usePluginAction(pluginId);
  const optionsMutation = usePluginFieldOptions(pluginId);

  const actionsRef = useRef({
    save: saveMutation.mutateAsync,
    test: testMutation.mutateAsync,
    action: actionMutation.mutateAsync,
    options: optionsMutation.mutateAsync,
  });
  actionsRef.current = {
    save: saveMutation.mutateAsync,
    test: testMutation.mutateAsync,
    action: actionMutation.mutateAsync,
    options: optionsMutation.mutateAsync,
  };

  const initData = useMemo(
    () => ({
      name: data.name ?? pluginId,
      kind: data.kind,
      version: data.version,
      enabled: data.enabled,
      available: data.available,
      configured: Boolean(data.configured),
      reason: data.reason ?? "",
      trusted: data.trusted === true,
      config: data.config ?? {},
      secretsConfigured: data.secrets_configured ?? {},
      schema: data.settings_page ?? null,
    }),
    [pluginId, data],
  );

  const handleMessage = useCallback(
    ({
      type,
      record,
      id,
      validId,
      reply,
      setDirty,
    }: PluginIframeMessageContext) => {
      const current = actionsRef.current;

      if (type === "bazarr:plugin-settings-save") {
        if (!validId) return;
        const payload: PluginSettingsSavePayload = {
          config: asFieldRecord(record.config),
          secrets: asStringRecord(record.secrets),
          clear_secrets: Array.isArray(record.clearSecrets)
            ? record.clearSecrets.filter(
                (item): item is string => typeof item === "string",
              )
            : undefined,
        };
        void current
          .save(payload)
          .then((saved) => {
            setDirty(false);
            reply(
              id,
              true,
              {
                config: saved.config ?? {},
                secretsConfigured: saved.secrets_configured ?? {},
                enabled: saved.enabled,
                available: saved.available,
                configured: Boolean(saved.configured),
                reason: saved.reason ?? "",
                trusted: saved.trusted === true,
              },
              null,
            );
          })
          .catch((error: unknown) => {
            reply(
              id,
              false,
              null,
              extractPluginErrorMessage(
                error,
                "Could not save plugin settings.",
              ),
              extractPluginErrorCode(error),
            );
          });
        return;
      }

      if (type === "bazarr:plugin-settings-test") {
        if (!validId) return;
        void current
          .test({ config: asFieldRecord(record.config) })
          .then((result) => reply(id, true, result, null))
          .catch((error: unknown) => {
            reply(
              id,
              false,
              null,
              extractPluginErrorMessage(error, "Plugin test failed."),
              extractPluginErrorCode(error),
            );
          });
        return;
      }

      if (type === "bazarr:plugin-settings-action") {
        const actionId = record.actionId;
        if (
          !validId ||
          typeof actionId !== "string" ||
          !VALID_ID_RE.test(actionId)
        ) {
          if (validId) {
            reply(id, false, null, "Invalid plugin action.");
          }
          return;
        }
        const params =
          record.params !== undefined
            ? asFieldRecord(record.params)
            : undefined;
        void current
          .action({
            actionId,
            payload: { config: asFieldRecord(record.config), params },
          })
          .then((result) => reply(id, true, result, null))
          .catch((error: unknown) => {
            reply(
              id,
              false,
              null,
              extractPluginErrorMessage(error, "Plugin action failed."),
              extractPluginErrorCode(error),
            );
          });
        return;
      }

      if (type === "bazarr:plugin-settings-options") {
        const field = record.field;
        if (!validId || typeof field !== "string" || !VALID_ID_RE.test(field)) {
          if (validId) {
            reply(id, false, null, "Invalid option field.");
          }
          return;
        }
        void current
          .options({
            field,
            draft: { config: asFieldRecord(record.config) },
          })
          .then((result) => reply(id, true, result, null))
          .catch((error: unknown) => {
            reply(
              id,
              false,
              null,
              extractPluginErrorMessage(error, "Could not load field options."),
              extractPluginErrorCode(error),
            );
          });
      }
    },
    [],
  );

  const fullBleed = panel.full_bleed === true;
  const containerStyle = useMemo(
    () => ({
      width: "100%",
      height: fullBleed
        ? "calc(100dvh - var(--app-shell-header-offset, 82px) - 1px)"
        : "75dvh",
      minHeight: "520px",
      overflow: "hidden",
    }),
    [fullBleed],
  );

  return (
    <PluginIframePanel
      pluginId={pluginId}
      panelKind="settings"
      title={panel.label || data.name || pluginId}
      url={panel.url}
      version={data.version}
      initData={initData}
      allowDirty
      fillsViewport={fullBleed}
      testId="plugin-settings-panel"
      style={containerStyle}
      onMessage={handleMessage}
    />
  );
};

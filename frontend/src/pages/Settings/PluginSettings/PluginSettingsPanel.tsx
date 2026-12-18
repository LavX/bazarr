/* eslint-disable camelcase -- transport field names match backend API. */
import { FunctionComponent, useEffect, useMemo, useRef, useState } from "react";
import { Box, useComputedColorScheme } from "@mantine/core";
import { notifications } from "@mantine/notifications";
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
import { Environment } from "@/utilities";
import { saveBlobAs } from "@/utilities/files";
import { extractErrorMessage } from "./schema";

const MAX_DOWNLOAD_BYTES = 16 * 1024 * 1024;
const MAX_TOAST_CHARS = 300;
const VALID_ID_RE = /^[a-z0-9_]{1,64}$/i;

const DARK_VARS: Record<string, string> = {
  "--bg": "#121125",
  "--surface": "#1a1a2e",
  "--card": "#22223a",
  "--card-hover": "#2a2a45",
  "--text": "#e8e8f0",
  "--text-secondary": "#b8b8cc",
  "--muted": "#9e9fb5",
  "--border": "rgba(255, 255, 255, 0.08)",
  "--border-strong": "rgba(255, 255, 255, 0.14)",
  "--hover": "rgba(255, 255, 255, 0.05)",
  "--accent": "#e68a00",
  "--accent-hover": "#ffca28",
  "--accent-fg": "#121125",
  "--info": "#4dabf7",
  "--success": "#69db7c",
  "--warning": "#ffca28",
  "--danger": "#ff6b6b",
  "--shadow": "0 4px 14px rgba(0, 0, 0, 0.45)",
};

const LIGHT_VARS: Record<string, string> = {
  "--bg": "#f8f9fa",
  "--surface": "#f1f3f5",
  "--card": "#ffffff",
  "--card-hover": "#f8f9fa",
  "--text": "#12121f",
  "--text-secondary": "#343a40",
  "--muted": "#656d76",
  "--border": "rgba(0, 0, 0, 0.1)",
  "--border-strong": "rgba(0, 0, 0, 0.18)",
  "--hover": "rgba(0, 0, 0, 0.04)",
  "--accent": "#995c00",
  "--accent-hover": "#7a4900",
  "--accent-fg": "#ffffff",
  "--info": "#1971c2",
  "--success": "#2b8a3e",
  "--warning": "#d97706",
  "--danger": "#e03131",
  "--shadow": "0 4px 14px rgba(0, 0, 0, 0.1)",
};

const TOKEN_MAP: ReadonlyArray<readonly [string, string]> = [
  ["--bg", "--bz-surface-base"],
  ["--surface", "--bz-surface-raised"],
  ["--card", "--bz-surface-card"],
  ["--card-hover", "--bz-surface-card-hover"],
  ["--text", "--bz-text-primary"],
  ["--text-secondary", "--bz-text-secondary"],
  ["--muted", "--bz-text-tertiary"],
  ["--accent", "--bz-action-bg"],
  ["--accent-hover", "--bz-action-hover"],
  ["--accent-fg", "--bz-action-fg"],
  ["--info", "--bz-stat-queued"],
  ["--success", "--bz-stat-completed"],
  ["--warning", "--bz-stat-processing"],
  ["--danger", "--bz-stat-failed"],
  ["--shadow", "--bz-shadow-float"],
];

function buildTheme(colorScheme: "light" | "dark") {
  const vars: Record<string, string> = {
    ...(colorScheme === "light" ? LIGHT_VARS : DARK_VARS),
  };
  if (typeof window !== "undefined") {
    const computed = window.getComputedStyle(document.documentElement);
    for (const [targetVar, sourceVar] of TOKEN_MAP) {
      const value = computed.getPropertyValue(sourceVar).trim();
      if (value) {
        vars[targetVar] = value;
      }
    }
  }
  return { colorScheme, vars };
}

function resolveUiUrl(url: string, version: string | null): string {
  if (!url.startsWith("/api/plugins/")) {
    return "about:blank";
  }
  const base = Environment.baseUrl.replace(/\/+$/, "");
  const resolved = `${base}${url}`;
  if (!version) {
    return resolved;
  }
  const sep = resolved.includes("?") ? "&" : "?";
  return `${resolved}${sep}v=${encodeURIComponent(version)}`;
}

function asRecord(value: unknown): Record<string, unknown> {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  return {};
}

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

function sanitizeJsonFilename(raw: unknown, fallback: string): string {
  const input = typeof raw === "string" ? raw : "";
  const base = input.replace(/^.*[/\\]/, "").replace(/[^a-zA-Z0-9._-]/g, "-");
  const clean = base.replace(/^\.+/, "") || fallback;
  return clean.toLowerCase().endsWith(".json") ? clean : `${clean}.json`;
}

function toastColor(level: unknown): string {
  if (level === "success") return "green";
  if (level === "warning") return "yellow";
  if (level === "error") return "red";
  return "blue";
}

function initPayload(
  pluginId: string,
  data: PluginSettingsData,
  theme: ReturnType<typeof buildTheme>,
) {
  return {
    type: "bazarr:plugin-init",
    pluginId,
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
    theme,
  };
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
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const readyRef = useRef(false);
  const [dirty, setDirty] = useState(false);

  const colorScheme = useComputedColorScheme("dark");
  const theme = useMemo(() => buildTheme(colorScheme), [colorScheme]);
  const iframeSrc = useMemo(
    () => resolveUiUrl(panel.url, data.version),
    [panel.url, data.version],
  );

  const saveMutation = useSavePluginSettings(pluginId);
  const testMutation = useTestPluginSettings(pluginId);
  const actionMutation = usePluginAction(pluginId);
  const optionsMutation = usePluginFieldOptions(pluginId);

  const latestRef = useRef({
    data,
    theme,
    save: saveMutation.mutateAsync,
    test: testMutation.mutateAsync,
    action: actionMutation.mutateAsync,
    options: optionsMutation.mutateAsync,
  });
  latestRef.current = {
    data,
    theme,
    save: saveMutation.mutateAsync,
    test: testMutation.mutateAsync,
    action: actionMutation.mutateAsync,
    options: optionsMutation.mutateAsync,
  };

  useEffect(() => {
    if (!dirty) {
      return;
    }
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [dirty]);

  useEffect(() => {
    readyRef.current = false;
    setDirty(false);

    const reply = (
      target: MessageEventSource,
      id: unknown,
      ok: boolean,
      result: unknown,
      error: string | null,
    ) => {
      if (iframeRef.current?.contentWindow === target) {
        (target as Window).postMessage(
          { type: "bazarr:plugin-rpc-result", id, ok, data: result, error },
          "*",
        );
      }
    };

    const onMessage = (event: MessageEvent) => {
      const target = iframeRef.current?.contentWindow;
      if (!target || event.source !== target) {
        return;
      }
      const record = asRecord(event.data);
      const type = record.type;
      const current = latestRef.current;

      if (type === "bazarr:plugin-ui-ready") {
        readyRef.current = true;
        target.postMessage(
          initPayload(pluginId, current.data, current.theme),
          "*",
        );
        return;
      }

      if (type === "bazarr:plugin-dirty") {
        setDirty(record.dirty === true);
        return;
      }

      if (type === "bazarr:plugin-toast") {
        const message =
          typeof record.message === "string"
            ? record.message.slice(0, MAX_TOAST_CHARS)
            : "";
        if (!message) {
          return;
        }
        const title =
          typeof record.title === "string"
            ? record.title.slice(0, 100)
            : undefined;
        notifications.show({
          title,
          message,
          color: toastColor(record.level),
        });
        return;
      }

      if (type === "bazarr:plugin-download") {
        const content =
          typeof record.content === "string"
            ? record.content
            : JSON.stringify(record.content ?? {}, null, 2);
        if (content.length > MAX_DOWNLOAD_BYTES) {
          return;
        }
        const filename = sanitizeJsonFilename(
          record.filename,
          `${pluginId}-settings.json`,
        );
        saveBlobAs(new Blob([content], { type: "application/json" }), filename);
        return;
      }

      const id = record.id;
      const validId = typeof id === "string" || typeof id === "number";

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
              target,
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
              target,
              id,
              false,
              null,
              extractErrorMessage(error, "Could not save plugin settings."),
            );
          });
        return;
      }

      if (type === "bazarr:plugin-settings-test") {
        if (!validId) return;
        void current
          .test({ config: asFieldRecord(record.config) })
          .then((result) => reply(target, id, true, result, null))
          .catch((error: unknown) => {
            reply(
              target,
              id,
              false,
              null,
              extractErrorMessage(error, "Plugin test failed."),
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
            reply(target, id, false, null, "Invalid plugin action.");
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
          .then((result) => reply(target, id, true, result, null))
          .catch((error: unknown) => {
            reply(
              target,
              id,
              false,
              null,
              extractErrorMessage(error, "Plugin action failed."),
            );
          });
        return;
      }

      if (type === "bazarr:plugin-settings-options") {
        const field = record.field;
        if (!validId || typeof field !== "string" || !VALID_ID_RE.test(field)) {
          if (validId) {
            reply(target, id, false, null, "Invalid option field.");
          }
          return;
        }
        void current
          .options({
            field,
            draft: { config: asFieldRecord(record.config) },
          })
          .then((result) => reply(target, id, true, result, null))
          .catch((error: unknown) => {
            reply(
              target,
              id,
              false,
              null,
              extractErrorMessage(error, "Could not load field options."),
            );
          });
      }
    };

    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [pluginId, iframeSrc]);

  useEffect(() => {
    if (!readyRef.current) return;
    iframeRef.current?.contentWindow?.postMessage(
      { type: "bazarr:plugin-theme", theme },
      "*",
    );
  }, [theme]);

  const fullBleed = panel.full_bleed === true;

  return (
    <Box
      data-testid="plugin-settings-panel"
      data-fills-viewport={fullBleed ? "" : undefined}
      style={{
        width: "100%",
        height: fullBleed
          ? "calc(100dvh - var(--app-shell-header-offset, 82px) - 1px)"
          : "75dvh",
        minHeight: "520px",
        overflow: "hidden",
      }}
    >
      <iframe
        ref={iframeRef}
        title={panel.label || data.name || pluginId}
        src={iframeSrc}
        sandbox="allow-scripts"
        referrerPolicy="no-referrer"
        style={{
          width: "100%",
          height: "100%",
          border: 0,
          display: "block",
          background: "transparent",
        }}
      />
    </Box>
  );
};

import {
  CSSProperties,
  FunctionComponent,
  SyntheticEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  Alert,
  Box,
  Button,
  Stack,
  Text,
  useComputedColorScheme,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  notificationColor,
  notificationIcon,
  notificationLevelFromColor,
} from "@/modules/notification";
import { Environment } from "@/utilities";
import { saveBlobAs } from "@/utilities/files";

const PLUGIN_UI_PROTOCOL_VERSION = 1;
const PLUGIN_UI_SDK_VERSION = "0.3.0";

const MAX_DOWNLOAD_BYTES = 16 * 1024 * 1024;
const MAX_TOAST_CHARS = 300;
const MAX_TOAST_TITLE_CHARS = 100;
const MAX_PLUGIN_LABEL_CHARS = 60;
const TOAST_RATE_LIMIT_MAX = 5;
const TOAST_RATE_LIMIT_WINDOW_MS = 10_000;
const DOWNLOAD_RATE_LIMIT_MAX = 3;
const DOWNLOAD_RATE_LIMIT_WINDOW_MS = 30_000;
const UTF8_ENCODER = new TextEncoder();

export const VALID_PANEL_ACTION_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;

export type PluginPanelKind =
  | "settings"
  | "media"
  | "page"
  | "dashboard_widget";

interface PluginIframeTheme {
  colorScheme: "light" | "dark";
  vars: Record<string, string>;
  tokens: Record<string, string>;
}

interface PluginIframeTarget {
  media_type: string;
  id: number;
  arr_instance_id?: number | null;
  entity?: "league" | "group";
}

type PluginIframeReply = (
  id: unknown,
  ok: boolean,
  result: unknown,
  error: string | null,
  code?: string,
) => void;

export interface PluginIframeMessageContext {
  type: unknown;
  record: Record<string, unknown>;
  id: unknown;
  validId: boolean;
  reply: PluginIframeReply;
  setDirty: (dirty: boolean) => void;
}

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

const SHARED_TOKENS: Record<string, string> = {
  "--bz-radius-xs": "6px",
  "--bz-radius-sm": "8px",
  "--bz-radius-md": "10px",
  "--bz-radius-lg": "14px",
  "--bz-radius-xl": "20px",
};

const DARK_TOKENS: Record<string, string> = {
  ...SHARED_TOKENS,
  "--bz-surface-ground": "#121125",
  "--bz-surface-base": "#121125",
  "--bz-surface-raised": "#1a1a2e",
  "--bz-surface-card": "#22223a",
  "--bz-surface-card-hover": "#2a2a45",
  "--bz-surface-overlay": "#2a2a45",
  "--bz-text-primary": "#e8e8f0",
  "--bz-text-secondary": "#b8b8cc",
  "--bz-text-tertiary": "#9e9fb5",
  "--bz-text-disabled": "#8a8ba3",
  "--bz-border-divider": "rgba(255, 255, 255, 0.04)",
  "--bz-border-card": "rgba(255, 255, 255, 0.05)",
  "--bz-border-interactive": "rgba(255, 255, 255, 0.06)",
  "--bz-border-hover": "rgba(255, 255, 255, 0.07)",
  "--bz-hover-bg": "rgba(255, 255, 255, 0.04)",
  "--bz-hover-bg-emphasis": "rgba(255, 255, 255, 0.07)",
  "--bz-action-bg": "#e68a00",
  "--bz-action-hover": "#ffca28",
  "--bz-action-fg": "#121125",
  "--bz-focus-ring": "#e68a00",
  "--bz-stat-queued": "#4dabf7",
  "--bz-stat-completed": "#69db7c",
  "--bz-stat-processing": "#ffca28",
  "--bz-stat-failed": "#ff6b6b",
  "--bz-shadow-float": "0 4px 12px rgba(0, 0, 0, 0.5)",
};

const LIGHT_TOKENS: Record<string, string> = {
  ...SHARED_TOKENS,
  "--bz-surface-ground": "#f8f9fa",
  "--bz-surface-base": "#ffffff",
  "--bz-surface-raised": "#f1f3f5",
  "--bz-surface-card": "#ffffff",
  "--bz-surface-card-hover": "#f8f9fa",
  "--bz-surface-overlay": "#ffffff",
  "--bz-text-primary": "#12121f",
  "--bz-text-secondary": "#343a40",
  "--bz-text-tertiary": "#656d76",
  "--bz-text-disabled": "#909aa5",
  "--bz-border-divider": "rgba(0, 0, 0, 0.06)",
  "--bz-border-card": "rgba(0, 0, 0, 0.08)",
  "--bz-border-interactive": "rgba(0, 0, 0, 0.1)",
  "--bz-border-hover": "rgba(0, 0, 0, 0.12)",
  "--bz-hover-bg": "rgba(0, 0, 0, 0.04)",
  "--bz-hover-bg-emphasis": "rgba(0, 0, 0, 0.07)",
  "--bz-action-bg": "#995c00",
  "--bz-action-hover": "#7a4900",
  "--bz-action-fg": "#ffffff",
  "--bz-focus-ring": "#b36b00",
  "--bz-stat-queued": "#1971c2",
  "--bz-stat-completed": "#2b8a3e",
  "--bz-stat-processing": "#e67700",
  "--bz-stat-failed": "#e03131",
  "--bz-shadow-float": "0 4px 12px rgba(0, 0, 0, 0.1)",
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

function buildTheme(colorScheme: "light" | "dark"): PluginIframeTheme {
  const vars: Record<string, string> = {
    ...(colorScheme === "light" ? LIGHT_VARS : DARK_VARS),
  };
  const tokens: Record<string, string> = {
    ...(colorScheme === "light" ? LIGHT_TOKENS : DARK_TOKENS),
  };
  if (typeof window !== "undefined") {
    const computed = window.getComputedStyle(document.documentElement);
    for (const tokenName of Object.keys(tokens)) {
      const value = computed.getPropertyValue(tokenName).trim();
      if (value) {
        tokens[tokenName] = value;
      }
    }
    for (const [targetVar, sourceVar] of TOKEN_MAP) {
      const value = computed.getPropertyValue(sourceVar).trim();
      if (value) {
        vars[targetVar] = value;
      }
    }
  }
  return { colorScheme, vars, tokens };
}

function hasControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) {
      return true;
    }
  }
  return false;
}

function stripTrailingSlashes(value: string): string {
  let end = value.length;
  while (end > 0 && value[end - 1] === "/") {
    end -= 1;
  }
  return value.slice(0, end);
}

export function resolvePluginUiUrl(
  url: string,
  version: string | null | undefined,
  pluginId?: string,
): string {
  if (
    !url.startsWith("/api/plugins/") ||
    url.includes("\\") ||
    url.includes("#") ||
    url.includes("?") ||
    hasControlChars(url)
  ) {
    return "about:blank";
  }
  try {
    const parsed = new URL(url, "http://localhost");
    const lowerPath = parsed.pathname.toLowerCase();
    if (
      !parsed.pathname.startsWith("/api/plugins/") ||
      parsed.pathname.includes("//") ||
      lowerPath.includes("%2f") ||
      lowerPath.includes("%5c") ||
      lowerPath.includes("%2e")
    ) {
      return "about:blank";
    }
    if (pluginId) {
      const expectedPrefix = `/api/plugins/${encodeURIComponent(pluginId)}/ui/`;
      if (!parsed.pathname.startsWith(expectedPrefix)) {
        return "about:blank";
      }
    }
  } catch {
    return "about:blank";
  }
  const base = stripTrailingSlashes(Environment.baseUrl);
  const resolved = `${base}${url}`;
  if (!version) {
    return resolved;
  }
  return `${resolved}?v=${encodeURIComponent(version)}`;
}

function readHostVersion(): string | undefined {
  if (typeof window === "undefined") {
    return undefined;
  }
  const injected = window.Bazarr as { version?: unknown } | undefined;
  if (typeof injected?.version === "string" && injected.version.trim()) {
    return injected.version.trim();
  }
  return undefined;
}

export function asRecord(value: unknown): Record<string, unknown> {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  return {};
}

export function extractPluginErrorMessage(
  error: unknown,
  fallback: string,
): string {
  if (error && typeof error === "object") {
    const resp = (
      error as { response?: { data?: { error?: unknown; message?: unknown } } }
    ).response;
    if (typeof resp?.data?.error === "string" && resp.data.error.trim()) {
      return resp.data.error;
    }
    if (typeof resp?.data?.message === "string" && resp.data.message.trim()) {
      return resp.data.message;
    }
    const message = (error as { message?: unknown }).message;
    if (typeof message === "string" && message.trim()) {
      return message;
    }
  }
  return fallback;
}

export function extractPluginErrorCode(error: unknown): string | undefined {
  if (error && typeof error === "object") {
    const resp = (error as { response?: { data?: { code?: unknown } } })
      .response;
    if (typeof resp?.data?.code === "string" && resp.data.code.trim()) {
      return resp.data.code.trim();
    }
  }
  return undefined;
}

function sanitizeJsonFilename(raw: unknown, fallback: string): string {
  const input = typeof raw === "string" ? raw : "";
  const base = input.replace(/^.*[/\\]/, "").replace(/[^a-zA-Z0-9._-]/g, "-");
  const clean = base.replace(/^\.+/, "") || fallback;
  return clean.toLowerCase().endsWith(".json") ? clean : `${clean}.json`;
}

function formatPluginToastTitle(
  rawTitle: unknown,
  pluginLabel: string,
): string {
  const label = pluginLabel.trim().slice(0, MAX_PLUGIN_LABEL_CHARS);
  const supplied = typeof rawTitle === "string" ? rawTitle.trim() : "";
  if (!supplied) {
    return label;
  }
  const lowerLabel = label.toLowerCase();
  const lowerSupplied = supplied.toLowerCase();
  if (
    lowerSupplied === lowerLabel ||
    lowerSupplied.startsWith(`${lowerLabel}:`)
  ) {
    return supplied.slice(0, MAX_TOAST_TITLE_CHARS);
  }
  return `${label}: ${supplied}`.slice(0, MAX_TOAST_TITLE_CHARS);
}

export function parsePanelActionMessage(
  context: PluginIframeMessageContext,
): { action: string; params?: Record<string, unknown> } | null {
  const { type, record, id, validId, reply } = context;
  if (type !== "bazarr:plugin-panel-action" || !validId) {
    return null;
  }
  const rawAction =
    typeof record.action === "string"
      ? record.action
      : typeof record.actionId === "string"
        ? record.actionId
        : "";
  const action = rawAction.trim();
  if (!VALID_PANEL_ACTION_RE.test(action)) {
    reply(id, false, null, "Invalid plugin action.");
    return null;
  }
  const params =
    record.params !== undefined && record.params !== null
      ? asRecord(record.params)
      : undefined;
  return params !== undefined ? { action, params } : { action };
}

function buildInitPayload(
  pluginId: string,
  panelKind: PluginPanelKind,
  panelId: string | null,
  theme: PluginIframeTheme,
  initData?: Record<string, unknown>,
  target?: PluginIframeTarget,
) {
  const hostVersion = readHostVersion();
  return {
    ...initData,
    type: "bazarr:plugin-init",
    protocolVersion: PLUGIN_UI_PROTOCOL_VERSION,
    ...(hostVersion !== undefined ? { hostVersion } : {}),
    sdkVersion: PLUGIN_UI_SDK_VERSION,
    pluginId,
    panelKind,
    panelId,
    ...(target !== undefined ? { target } : {}),
    theme,
  };
}

interface PluginIframePanelProps {
  pluginId: string;
  panelKind: PluginPanelKind;
  panelId?: string;
  title: string;
  url: string;
  version?: string | null;
  initData?: Record<string, unknown>;
  target?: PluginIframeTarget;
  allowDirty?: boolean;
  fillsViewport?: boolean;
  height?: number;
  testId?: string;
  className?: string;
  style?: CSSProperties;
  onMessage?: (context: PluginIframeMessageContext) => void;
}

/** Shared sandboxed iframe host and versioned postMessage bridge for plugin UIs. */
export const PluginIframePanel: FunctionComponent<PluginIframePanelProps> = ({
  pluginId,
  panelKind,
  panelId,
  title,
  url,
  version,
  initData,
  target,
  allowDirty = panelKind === "settings",
  fillsViewport = false,
  height,
  testId,
  className,
  style,
  onMessage,
}) => {
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const handshakeDoneRef = useRef(false);
  const loadCountRef = useRef(0);
  const channelSeveredRef = useRef(false);
  const generationRef = useRef(0);
  const portRef = useRef<MessagePort | null>(null);
  const toastTimestampsRef = useRef<number[]>([]);
  const downloadTimestampsRef = useRef<number[]>([]);
  const [dirty, setDirty] = useState(false);
  const [channelSevered, setChannelSevered] = useState(false);
  const [reloadNonce, setReloadNonce] = useState(0);

  const colorScheme = useComputedColorScheme("dark");
  const theme = useMemo(() => buildTheme(colorScheme), [colorScheme]);
  const iframeSrc = useMemo(
    () => resolvePluginUiUrl(url, version, pluginId),
    [url, version, pluginId],
  );

  const latestRef = useRef({
    title,
    initData,
    target,
    theme,
    allowDirty,
    onMessage,
  });
  latestRef.current = {
    title,
    initData,
    target,
    theme,
    allowDirty,
    onMessage,
  };

  const closePort = useCallback(() => {
    const port = portRef.current;
    if (port) {
      port.onmessage = null;
      port.close();
      portRef.current = null;
    }
  }, []);

  const severChannel = useCallback(() => {
    if (channelSeveredRef.current) {
      return;
    }
    channelSeveredRef.current = true;
    handshakeDoneRef.current = false;
    generationRef.current += 1;
    closePort();
    setDirty(false);
    setChannelSevered(true);
  }, [closePort]);

  const handleReload = useCallback(() => {
    closePort();
    generationRef.current += 1;
    handshakeDoneRef.current = false;
    channelSeveredRef.current = false;
    loadCountRef.current = 0;
    setDirty(false);
    setChannelSevered(false);
    setReloadNonce((count) => count + 1);
  }, [closePort]);

  useEffect(() => {
    toastTimestampsRef.current = [];
    downloadTimestampsRef.current = [];
  }, [pluginId]);

  const handleLoad = useCallback(
    (event: SyntheticEvent<HTMLIFrameElement>) => {
      if (event.currentTarget !== iframeRef.current) {
        return;
      }
      loadCountRef.current += 1;
      if (loadCountRef.current > 1) {
        severChannel();
      }
    },
    [severChannel],
  );

  useEffect(() => {
    if (!allowDirty || !dirty) {
      return;
    }
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [allowDirty, dirty]);

  useEffect(() => {
    closePort();
    const generation = generationRef.current + 1;
    generationRef.current = generation;
    handshakeDoneRef.current = false;
    loadCountRef.current = 0;
    channelSeveredRef.current = false;
    setDirty(false);
    setChannelSevered(false);

    const handlePortMessage = (port: MessagePort, portEvent: MessageEvent) => {
      if (
        channelSeveredRef.current ||
        !handshakeDoneRef.current ||
        generation !== generationRef.current ||
        portRef.current !== port
      ) {
        return;
      }
      const record = asRecord(portEvent.data);
      const type = record.type;
      if (type === "bazarr:plugin-ui-ready") {
        return;
      }
      const current = latestRef.current;

      if (type === "bazarr:plugin-dirty") {
        if (current.allowDirty) {
          setDirty(record.dirty === true);
        }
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
        const now = Date.now();
        const recent = toastTimestampsRef.current.filter(
          (timestamp) => now - timestamp < TOAST_RATE_LIMIT_WINDOW_MS,
        );
        if (recent.length >= TOAST_RATE_LIMIT_MAX) {
          toastTimestampsRef.current = recent;
          return;
        }
        recent.push(now);
        toastTimestampsRef.current = recent;

        const level = notificationLevelFromColor(record.level ?? record.kind);
        notifications.show({
          title: formatPluginToastTitle(
            record.title,
            current.title || pluginId,
          ),
          message,
          color: notificationColor(level),
          icon: notificationIcon(level),
        });
        return;
      }

      if (type === "bazarr:plugin-download") {
        const now = Date.now();
        const recent = downloadTimestampsRef.current.filter(
          (timestamp) => now - timestamp < DOWNLOAD_RATE_LIMIT_WINDOW_MS,
        );
        if (recent.length >= DOWNLOAD_RATE_LIMIT_MAX) {
          downloadTimestampsRef.current = recent;
          return;
        }
        recent.push(now);
        downloadTimestampsRef.current = recent;

        const content =
          typeof record.content === "string"
            ? record.content
            : JSON.stringify(record.content ?? {}, null, 2);
        if (UTF8_ENCODER.encode(content).byteLength > MAX_DOWNLOAD_BYTES) {
          return;
        }
        const filename = sanitizeJsonFilename(
          record.filename,
          `${pluginId}-${panelKind}.json`,
        );
        saveBlobAs(new Blob([content], { type: "application/json" }), filename);
        return;
      }

      const id = record.id;
      const validId = typeof id === "string" || typeof id === "number";
      const isCurrentChannel = () =>
        !channelSeveredRef.current &&
        handshakeDoneRef.current &&
        generation === generationRef.current &&
        portRef.current === port;
      const reply: PluginIframeReply = (replyId, ok, result, error, code) => {
        if (isCurrentChannel()) {
          port.postMessage({
            type: "bazarr:plugin-rpc-result",
            id: replyId,
            ok,
            data: result,
            error,
            ...(!ok && code ? { code } : {}),
          });
        }
      };
      const setDirtyIfCurrent = (nextDirty: boolean) => {
        if (isCurrentChannel() && latestRef.current.allowDirty) {
          setDirty(nextDirty);
        }
      };

      current.onMessage?.({
        type,
        record,
        id,
        validId,
        reply,
        setDirty: setDirtyIfCurrent,
      });
    };

    const handleWindowMessage = (event: MessageEvent) => {
      if (
        channelSeveredRef.current ||
        generation !== generationRef.current ||
        iframeSrc === "about:blank"
      ) {
        return;
      }
      const source = iframeRef.current?.contentWindow;
      if (!source || event.source !== source || event.origin !== "null") {
        return;
      }
      const record = asRecord(event.data);
      if (record.type !== "bazarr:plugin-ui-ready") {
        return;
      }
      if (handshakeDoneRef.current) {
        severChannel();
        return;
      }
      handshakeDoneRef.current = true;
      const channel = new MessageChannel();
      const port = channel.port1;
      portRef.current = port;
      port.onmessage = (portEvent) => handlePortMessage(port, portEvent);
      port.start();
      const current = latestRef.current;
      try {
        const initPayload = buildInitPayload(
          pluginId,
          panelKind,
          panelId ?? null,
          current.theme,
          current.initData,
          current.target,
        );
        // Opaque "null" origin (sandbox="allow-scripts") requires "*" for the
        // one-time MessageChannel port handoff after verifying event.source.
        source.postMessage(initPayload, "*", [channel.port2]); // NOSONAR
      } catch {
        severChannel();
      }
    };

    window.addEventListener("message", handleWindowMessage);
    return () => {
      window.removeEventListener("message", handleWindowMessage);
      generationRef.current += 1;
      handshakeDoneRef.current = false;
      loadCountRef.current = 0;
      closePort();
    };
  }, [
    pluginId,
    panelKind,
    panelId,
    iframeSrc,
    reloadNonce,
    closePort,
    severChannel,
  ]);

  useEffect(() => {
    if (
      !handshakeDoneRef.current ||
      channelSeveredRef.current ||
      !portRef.current
    ) {
      return;
    }
    portRef.current.postMessage({ type: "bazarr:plugin-theme", theme });
  }, [theme]);

  const boxStyle = useMemo<CSSProperties | undefined>(() => {
    if (height === undefined) {
      return style;
    }
    return { ...style, height: `${height}px` };
  }, [height, style]);

  return (
    <Box
      data-testid={testId}
      data-fills-viewport={fillsViewport ? "" : undefined}
      className={className}
      style={boxStyle}
    >
      {channelSevered ? (
        <Alert
          color="red"
          role="alert"
          title="Plugin panel disconnected"
          m="md"
          style={{ border: "1px solid var(--bz-border-card)" }}
        >
          <Stack gap="xs" align="flex-start">
            <Text size="sm">
              This plugin panel reloaded or navigated away from its initial
              page, so communication with Bazarr+ was closed.
            </Text>
            <Button size="xs" variant="light" onClick={handleReload}>
              Reload panel
            </Button>
          </Stack>
        </Alert>
      ) : (
        // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions -- onLoad detects iframe navigation after initial load.
        <iframe
          key={`${iframeSrc}:${panelId ?? ""}:${reloadNonce}`}
          ref={iframeRef}
          title={title}
          src={iframeSrc}
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          onLoad={handleLoad}
          style={{
            width: "100%",
            height: "100%",
            border: 0,
            display: "block",
            background: "transparent",
          }}
        />
      )}
    </Box>
  );
};

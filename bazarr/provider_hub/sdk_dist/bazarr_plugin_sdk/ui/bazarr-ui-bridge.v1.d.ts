export type PluginColorScheme = "dark" | "light";

export type PluginPanelKind = "settings" | "media" | "page" | "dashboard_widget";

export type PluginToastKind = "info" | "success" | "warning" | "error";

export interface PluginTheme {
  colorScheme: PluginColorScheme;
  tokens: Record<string, string>;
  vars: Record<string, string>;
}

export interface PluginMediaTarget {
  media_type: "movie" | "series" | "episode" | "source" | "sports" | "sports_event";
  entity?: "league" | "event";
  id: number | string;
  arr_instance_id?: number | string | null;
  [key: string]: unknown;
}

export interface PluginInitState {
  protocolVersion: number;
  hostVersion: string | null;
  sdkVersion: string | null;
  pluginId: string;
  name: string;
  kind: string;
  version: string;
  enabled: boolean;
  available: boolean;
  configured: boolean;
  reason: string;
  panelKind: PluginPanelKind;
  panelId: string | null;
  target: PluginMediaTarget | null;
  theme: PluginTheme;
  config: Record<string, unknown>;
  secretsConfigured: Record<string, boolean>;
  trusted: boolean;
  schema: Record<string, unknown> | null;
}

export interface PluginConnectOptions {
  timeoutMs?: number;
  rpcTimeoutMs?: number;
  targetOrigin?: string;
  autoApplyTheme?: boolean;
}

export interface PluginSaveOptions {
  secrets?: Record<string, string>;
  clearSecrets?: string[];
  timeoutMs?: number;
}

export interface PluginSaveResult {
  config: Record<string, unknown>;
  secretsConfigured: Record<string, boolean>;
  enabled: boolean;
  available: boolean;
  configured: boolean;
  reason: string;
  trusted: boolean;
}

export interface PluginBridgeError extends Error {
  name: "BazarrPluginUIError";
  code?: string;
  details?: unknown;
}

export interface PluginBridge extends PluginInitState {
  readonly init: PluginInitState;
  save(config: Record<string, unknown>, options?: PluginSaveOptions): Promise<PluginSaveResult>;
  test<T = Record<string, unknown>>(config?: Record<string, unknown>): Promise<T>;
  callAction<T = Record<string, unknown>>(
    action: string,
    params?: Record<string, unknown>,
    config?: Record<string, unknown>,
  ): Promise<T>;
  getOptions<T = unknown>(field: string, values?: Record<string, unknown>): Promise<T>;
  callPanelAction<T = Record<string, unknown>>(
    action: string,
    params?: Record<string, unknown>,
  ): Promise<T>;
  toast(message: string, kind?: PluginToastKind, title?: string): void;
  setDirty(dirty: boolean): void;
  download(filename: string, content: unknown, mimeType?: string): void;
  onThemeChange(fn: (theme: PluginTheme) => void): () => void;
  onUpdate(fn: (state: PluginInitState) => void): () => void;
  destroy(): void;
}

export interface BazarrPluginUIGlobal {
  readonly protocolVersion: 1;
  readonly version: string;
  connect(options?: PluginConnectOptions): Promise<PluginBridge>;
}

declare global {
  interface Window {
    readonly BazarrPluginUI: BazarrPluginUIGlobal;
  }
}

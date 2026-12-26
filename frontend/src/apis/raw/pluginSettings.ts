import BaseApi from "./base";

/** One primitive value a field may take. */
export type PluginFieldScalar = string | number | boolean | null;

/** One row inside an object_list field. */
export type PluginObjectRow = Record<string, PluginFieldScalar>;

/** One value a field may take. */
export type PluginFieldValue = PluginFieldScalar | PluginObjectRow[];

/**
 * A condition on the form state: every key must match. An array matches when the current value is any of
 * its members, a scalar matches by strict equality.
 */
export type PluginVisibleWhen = Record<
  string,
  PluginFieldScalar | PluginFieldScalar[]
>;

export type PluginFieldType =
  | "choice"
  | "text"
  | "secret"
  | "integer"
  | "number"
  | "toggle"
  | "textarea"
  | "model_picker"
  | "service_picker"
  | "object_list";

export interface PluginFieldOption {
  value: string;
  label: string;
  description?: string;
  downloaded?: boolean;
  size_bytes?: number | null;
  custom?: boolean;
  recommended?: boolean;
}

export interface PluginSettingsField {
  key: string;
  type: PluginFieldType;
  label: string;
  description?: string;
  default?: PluginFieldValue;
  required?: boolean;
  options?: PluginFieldOption[];
  min?: number;
  max?: number;
  step?: number;
  max_length?: number;
  url?: boolean;
  pattern?: string;
  placeholder?: string;
  visible_when?: PluginVisibleWhen;
  options_op?: string;
  options_autoload?: boolean;
  /** Other field keys whose values the live options depend on. */
  options_depends_on?: string[];
  free_text?: boolean;
  download_action?: string;
  delete_action?: string;
  grant?: "executable" | "read_file";
  executable_names?: string[];
  origin_bound_secret?: boolean;
  fields?: PluginSettingsField[];
  min_items?: number;
  max_items?: number;
  item_label_field?: string;
  add_label?: string;
}

export interface PluginSettingsSection {
  id: string;
  title: string;
  description?: string;
  visible_when?: PluginVisibleWhen;
  fields: PluginSettingsField[];
}

export interface PluginActionInput {
  key: string;
  label: string;
  placeholder?: string;
  required?: boolean;
  pattern?: string;
}

export interface PluginSettingsAction {
  id: string;
  op?: string;
  label: string;
  description?: string;
  network?: boolean;
  heavy?: boolean;
  section?: string;
  visible_when?: PluginVisibleWhen;
  params?: Record<string, PluginFieldValue>;
  inputs?: PluginActionInput[];
  result_field?: string;
  confirm?: string | boolean;
}

export interface PluginSettingsPageSchema {
  slug: string;
  title: string;
  description?: string;
  test_action?: { label?: string; op?: string };
  service_capability?: string;
  service_field?: string;
  service_mode_field?: string;
  service_mode_value?: string;
  origin_field?: string;
  sections: PluginSettingsSection[];
  actions?: PluginSettingsAction[];
}

export interface PluginSettingsPageEntry {
  plugin_id: string;
  slug: string;
  title: string;
  kind: string;
  enabled: boolean;
  available: boolean;
  version: string | null;
  route: string;
}

export type ManagedServicePhase =
  | "idle"
  | "pulling"
  | "starting"
  | "ready"
  | "error";

export interface ManagedServicePrepareState {
  service_id: string;
  phase: ManagedServicePhase;
  image_present: boolean | null;
  downloaded_bytes: number;
  total_bytes: number;
  percent: number | null;
  layers_done: number;
  layers_total: number;
  message: string;
  error: string;
  updated_at: number;
}

export interface LinkedServiceInfo {
  id: string;
  name: string;
  version: string | null;
  installed: boolean;
  enabled: boolean;
  active: boolean;
  ready: boolean;
  image_present?: boolean | null;
  prepare?: ManagedServicePrepareState;
  gpu_help?: string;
  help_url?: string;
}

export interface LinkedServices {
  capability: string;
  managed_containers_available: boolean;
  managed_containers_reason: string;
  services: LinkedServiceInfo[];
  selected?: LinkedServiceInfo;
}

export interface PluginHostFlag {
  key: string;
  label: string;
  description?: string;
  value: boolean;
  visible_when?: PluginVisibleWhen;
}

export interface PluginHostFlags {
  title?: string;
  flags: PluginHostFlag[];
}

export interface PluginUiSettingsPanel {
  url: string;
  label?: string;
  full_bleed?: boolean;
}

export interface PluginSettingsData {
  plugin_id: string;
  name?: string;
  kind: string;
  installed: boolean;
  enabled: boolean;
  available: boolean;
  configured?: boolean;
  reason?: string;
  version: string | null;
  trusted?: boolean;
  settings_page: PluginSettingsPageSchema | null;
  ui_settings_panel?: PluginUiSettingsPanel | null;
  config: Record<string, PluginFieldValue>;
  secrets_configured: Record<string, boolean>;
  linked_services?: LinkedServices | null;
  /** The list form is preferred; a plain map of booleans is also accepted. */
  host_flags?: PluginHostFlags | Record<string, boolean> | null;
}

/** What save, test, options and actions all send: the unsaved form. */
export interface PluginSettingsDraft {
  config: Record<string, PluginFieldValue>;
  secrets?: Record<string, string>;
  clear_secrets?: string[];
}

export interface PluginSettingsSavePayload extends PluginSettingsDraft {
  host_flags?: Record<string, boolean>;
}

export interface PluginTestDetail {
  label: string;
  value: string;
}

export interface PluginTestResult {
  ok: boolean;
  pending?: boolean;
  service_id?: string;
  prepare?: ManagedServicePrepareState;
  server?: string;
  message?: string;
  latency_ms?: number;
  details?: PluginTestDetail[];
}

export interface PluginActionPayload extends Partial<PluginSettingsDraft> {
  field?: string;
  value?: PluginFieldValue;
  params?: Record<string, PluginFieldValue>;
  service_id?: string;
  async?: boolean;
}

export interface PluginActionResult {
  ok?: boolean;
  queued?: boolean;
  job_id?: number;
  message?: string;
  value?: string;
  size_bytes?: number | null;
}

class PluginSettingsApi extends BaseApi {
  constructor() {
    super("/plugins");
  }

  private path(pluginId: string, suffix: string) {
    return `/${encodeURIComponent(pluginId)}${suffix}`;
  }

  async pages() {
    const response =
      await this.get<DataWrapper<PluginSettingsPageEntry[]>>("/settings-pages");
    return response.data ?? [];
  }

  async settings(pluginId: string) {
    const response = await this.get<DataWrapper<PluginSettingsData>>(
      this.path(pluginId, "/settings"),
    );
    return response.data;
  }

  async save(pluginId: string, payload: PluginSettingsSavePayload) {
    const response = await this.postRaw<DataWrapper<PluginSettingsData>>(
      this.path(pluginId, "/settings"),
      payload,
    );
    return response.data.data;
  }

  async test(pluginId: string, draft: PluginSettingsDraft) {
    const response = await this.postRaw<DataWrapper<PluginTestResult>>(
      this.path(pluginId, "/test"),
      draft,
    );
    return response.data.data;
  }

  async options(pluginId: string, field: string, draft: PluginSettingsDraft) {
    const response = await this.postRaw<DataWrapper<PluginFieldOption[]>>(
      this.path(pluginId, "/options"),
      { ...draft, field },
    );
    return response.data.data ?? [];
  }

  async action<T = PluginActionResult>(
    pluginId: string,
    actionId: string,
    payload: PluginActionPayload,
  ) {
    const response = await this.postRaw<DataWrapper<T>>(
      this.path(pluginId, `/actions/${encodeURIComponent(actionId)}`),
      payload,
    );
    return response.data.data;
  }
}

export default new PluginSettingsApi();

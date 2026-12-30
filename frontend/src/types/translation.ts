import type {
  ModelOption,
  PluginField,
  PluginSecrets,
  PluginValues,
} from "@/components/plugin-settings";

export interface TranslationBackendType {
  label: string;
  description: string;
  fields: PluginField[];
  endpoints: string[];
}

export interface TranslationSchema {
  settings_version: number | null;
  fields: PluginField[];
  endpoints: string[];
  backend_types: Record<string, TranslationBackendType>;
}

export interface TranslationConnection {
  id: number;
  instance_id: number;
  position: number;
  backend_type: string;
  plugin_id: string;
  model: string;
  enabled: boolean;
  revision: number;
  awaiting_secrets: boolean;
  usable: boolean;
  settings_version: number | null;
  values: PluginValues;
  secrets: PluginSecrets;
}

export interface TranslationEngine {
  id: number;
  /** Set by the page, not the server: what the restart it waits for will do to its plugin. */
  awaiting_restart?: RestartChange;
  /**
   * Set by the page, not the server: its plugin is being removed while Bazarr+ runs. The row goes when the
   * calls the plugin already took are done, and nothing can be done with the engine meanwhile.
   */
  removing?: boolean;
  /** Set from the Plugin Hub installation switch. The engine settings can still be edited. */
  pluginDisabled?: boolean;
  plugin_id: string;
  name: string;
  official: boolean;
  /**
   * An engine kept from earlier versions that Bazarr+ runs itself (Lingarr): it has no plugin, so
   * `plugin` is null and there is nothing to install or update. Its settings come from `schema`
   * like any engine's.
   */
  legacy?: boolean;
  /** One line about what the engine does, shown on its card once it is ready. */
  description?: string;
  enabled: boolean;
  revision: number;
  awaiting_secrets: boolean;
  configured: boolean;
  settings_version: number | null;
  plugin_version: string | null;
  plugin: {
    name: string;
    version: string;
    active: boolean;
    /** A newer release the catalog offers. Absent when the server does not report updates. */
    update_version?: string | null;
  } | null;
  schema: TranslationSchema | null;
  values: PluginValues;
  secrets: PluginSecrets;
  connections: TranslationConnection[];
  legacy_install?: {
    offer: TranslationAvailableEngine | null;
    retry_at?: number | null;
    /** Whether a staged migration can still activate. Null when none is staged. */
    staged_eligible: boolean | null;
    connections: {
      id: number;
      revision: number;
      backend_type: string;
      pending: boolean;
      can_install: boolean;
      can_decline: boolean;
    }[];
  };
}

/** What the restart a plugin waits for will do: start an install, apply a staged update, or finish a removal. */
export type RestartChange = "install" | "update" | "removal";

/** An engine the catalog offers that is not installed. Installing it goes through the plugin install job. */
export interface TranslationAvailableEngine {
  plugin_id: string;
  name: string;
  version: string;
  /** The catalog source the install request names. */
  source: string;
  official?: boolean;
  description?: string;
  /** True when the engine needs no key and costs nothing. */
  free?: boolean;
  /** The addresses the engine sends subtitle text to, shown before installing. */
  destinations?: string[];
  /** Set by the page, not the server: what the restart it waits for will do to it. */
  awaiting_restart?: RestartChange;
}

/**
 * What the server can do beyond the settings themselves. The page shows a
 * control only when its capability is listed: spend and the queue counts
 * (`summary`), the cost caps (`limits`), the Test button (`test`), the list of
 * waiting jobs (`queue`). A server that lists none gets none of them.
 */
export type TranslationCapability = "summary" | "limits" | "test" | "queue";

export interface TranslationState {
  enabled: true;
  engine: number | null;
  fallback_engine: number | null;
  instances: TranslationEngine[];
  /** Absent when the server does not list installable engines. */
  available_engines?: TranslationAvailableEngine[];
  /** Absent on a server that has none of them. */
  capabilities?: TranslationCapability[];
}

/** A job that has not started yet, or waits to be tried again. */
export interface TranslationQueuedJob {
  job_id: string;
  media_type: string | null;
  media_id: number | null;
  media_route?: string | null;
  media_title: string | null;
  source_language: string | null;
  target_language: string | null;
  engine_instance_id: number | null;
  last_connection_id?: number | null;
  can_retry?: boolean;
  status: "queued" | "awaiting_retry";
  queued_at: string | null;
}

export interface TranslationJobActionResult {
  action:
    | "queued"
    | "handoff"
    | "rerouted"
    | "already_queued"
    | "cancelled"
    | "cancelling";
  job_id: string;
  queue_job_id: number | null;
  connection_id?: number | null;
}

export interface TranslationBulkCancelResult {
  action: "cancelled";
  cancelled: number;
  skipped: number;
}

export interface TranslationBulkRetryResult {
  action: "queued";
  queued: number;
  skipped: number;
  remaining: number;
}

export interface TranslationQueuePage {
  data: TranslationQueuedJob[];
  total: number;
}

/** Spend, caps and the queue. Dollar amounts; a cap of null is no cap. */
export interface TranslationSummary {
  month: { key: string; spent: number; cap: number | null };
  job_cap: number | null;
  queue: { running: number; pending: number; limit: number | null };
}

export type TranslationStatsTimeFrame =
  | "week"
  | "month"
  | "trimester"
  | "year"
  | "all";

export interface TranslationStatsTotals {
  jobs: number;
  completed: number;
  partial: number;
  failed: number;
  cancelled: number;
  running: number;
  awaiting_retry: number;
  failovers: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  batches: number;
  cost: number;
  avg_duration_seconds: number | null;
}

export interface TranslationStatsDailyPoint {
  date: string;
  jobs: number;
  completed: number;
  partial: number;
  failed: number;
  batches: number;
  tokens: number;
  cost: number;
}

export interface TranslationStatsModelRow {
  backend_type: string;
  model: string;
  jobs: number;
  batches: number;
  failovers: number;
  input_tokens: number;
  output_tokens: number;
  tokens: number;
  cost: number;
}

export interface TranslationStatsLanguagePairRow {
  source_language: string | null;
  target_language: string;
  jobs: number;
  completed: number;
  failed: number;
  tokens: number;
  cost: number;
}

export interface TranslationStats {
  time_frame: TranslationStatsTimeFrame;
  month: { key: string; spent: number; cap: number | null };
  job_cap: number | null;
  queue: { running: number; pending: number; limit: number | null };
  totals: TranslationStatsTotals;
  daily: TranslationStatsDailyPoint[];
  by_model: TranslationStatsModelRow[];
  by_language_pair: TranslationStatsLanguagePairRow[];
}

export interface TranslationLimitsBody {
  month_cap: number | null;
  job_cap: number | null;
}

export type HarnessName = "claude" | "codex" | "opencode";

export interface HarnessEntryStatus {
  authenticated: boolean;
  method: string | null;
}

export interface TranslationHarnessStatus {
  external_url: string;
  external_source: string;
  has_external_token: boolean;
  managed_containers_available: boolean;
  managed_containers_reason: string | null;
  managed_service_installed: boolean;
  managed_service_ready: boolean;
  ready: boolean;
  sentinel_url: string;
  harnesses: Record<HarnessName, HarnessEntryStatus>;
}

export interface CodexDeviceAuthResponse {
  session_id: string;
  harness?: HarnessName;
  status: "pending" | "awaiting_code" | "complete" | "failed" | "expired";
  verification_url: string | null;
  user_code: string | null;
  needs_code?: boolean;
  error?: string;
}

/**
 * What a connection test came to, beside `ok`: `failed` when a request went
 * out (or may have) and the back end did not answer as it should, `not_ready`
 * when nothing was sent because the engine could not take the test just now,
 * `refused` when nothing was sent because what is saved, or a cost cap, does
 * not allow it. A test that worked is `answered`.
 */
export type TranslationTestOutcome =
  | "answered"
  | "failed"
  | "not_ready"
  | "refused";

export interface TranslationTestResult {
  ok: boolean;
  message: string;
  latency_ms?: number | null;
  /** Absent on a server that does not say it: a test that is not ok then reads as failed. */
  outcome?: TranslationTestOutcome;
}

export type TranslationJobStatus =
  | "running"
  | "awaiting_retry"
  | "completed"
  | "partial"
  | "failed"
  | "cancelled"
  | "superseded"
  | "declined";

export interface TranslationHistoryConnection {
  connection_id: number | null;
  backend_type: string;
  models: string[];
  attempts: number;
  batches: number;
  input_tokens: number;
  output_tokens: number;
  cost: number;
  tokens_per_second?: number | null;
  failed_over: boolean;
  last_error_class: string | null;
}

export interface TranslationJobLive {
  queue_job_id: number | null;
  progress_value: number;
  progress_max: number;
  progress_message: string;
}

export interface TranslationHistoryJob {
  id: number;
  job_id: string;
  media_type: string | null;
  media_id: number | null;
  media_route?: string | null;
  media_title: string | null;
  source_language: string | null;
  target_language: string | null;
  source_label?: string | null;
  can_retry?: boolean;
  live?: TranslationJobLive | null;
  plugin_id: string | null;
  plugin_version: string | null;
  engine_instance_id: number | null;
  status: TranslationJobStatus;
  input_tokens: number;
  output_tokens: number;
  cost: number;
  duration_seconds?: number | null;
  tokens_per_second?: number | null;
  error_class: string | null;
  error_detail: string | null;
  failovers: number;
  declined_by_instance_id: number | null;
  declined_reason: string | null;
  taken_over_by_instance_id: number | null;
  started_at: string | null;
  finished_at: string | null;
  connections: TranslationHistoryConnection[];
}

export interface TranslationHistoryPage {
  data: TranslationHistoryJob[];
  total: number;
}

export interface TranslationNotice {
  code: string;
  message: string;
  instance_id: number | null;
}

/** A save: the values to store, secrets among them, and the consent given. */
export interface TranslationSaveBody {
  /** The revision the form was loaded with. The server refuses a save without it. */
  expected_revision?: number;
  enabled?: boolean;
  values?: PluginValues;
  clear_secrets?: string[];
  accept_destinations?: string[];
}

export interface TranslationConnectionBody extends TranslationSaveBody {
  backend_type?: string;
  plugin_id?: string;
}

export interface TranslationOptionsAnswer {
  available: boolean;
  items: ModelOption[];
  reason: string;
}

/** A refusal from the typed API, read off the response body. */
export interface TranslationRefusal {
  status: number;
  code: string;
  message: string;
  fieldErrors: Record<string, string>;
  destinations: string[];
}

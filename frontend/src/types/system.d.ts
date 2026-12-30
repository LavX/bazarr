declare namespace System {
  interface Announcements {
    text: string;
    link: string;
    hash: string;
    dismissible: boolean;
    timestamp: string;
    action?: "confirm_legacy_translator_stopped";
    action_token?: string;
  }

  interface Task {
    interval: string;
    job_id: string;
    job_running: boolean;
    name: string;
    next_run_in: string;
    next_run_time: string;
  }

  interface Jobs {
    job_id: number;
    /** The backend run that created the job. Ids restart with the backend, so a job is named by its id together with this. */
    session?: string;
    job_name: string;
    status: "pending" | "running" | "completed" | "failed" | "cancelled";
    last_run_time: string;
    is_progress: boolean;
    is_signalr: boolean;
    progress_value: number;
    progress_max: number;
    progress_message: string;
    /** Why a failed job failed, set by the job. */
    error?: JobError | null;
    /** What the user can do with a finished job, set by the job. */
    action?: JobAction | null;
    /** Optional in-app route linking this job to a detailed view. */
    link?: JobLink | null;
    /** Optional outcome severity when a completed job finished with issues. */
    severity?: "warning" | "error" | null;
    /** The job ended at Stop instead of finishing, which its "cancelled" status also says. Kept for consumers that keyed on the flag while a stopped job still read as completed. */
    stopped?: boolean;
    /** Who started the job: "user" for one an authenticated request enqueued, "scheduled" for the scheduler's own work. Null when nothing knows. */
    origin?: "user" | "scheduled" | null;
    /** Whether a failed job may be queued again with its original arguments. */
    retryable?: boolean;
    /** The failed job this one retries. */
    retry_of?: number | null;
    /** Elapsed execution time in whole seconds for finished jobs, or null. */
    duration?: number | null;
  }

  /** A job's outcome with the result it published, from `/system/jobs/result`. */
  interface JobResult<T = unknown> {
    job_id: number;
    session: string;
    status: Jobs["status"];
    error: JobError | null;
    /** What the job published; partial while it runs. Null before it publishes. */
    result: T | null;
  }

  interface JobError {
    reason: string;
    message: string;
  }

  interface JobLink {
    path: string;
    label: string;
  }

  /**
   * A typed action a finished job offers. The frontend runs each kind through
   * the handler registered for it, so the drawer and the notification never
   * need to know which feature the job belongs to.
   */
  interface JobAction {
    kind: string;
    label: string;
    [key: string]: unknown;
  }

  /**
   * One configured media server destination. These are multi-instance, so the
   * status endpoint reports a list: two Embys are two entries, each named
   * after the instance. Only destinations actually in use appear at all.
   *
   * `state` is what is honestly known right now. "checking" means no probe has
   * answered yet, not that the server is down, and it resolves on a later
   * poll. "unreachable" carries no version rather than a stale one.
   */
  interface MediaServerStatus {
    id: string;
    kind: "emby" | "jellyfin" | "plex" | "silo";
    name: string;
    state: "connected" | "unreachable" | "checking";
    /** Empty when the server does not report one. Silo never does. */
    version: string;
    /**
     * Seconds this answer can stay as it is. Zero means a probe is running
     * now, so asking again shortly may return something else. Anything else
     * is time left on a cached value that cannot change before it expires,
     * which is how long the page may wait before asking again.
     *
     * Absent on responses from before the field existed, which reads as "no
     * idea", not as "ask again immediately".
     */
    refresh_in?: number;
  }

  interface Status {
    bazarr_config_directory: string;
    bazarr_directory: string;
    bazarr_version: string;
    build_commit: string;
    build_date: string;
    database_engine: string;
    database_migration: string;
    operating_system: string;
    package_version: string;
    python_version: string;
    radarr_version: string;
    sportarr_version: string;
    sonarr_version: string;
    /**
     * Absent on responses from before media servers were reported, so every
     * reader must tolerate undefined rather than assume a list.
     */
    media_servers?: System.MediaServerStatus[];
    start_time: number;
    timezone: string;
    cpu_cores: number;
    compat_active: boolean;
    /**
     * The configured translator's answer to "can a translation run", with the
     * reason when it cannot. Absent on responses from before the gate was
     * reported, so every reader must tolerate undefined rather than assume an
     * answer.
     */
    translation_availability?: System.TranslationAvailability;
    /**
     * True only when the v2 translation runtime is switched on and ready.
     * Absent otherwise and on responses from before the field.
     */
    translation_runtime_v2?: boolean;
    /** True only when the v2 runtime is switched on but cannot serve requests. */
    translation_runtime_v2_unavailable?: boolean;
    /**
     * The editor's own answer to the same question: it translates through the
     * AI Subtitle Translator service whatever the settings page has selected,
     * so this field answers for that engine and the editor's controls match
     * the 409 its endpoint gives, instead of the configured engine's answer,
     * which can differ in both directions. Absent on responses from before
     * the field existed, so every reader must tolerate undefined.
     */
    editor_translation_availability?: System.TranslationAvailability;
    /**
     * Whether an AI translator (OpenRouter or Gemini) is the configured engine
     * and the translation gate lets it run. Onboarding asks this instead of
     * the gate's answer, which the shipped Google engine always passes.
     * Absent on responses from before the field existed, so every reader must
     * tolerate undefined.
     */
    ai_translator_configured?: boolean;
    /** True when the WhisperAI transcriber plugin or a standalone Whisper GPU service plugin is installed. */
    whisper_plugin_installed?: boolean;
    /** Live availability state for the WhisperAI transcriber and managed GPU service plugins. */
    whisper_availability?: {
      installed: boolean;
      transcriber_plugin_installed?: boolean;
      active: boolean;
      enabled: boolean;
      configured: boolean;
      available: boolean;
      plugin_id: string;
      version: string | null;
      reason: string;
    };
    /** Live availability state for the LAPSE synchronization engine. */
    lapse_availability?: {
      available: boolean;
      mode: "remote" | "local" | "unconfigured";
      target: string;
      reason: string;
    };
    /** Generic host egress proxy router status (managed by an optional egress_proxy plugin). */
    egress_proxy?: System.EgressProxyStatus;
    /**
     * What confines plugin workers on this host. Absent on responses from
     * before the field existed, so every reader must tolerate undefined.
     */
    sandbox?: System.SandboxStatus;
    /**
     * The name of the catalog source that may install plugins of every kind
     * without the official catalog's checks. Null on a normal install, and
     * absent on responses from before the field existed.
     */
    dev_plugin_source?: string | null;
  }

  interface EgressProxyStatus {
    active: boolean;
    plugin_id: string | null;
    plugin_name: string | null;
    mode: string;
    state: string;
    kill_switch: boolean;
  }

  interface SandboxStatus {
    abi: number;
    enforced: boolean;
    /**
     * Whether plugin workers actually run sandboxed. The host can be able to
     * sandbox (enforced) while workers still start the old way.
     */
    workers_sandboxed: boolean;
    filesystem: "enforced" | "declared";
    network: "enforced" | "declared";
    signal_scope: "enforced" | "declared";
    capabilities: "dropped" | "declared";
    label: string;
    reason: string;
    limitations: string[];
    /**
     * True while the host's one-time sandbox check is still running. The other
     * fields then carry placeholders and the label says it is checking.
     */
    pending?: boolean;
    /**
     * What confines subtitle provider workers. Absent on responses from before
     * the field existed.
     */
    providers?: ProviderSandboxStatus;
  }

  interface ProviderSandboxStatus {
    /** The "Sandbox subtitle provider plugins" setting. */
    enabled: boolean;
    /**
     * enforced: the filesystem ruleset applies in full. partial: it applies,
     * and the notice names the gaps (an older Landlock ABI, or no way to keep
     * a plugin off Bazarr+'s own port while authentication is off).
     * unsandboxed: the kernel has no Landlock, or a client started without the
     * ruleset (see notice). blocked: the host may enforce it, but its check
     * failed or a start could not apply the ruleset, so providers are refused.
     * off: switched off. pending: the host check is still running.
     */
    state:
      | "enforced"
      | "partial"
      | "unsandboxed"
      | "blocked"
      | "off"
      | "pending";
    /**
     * Why providers run without the sandbox, or what a partial one leaves
     * open; null when nothing is wrong.
     */
    notice: string | null;
    /** The providers recorded as started without the sandbox. */
    unsandboxed: string[];
    /** The providers whose start was refused. */
    blocked?: string[];
    /** What the provider profile leaves open on every kernel. */
    limitations?: string[];
  }

  interface TranslationAvailability {
    available: boolean;
    reason: string;
  }

  interface Backups {
    type: string;
    filename: string;
    size: string;
    date: string;
    id: number;
  }

  interface Health {
    object: string;
    issue: string;
  }

  interface Provider {
    name: string;
    status: string;
    retry: string;
  }

  interface FlareSolverrStatus {
    /** The address providers fall back to, empty when none is configured. */
    url: string;
    source: "setting" | "env" | "none";
    /** A FlareSolverr or Trawl container that answered next to Bazarr, never used until accepted. */
    detected: string | null;
    /** True until the first check has finished; the answer then arrives on a later read. */
    detecting: boolean;
    /** Whether the sibling answered at all, even when it is the address in use. */
    sibling_found: boolean;
  }

  /** What the Test of a typed FlareSolverr address found. */
  interface FlareSolverrTestResult {
    ok: boolean;
    code:
      | "ok"
      | "not_flaresolverr"
      | "unreachable"
      | "timeout"
      | "tls"
      | "invalid_address";
    /** A short sentence for the person. */
    message: string;
    /** The FlareSolverr or Trawl version, when it answered and reported one. */
    version: string | null;
    /** Which address was tested: the typed one, or the one in use when the field was empty. */
    source: "typed" | "setting" | "env" | "none";
  }

  interface ProviderSearchOutcome {
    name: string;
    status: "found" | "empty" | "failed" | "throttled" | "busy" | "excluded";
    results: number;
  }

  type LogType = "INFO" | "WARNING" | "ERROR" | "DEBUG" | "CRITICAL";

  interface Log {
    type: System.LogType;
    // Null only for lines ahead of the file's first record.
    timestamp: string | null;
    message: string;
    exception?: string | null;
  }

  // The minimum severity GET system/logs accepts as its level parameter.
  type LogLevel = "debug" | "info" | "warning" | "error" | "critical";

  // A stored filter the server could not apply, so the log it returned is
  // not filtered by it.
  interface LogFilterError {
    filter: "include" | "exclude";
    pattern: string;
    message: string;
  }

  interface LogPage extends DataWrapperWithTotal<Log> {
    offset: number;
    limit: number;
    filter_errors: LogFilterError[];
  }

  interface LogQuery {
    limit: number;
    offset: number;
    level?: LogLevel;
    contains?: string;
    // The total from the response paging started from, so an older page
    // skips what arrived since instead of shifting.
    baselineTotal?: number;
  }
}

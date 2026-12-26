import BaseApi from "./base";

export type ProviderHubManifest = LooseObject;

export interface ProviderHubCatalogSource {
  id?: string;
  name: string;
  type?: string;
  scope?: "providers" | "plugins";
  url: string;
  enabled?: boolean;
  trusted: boolean;
  last_checked_at?: string | null;
  last_error?: string | null;
  resolved_commit?: string | null;
  dev_ref?: string | null;
  official?: boolean;
  /** Why the source is trusted or not, for example "outside main and beta". */
  trust_reason?: string | null;
  /**
   * "bundled" while the catalog shown is the snapshot shipped in the release
   * image, because the source has not refreshed successfully yet.
   */
  catalog_status?: string | null;
  /**
   * Where the catalog of the last refresh came from: "raw" for GitHub, or
   * "pages" for the mirror that stands in when GitHub refuses. Absent for a
   * source that never uses the mirror.
   */
  last_origin?: "raw" | "pages" | null;
  /** Why the last refresh moved on from GitHub, when it did. */
  last_failure?: ProviderHubCatalogFailure | null;
}

export interface ProviderHubCatalogFailure {
  surface: string;
  origin: string;
  kind: string;
  status?: number | null;
  at?: string | null;
  /** When GitHub says it will answer again, if it said. */
  retry_at?: string | null;
}

export interface ProviderHubCatalogEntry {
  source?: string;
  source_name?: string;
  provider_id: string;
  name?: string;
  version: string;
  trusted: boolean;
  manifest?: ProviderHubManifest | string | null;
  manifest_json?: ProviderHubManifest | string | null;
  resolved_commit?: string | null;
  /** Set when this entry cannot be installed from its source, with the reason. */
  blocked_reason?: string | null;
  /** "bundled" for an entry read from the snapshot in the release image. */
  origin?: string | null;
}

export interface ProviderHubCatalog {
  sources: ProviderHubCatalogSource[];
  entries: ProviderHubCatalogEntry[];
}

export interface ProviderHubRuntimeStatus {
  entitled: boolean | null;
  exhausted: boolean | null;
  remaining: number | null;
  limit: number | null;
  reset_at: string | null;
  reported_at: string;
}

/** One host capability a plugin declares, and whether the host can supply it right now. */
export interface ProviderHubCapabilityHealth {
  /** The answer of the last check of the service. */
  state: "ready" | "unreachable";
  /** Why, in a word: ok, unreachable, timeout, tls, not_flaresolverr or invalid_address. */
  code: string;
  /** When it was checked, in seconds since the epoch. */
  checked_at: number;
  /** The version the service reported, when it answered. */
  version?: string;
}

export interface ProviderHubCapability {
  capability: string;
  /**
   * Where the answer comes from: an address the user typed (a setting or the environment), a service
   * Bazarr+ runs itself, the host itself, or nowhere.
   */
  source: "setting" | "env" | "managed" | "host" | "none";
  ready: boolean;
  /** Why it is not ready, in a sentence. Empty when it is. */
  reason: string;
  /** True when someone else runs the service: an address the user typed. Absent otherwise. */
  external?: boolean;
  /** The last health check of an external service. Absent until it is tested or used. */
  health?: ProviderHubCapabilityHealth;
}

export interface ProviderHubInstallation {
  provider_id: string;
  name?: string;
  active_version?: string | null;
  staged_version?: string | null;
  /** The action that produced the staged release, when it is a rollback. */
  staged_action?: "rollback" | null;
  state: string;
  /**
   * True while a change waits on a restart to take effect. The server works it out from the plugin's
   * kind, so a kind that attaches live never sets it. Every restart prompt reads this and nothing else.
   */
  needs_restart?: boolean;
  trusted?: boolean;
  active_path?: string | null;
  staged_path?: string | null;
  python_path?: string | null;
  staged_python_path?: string | null;
  last_error?: string | null;
  /** True when the plugin's Python environment is missing or fails its check. */
  needs_repair?: boolean;
  /** True when the official catalog revoked the active release. It does not start after a restart. */
  revoked?: boolean;
  /** Why the active release is revoked, and what to do. It stays when last_error is replaced. */
  revoked_reason?: string | null;
  /** Why the plugin is held back at boot, for a revoked release or one whose supplier is not running. */
  blocked_reason?: string | null;
  runtime_status?: ProviderHubRuntimeStatus;
  installed_at?: string | null;
  activated_at?: string | null;
  manifest?: ProviderHubManifest;
  /** "catalog" for marketplace installs, "local" for uploaded packages. */
  origin?: string;
  /**
   * Catalog source id the install is bound to and updates from. Null for local
   * packages and for installs whose source is unknown or gone.
   */
  source_id?: string | null;
  /** The bound source's name from Bazarr+'s own source records. */
  source_name?: string | null;
  /** False until the next catalog refresh binds an install made before installs recorded their source. */
  source_bound?: boolean;
  /** Why the install lost its trust or its source, and the way back. */
  trust_note?: string | null;
  /** Absent for a plugin that declares no capability the host supplies. */
  capabilities?: ProviderHubCapability[];
}

/**
 * An install names a catalog entry. A raw manifest is accepted only when it
 * equals an entry the catalog holds.
 */
export type ProviderHubInstallRequest =
  | { source: string; provider_id: string; version: string }
  | { manifest: ProviderHubManifest };

export interface ProviderHubJob {
  id?: string;
  action?: string;
  state?: string;
  message?: string | null;
  target_kind?: "provider" | "source" | "system" | null;
  target_id?: string | null;
  target_name?: string | null;
  source_id?: string | null;
  source_name?: string | null;
  from_version?: string | null;
  to_version?: string | null;
  error?: string | null;
  details?: Record<string, unknown> | null;
  duration_ms?: number | null;
  created_at?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
  updated_at?: string | null;
}

/**
 * What a lifecycle action answers: the id of the backend job doing the work.
 * Null when the backend queued nothing to follow.
 */
export interface ProviderHubJobRef {
  job_id: number | null;
}

export interface ProviderHubTestResult {
  provider_id: string;
  ok: boolean;
  status: string;
  message: string;
  details?: LooseObject;
}

class ProviderHubApi extends BaseApi {
  constructor() {
    super("/provider-hub");
  }

  catalog() {
    return this.get<ProviderHubCatalog>("/catalog");
  }

  async refreshCatalog() {
    const response = await this.postRaw<ProviderHubJobRef>("/catalog/refresh");
    return response.data;
  }

  async addCatalogSource(name: string, url: string) {
    const response = await this.postRaw<LooseObject>("/catalog/sources", {
      name,
      url,
    });
    return response.data;
  }

  async removeCatalogSource(name: string) {
    await this.delete(`/catalog/sources/${encodeURIComponent(name)}`);
  }

  async patchCatalogSource(name: string, payload: { dev_ref?: string | null }) {
    const response = await this.patchRaw<ProviderHubCatalogSource>(
      `/catalog/sources/${encodeURIComponent(name)}`,
      payload,
    );
    return response.data;
  }

  async providers() {
    const response =
      await this.get<DataWrapper<ProviderHubInstallation[]>>("/providers");
    return response.data;
  }

  async install(request: ProviderHubInstallRequest) {
    const response = await this.postRaw<ProviderHubJobRef>(
      "/installations",
      request,
    );
    return response.data;
  }

  async installLocal(file: File) {
    const form = new FormData();
    form.append("file", file);
    // Override the client's default application/json Content-Type so Axios sends
    // real multipart/form-data (with boundary) and Flask populates request.files.
    const response = await this.postRaw<ProviderHubJobRef>(
      "/installations/local",
      form,
      undefined,
      { "Content-Type": "multipart/form-data" },
    );
    return response.data;
  }

  async uninstall(providerId: string) {
    const response = await this.delete<ProviderHubJobRef>(
      `/installations/${encodeURIComponent(providerId)}`,
    );
    return response.data;
  }

  async repair(providerId: string) {
    const response = await this.postRaw<ProviderHubJobRef>(
      `/installations/${encodeURIComponent(providerId)}/repair`,
    );
    return response.data;
  }

  async test(providerId: string) {
    const response = await this.postRaw<ProviderHubTestResult>(
      `/providers/${encodeURIComponent(providerId)}/test`,
    );
    return response.data;
  }

  async checkUpdates() {
    const response = await this.postRaw<LooseObject>("/updates/check");
    return response.data;
  }

  async applyUpdate(providerId: string) {
    const params: LooseObject = {};
    params["provider_id"] = providerId;
    const response = await this.postRaw<ProviderHubJobRef>(
      "/updates/apply",
      undefined,
      params,
    );
    return response.data;
  }

  async jobs() {
    const response = await this.get<DataWrapper<ProviderHubJob[]>>("/jobs");
    return response.data;
  }
}

const providerHubApi = new ProviderHubApi();
export default providerHubApi;

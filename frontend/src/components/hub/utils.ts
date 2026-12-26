import { IconDefinition } from "@fortawesome/fontawesome-svg-core";
import {
  faCheckCircle,
  faCircleDot,
  faCircleNotch,
  faClock,
  faPause,
  faXmarkCircle,
} from "@fortawesome/free-solid-svg-icons";
import type {
  ProviderHubCatalog,
  ProviderHubCatalogEntry,
  ProviderHubCatalogSource,
  ProviderHubInstallation,
  ProviderHubManifest,
} from "@/apis/raw/providerHub";

export type ProviderState =
  | "active"
  | "staged"
  | "failed"
  | "removed"
  | "inactive"
  | string
  | undefined;

export type JobState =
  | "completed"
  | "pending"
  | "running"
  | "failed"
  | string
  | undefined;

export type Tone = "success" | "warning" | "danger" | "info" | "neutral";

export interface StatusMeta {
  tone: Tone;
  icon: IconDefinition;
  label: string;
}

const PROVIDER_STATE_META: Record<string, StatusMeta> = {
  active: { tone: "success", icon: faCheckCircle, label: "Active" },
  staged: { tone: "warning", icon: faClock, label: "Staged" },
  failed: { tone: "danger", icon: faXmarkCircle, label: "Failed" },
  removed: { tone: "neutral", icon: faCircleDot, label: "Removed" },
  inactive: { tone: "neutral", icon: faPause, label: "Inactive" },
};

const JOB_STATE_META: Record<string, StatusMeta> = {
  completed: { tone: "success", icon: faCheckCircle, label: "Completed" },
  pending: { tone: "info", icon: faClock, label: "Pending" },
  running: { tone: "warning", icon: faCircleNotch, label: "Running" },
  failed: { tone: "danger", icon: faXmarkCircle, label: "Failed" },
};

export function getProviderStateMeta(state: ProviderState): StatusMeta {
  if (state && PROVIDER_STATE_META[state]) {
    return PROVIDER_STATE_META[state];
  }
  return { tone: "info", icon: faCircleDot, label: state ?? "Unknown" };
}

export function getJobStateMeta(state: JobState): StatusMeta {
  if (state && JOB_STATE_META[state]) {
    return JOB_STATE_META[state];
  }
  return { tone: "info", icon: faCircleDot, label: state ?? "Unknown" };
}

export function parseManifest(
  entry: ProviderHubCatalogEntry | LooseObject | null | undefined,
): ProviderHubManifest | null {
  if (!entry) return null;
  const candidate =
    (entry as LooseObject).manifest ?? (entry as LooseObject).manifest_json;
  if (candidate == null) return null;
  if (typeof candidate === "string") {
    try {
      return JSON.parse(candidate) as ProviderHubManifest;
    } catch {
      return null;
    }
  }
  if (typeof candidate === "object") {
    return candidate as ProviderHubManifest;
  }
  return null;
}

const CAPTCHA_FIELD_RE = /captcha/i;
const FLARESOLVERR_FIELD_RE = /flaresolverr/i;

function configSchemaHasFieldKey(manifest: LooseObject, re: RegExp): boolean {
  const props = (manifest.config_schema as LooseObject | undefined)?.properties;
  if (!props || typeof props !== "object") return false;
  return Object.keys(props).some((key) => re.test(key));
}

function manifestHasCapability(
  entry: ProviderHubCatalogEntry | LooseObject | null | undefined,
  flagKey: string,
  fieldRe: RegExp,
): boolean {
  const manifest = parseManifest(entry) as LooseObject | null;
  if (!manifest) return false;
  // An explicit catalog capability flag is authoritative.
  if (typeof manifest[flagKey] === "boolean") {
    return manifest[flagKey] as boolean;
  }
  // Otherwise fall back to the objective signal: the provider exposes a config
  // field for it. Field keys (not description text) avoid false positives such
  // as a provider whose description merely says "no captcha required".
  return configSchemaHasFieldKey(manifest, fieldRe);
}

/**
 * Whether a catalog provider can use an external anti-captcha service to solve
 * captchas (for example reCAPTCHA or image verification). Honours an explicit
 * `anti_captcha` manifest flag, else detects a `captcha*` config field.
 * Note: FlareSolverr is a Cloudflare bypass, not a captcha solver, and is
 * surfaced separately via usesFlaresolverr.
 * See https://github.com/LavX/bazarr/issues/215
 */
export function usesAntiCaptcha(
  entry: ProviderHubCatalogEntry | LooseObject | null | undefined,
): boolean {
  return manifestHasCapability(entry, "anti_captcha", CAPTCHA_FIELD_RE);
}

/**
 * Whether a catalog provider can use FlareSolverr to clear Cloudflare browser
 * challenges. Honours an explicit `flaresolverr` manifest flag, else detects a
 * `flaresolverr*` config field.
 * See https://github.com/LavX/bazarr/issues/215
 */
export function usesFlaresolverr(
  entry: ProviderHubCatalogEntry | LooseObject | null | undefined,
): boolean {
  return manifestHasCapability(entry, "flaresolverr", FLARESOLVERR_FIELD_RE);
}

interface ParsedSemver {
  core: number[];
  prerelease: string[];
}

function splitVersionTokens(value: string): string[] {
  return value.match(/\d+|[A-Za-z]+/g) ?? [];
}

function parseSemver(version: string): ParsedSemver {
  const withoutBuild = version.split("+", 1)[0] ?? "";
  const prereleaseIndex = withoutBuild.indexOf("-");
  const coreText =
    prereleaseIndex === -1
      ? withoutBuild
      : withoutBuild.slice(0, prereleaseIndex);
  const prereleaseText =
    prereleaseIndex === -1 ? "" : withoutBuild.slice(prereleaseIndex + 1);
  const prerelease: string[] = [];
  const core = coreText.split(".").map((part) => {
    const match = /^\d+/.exec(part);
    if (!match) {
      prerelease.push(...splitVersionTokens(part));
      return 0;
    }
    const suffix = part.slice(match[0].length);
    if (suffix) {
      prerelease.push(...splitVersionTokens(suffix));
    }
    return Number(match[0]);
  });
  if (prereleaseText) {
    prerelease.push(...splitVersionTokens(prereleaseText));
  }

  while (core.length < 3) core.push(0);
  return { core, prerelease };
}

function comparePrereleaseIdentifier(a: string, b: string): number {
  const aNumeric = /^\d+$/.test(a);
  const bNumeric = /^\d+$/.test(b);
  if (aNumeric && bNumeric) {
    return Number(a) - Number(b);
  }
  if (aNumeric !== bNumeric) {
    return aNumeric ? -1 : 1;
  }
  return a.localeCompare(b);
}

export function compareSemverParts(a: string, b: string): number {
  const aVersion = parseSemver(a);
  const bVersion = parseSemver(b);
  const len = Math.max(aVersion.core.length, bVersion.core.length);
  for (let i = 0; i < len; i++) {
    const av = aVersion.core[i] ?? 0;
    const bv = bVersion.core[i] ?? 0;
    if (av !== bv) return av - bv;
  }
  if (aVersion.prerelease.length === 0 && bVersion.prerelease.length === 0) {
    return 0;
  }
  if (aVersion.prerelease.length === 0) return 1;
  if (bVersion.prerelease.length === 0) return -1;

  const prereleaseLen = Math.max(
    aVersion.prerelease.length,
    bVersion.prerelease.length,
  );
  for (let i = 0; i < prereleaseLen; i++) {
    const av = aVersion.prerelease[i];
    const bv = bVersion.prerelease[i];
    if (av == null) return -1;
    if (bv == null) return 1;
    const comparison = comparePrereleaseIdentifier(av, bv);
    if (comparison !== 0) return comparison;
  }
  return 0;
}

/**
 * The newest catalog entry for a provider. With `sourceId`, only that source's
 * installable entries count, which is where an install takes its updates from:
 * null (no bound source) matches nothing.
 */
export function getLatestCatalogEntry(
  catalog: ProviderHubCatalog | undefined | null,
  providerId: string,
  sourceId?: string | null,
): ProviderHubCatalogEntry | null {
  const entries = catalog?.entries ?? [];
  // An entry from the snapshot in the release image is never an update: it is
  // not newer than anything fetched, and the backend has no manifest to apply.
  const matching = entries.filter(
    (e) =>
      e.provider_id === providerId &&
      (sourceId === undefined ||
        (e.source === sourceId && !e.blocked_reason && e.origin !== "bundled")),
  );
  if (matching.length === 0) return null;
  return matching.reduce(
    (best, current) =>
      compareSemverParts(current.version ?? "0", best.version ?? "0") > 0
        ? current
        : best,
    matching[0],
  );
}

/**
 * Whether a restart has to happen before anything else can be done with this plugin. The server's
 * `needs_restart` says a change waits for one. A revoked release that nothing is staged to replace only
 * needs the restart to stop it, so the person can still update or remove it first.
 */
export function isAwaitingRestart(
  installation: ProviderHubInstallation,
): boolean {
  if (!installation.needs_restart) {
    return false;
  }
  return !(
    installation.revoked === true &&
    !installation.staged_version &&
    installation.state !== "removed"
  );
}

/**
 * Whether the plugin is being removed while Bazarr+ runs: its removal waits for no restart, and the row goes when
 * the calls the plugin already took are done. Nothing can be done with it meanwhile.
 */
export function isRemoving(installation: ProviderHubInstallation): boolean {
  return (
    installation.state === "removed" && installation.needs_restart !== true
  );
}

export function isUpdateAvailable(
  provider: ProviderHubInstallation,
  catalog: ProviderHubCatalog | undefined | null,
): boolean {
  if (!provider.active_version) return false;
  if (isAwaitingRestart(provider)) return false;
  // A plugin that is being removed is on its way out, so nothing newer is offered for it.
  if (isRemoving(provider)) return false;
  const latest = getLatestCatalogEntry(
    catalog,
    provider.provider_id,
    provider.source_id ?? null,
  );
  if (!latest) return false;
  return compareSemverParts(latest.version, provider.active_version) > 0;
}

export interface UpdateSummary {
  available: ProviderHubInstallation[];
  pendingRestart: ProviderHubInstallation[];
}

export function summarizeUpdates(
  providers: ProviderHubInstallation[] | undefined,
  catalog: ProviderHubCatalog | undefined | null,
): UpdateSummary {
  const list = providers ?? [];
  return {
    // Local packages are owned by their uploaded file, so a catalog update is
    // never offered for them (the backend also refuses apply_update for local).
    available: list.filter(
      (p) => p.origin !== "local" && isUpdateAvailable(p, catalog),
    ),
    // A revoked running plugin is on offer to update, not waiting: counting it here would count it twice.
    pendingRestart: list.filter((p) => isAwaitingRestart(p)),
  };
}

export interface ParsedGitHubUrl {
  owner: string;
  repo: string;
  suggestedName: string;
}

export function parseGitHubUrl(url: string): ParsedGitHubUrl | null {
  const trimmed = url.trim();
  if (!trimmed) return null;
  let host: string;
  let pathname: string;
  try {
    const parsed = new URL(trimmed);
    host = parsed.host.toLowerCase();
    pathname = parsed.pathname;
  } catch {
    return null;
  }
  if (host !== "github.com" && host !== "raw.githubusercontent.com") {
    return null;
  }
  const parts = pathname.split("/").filter(Boolean);
  if (parts.length < 2) return null;
  const owner = parts[0];
  const repo = parts[1].replace(/\.git$/, "");
  if (!owner || !repo) return null;
  return { owner, repo, suggestedName: `${owner}/${repo}` };
}

export function parseGitHubRef(url: string): string | null {
  const trimmed = url.trim();
  if (!trimmed) return null;
  let pathname: string;
  try {
    pathname = new URL(trimmed).pathname;
  } catch {
    return null;
  }
  const parts = pathname.split("/").filter(Boolean);
  // /<owner>/<repo>/blob/<ref>/<path...>
  if (parts.length < 5) return null;
  if (parts[2] !== "blob" && parts[2] !== "raw") return null;
  return parts[3] || null;
}

export function formatRelativeTime(
  iso: string | null | undefined,
  now: Date = new Date(),
): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const diffMs = now.getTime() - d.getTime();
  const absSec = Math.abs(diffMs) / 1000;
  if (absSec < 5) return "just now";
  if (absSec < 60) return `${Math.round(absSec)}s ago`;
  const minutes = absSec / 60;
  if (minutes < 60) return `${Math.round(minutes)}m ago`;
  const hours = minutes / 60;
  if (hours < 24) return `${Math.round(hours)}h ago`;
  const days = hours / 24;
  if (days < 30) return `${Math.round(days)}d ago`;
  const months = days / 30;
  if (months < 12) return `${Math.round(months)}mo ago`;
  return `${Math.round(months / 12)}y ago`;
}

export function formatAbsoluteTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d
    .toISOString()
    .replace("T", " ")
    .replace(/\.\d+Z$/, " UTC");
}

/**
 * What to tell the user about the origin of a source's catalog, or null when
 * it came from GitHub. The mirror carries the same signed catalog, so the
 * note is a plain statement of where it was read from, with the time GitHub
 * says it will answer again when it said one.
 */
export function describeCatalogOrigin(
  source: Pick<ProviderHubCatalogSource, "last_origin" | "last_failure">,
  now: Date = new Date(),
): string | null {
  if (source.last_origin !== "pages") return null;
  const base =
    "This catalog was read from the GitHub Pages mirror because GitHub did not answer.";
  const retryAt = source.last_failure?.retry_at;
  const reset = retryAt ? new Date(retryAt) : null;
  if (!reset || Number.isNaN(reset.getTime())) return base;
  if (reset.getTime() > now.getTime()) {
    return `${base} GitHub allows requests again at ${formatAbsoluteTime(retryAt)}.`;
  }
  return `${base} GitHub's limit has passed, so the next refresh asks GitHub first.`;
}

export function formatDuration(durationMs: number | null | undefined): string {
  if (durationMs == null || Number.isNaN(durationMs)) return "";
  if (durationMs < 1) return "<1ms";
  if (durationMs < 1000) return `${Math.round(durationMs)}ms`;
  const seconds = durationMs / 1000;
  if (seconds < 60) return `${seconds.toFixed(seconds < 10 ? 1 : 0)}s`;
  const minutes = Math.floor(seconds / 60);
  const remainder = Math.round(seconds - minutes * 60);
  return remainder > 0 ? `${minutes}m ${remainder}s` : `${minutes}m`;
}

const ACTION_LABELS: Record<string, string> = {
  install: "Install plugin",
  stage_update: "Stage update",
  activate: "Activate plugin",
  uninstall: "Uninstall plugin",
  repair: "Repair plugin",
  test_connection: "Test connection",
  refresh_catalog: "Refresh catalog",
  check_updates: "Check updates",
  add_source: "Add source",
  update_source: "Update source",
  remove_source: "Remove source",
};

export function getActionLabel(action: string | null | undefined): string {
  if (!action) return "Unknown action";
  return (
    ACTION_LABELS[action] ??
    action.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase())
  );
}

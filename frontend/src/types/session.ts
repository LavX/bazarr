export const PERMISSIONS = [
  "discover.search",
  "library.read",
  "subtitles.write",
  "subtitles.translate",
  "library.manage",
  "admin",
] as const;

export type Permission = (typeof PERMISSIONS)[number];

export const PERMISSION_DESCRIPTIONS: Record<Permission, string> = {
  "discover.search":
    "Search external subtitle providers, preview results and download subtitle files to the browser.",
  "library.read":
    "Browse the local series, movies, episodes, history, wanted and blacklist views and read subtitle text. Reveals local media file names and folder paths.",
  "subtitles.write":
    "Download subtitles into the library, upload, edit, sync, combine, promote, delete and blacklist subtitles. Includes library read.",
  "subtitles.translate":
    "Start and monitor AI translation jobs and read translation history. Includes subtitle write and library read.",
  "library.manage":
    "Change language profiles on items, scan disk, run mass actions and trigger wanted searches. Includes subtitle write and library read.",
  admin:
    "Full access to settings, users, roles, backups, logs, system status, integrations, hubs and service controls. Includes all other permissions.",
};

export const PERMISSION_IMPLIES: Record<Permission, readonly Permission[]> = {
  "discover.search": [],
  "library.read": [],
  "subtitles.write": ["library.read"],
  "subtitles.translate": ["subtitles.write", "library.read"],
  "library.manage": ["subtitles.write", "library.read"],
  admin: [
    "discover.search",
    "library.read",
    "subtitles.write",
    "subtitles.translate",
    "library.manage",
  ],
};

export interface UiSettingsGeneral {
  instance_name?: string;
  base_url?: string;
  theme?: string;
  page_size?: number;
  use_sonarr?: boolean;
  use_radarr?: boolean;
  use_sportarr?: boolean;
  metadata_language?: string;
  hi_extension?: string;
  local_subtitle_score?: number;
  use_embedded_subs?: boolean;
  embedded_subs_show_desired?: boolean;
  enabled_providers?: string[];
  serie_default_enabled?: boolean;
  serie_default_profile?: number;
  movie_default_enabled?: boolean;
  movie_default_profile?: number;
  setup_complete?: boolean;
}

export interface UiSettingsDiscover {
  tmdb_configured?: boolean;
  metadata_revision?: string;
  locale?: string;
}

export interface UiSettingsLanguages {
  enabled?: string[];
}

export interface UiSettingsSubsync {
  max_offset_seconds?: number;
  no_fix_framerate?: boolean;
  gss?: boolean;
  output_mode?: string;
}

export interface UiSettingsTranslator {
  translator_type?: string;
  gemini_model?: string;
  openrouter_model?: string;
}

export interface UiSettings {
  general?: UiSettingsGeneral;
  discover?: UiSettingsDiscover;
  languages?: UiSettingsLanguages;
  subsync?: UiSettingsSubsync;
  translator?: UiSettingsTranslator;
}

export interface SessionUser {
  id: number;
  username: string | null;
  is_bootstrap?: boolean;
}

export interface SessionRole {
  id: number;
  slug: string;
  name: string;
  builtin: boolean;
}

export interface SessionAuth {
  type: "form" | "basic" | null;
  password_min_length?: number;
}

export interface SessionInfo {
  authenticated: true;
  user: SessionUser;
  role: SessionRole;
  permissions: Permission[];
  auth: SessionAuth;
  ui: UiSettings;
  version: string;
  instance_name: string;
}

export interface UnauthenticatedSessionInfo {
  authenticated: false;
  authType: "form" | "basic" | null;
}

export type InjectedSession = SessionInfo | UnauthenticatedSessionInfo;

export function isAuthenticatedSession(value: unknown): value is SessionInfo {
  if (typeof value !== "object" || value === null) return false;
  const candidate = value as Partial<SessionInfo>;
  return (
    candidate.authenticated === true &&
    Array.isArray(candidate.permissions) &&
    typeof candidate.role === "object" &&
    candidate.role !== null
  );
}

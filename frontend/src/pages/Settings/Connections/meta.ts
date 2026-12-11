import {
  faFilm,
  faPlay,
  faTrophy,
  IconDefinition,
} from "@fortawesome/free-solid-svg-icons";
import type {
  ArrInstance,
  ArrInstanceCreate,
  ArrKind,
  ArrMediaDefaults,
  ArrSubtitleSettings,
} from "@/apis/raw/arrInstances";
import { Environment } from "@/utilities/env";

interface ArrKindMeta {
  label: string;
  media: string;
  profileMedia: string;
  listLabel: string;
  icon: IconDefinition;
  defaultPort: number;
}

export const ARR_META: Record<ArrKind, ArrKindMeta> = {
  sonarr: {
    label: "Sonarr",
    media: "series",
    profileMedia: "series",
    listLabel: "Series",
    icon: faPlay,
    defaultPort: 8989,
  },
  radarr: {
    label: "Radarr",
    media: "movies",
    profileMedia: "movies",
    listLabel: "Movies",
    icon: faFilm,
    defaultPort: 7878,
  },
  sportarr: {
    label: "Sportarr",
    media: "sports",
    profileMedia: "leagues",
    listLabel: "Sports",
    icon: faTrophy,
    defaultPort: 1867,
  },
};

export function buildHostUrl(instance: ArrInstance) {
  const protocol = instance.ssl ? "https" : "http";
  const base =
    instance.base_url && instance.base_url !== "/" ? instance.base_url : "";
  return `${protocol}://${instance.ip || "127.0.0.1"}:${instance.port}${base}`;
}

export function normalizeBaseUrl(value: string) {
  const source = value.trim();
  let start = 0;
  while (start < source.length && source[start] === "/") {
    start += 1;
  }
  let end = source.length;
  while (end > start && source[end - 1] === "/") {
    end -= 1;
  }
  const trimmed = source.slice(start, end);
  return trimmed ? `/${trimmed}` : "";
}

export function stripLeadingSlash(value: string) {
  return value.replace(/^\/+/, "");
}

// Returns the per-instance webhook URL to display and copy. Uses the full
// origin plus the configured Bazarr base URL so subpath deployments work.
export function buildWebhookUrl(
  instance: Pick<ArrInstance, "kind" | "stable_key">,
  origin = window.location.origin,
  baseUrl = Environment.baseUrl,
): string | null {
  return `${origin}${baseUrl}/api/webhooks/${instance.kind}/${instance.stable_key}`;
}

// Builds the body for an arr instance create request. Omits is_default when
// the switch is off so the backend can auto-promote the first enabled instance.
export function buildArrInstanceCreateBody(
  kind: ArrKind,
  fields: {
    name: string;
    ip: string;
    port: number;
    base_url: string;
    ssl: boolean;
    verify_ssl: boolean;
    http_timeout: number;
    enabled: boolean;
    isDefault: boolean;
    apiKey?: string;
    subtitleSettings?: ArrSubtitleSettings;
    mediaDefaults?: ArrMediaDefaults;
  },
): ArrInstanceCreate {
  const body: ArrInstanceCreate = {
    kind,
    name: fields.name,
    ip: fields.ip,
    port: fields.port,
    base_url: fields.base_url,
    ssl: fields.ssl,
    verify_ssl: fields.verify_ssl,
    http_timeout: fields.http_timeout,
    enabled: fields.enabled,
  };
  if (fields.isDefault) {
    body.is_default = true;
  }
  if (fields.apiKey) {
    body.api_key = fields.apiKey;
  }
  // Only sent when at least one override is set; an empty block is omitted so a
  // new instance starts out fully inheriting the global settings.
  if (
    fields.subtitleSettings &&
    Object.keys(fields.subtitleSettings).length > 0
  ) {
    body.subtitle_settings = fields.subtitleSettings;
  }
  // Same rule for the default language profile: an empty block is omitted so a
  // new instance starts out inheriting the global default.
  if (fields.mediaDefaults && Object.keys(fields.mediaDefaults).length > 0) {
    body.media_defaults = fields.mediaDefaults;
  }
  return body;
}

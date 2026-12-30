interface TimeFormat {
  unit: string;
  divisor: number;
}

export const divisorDay = 24 * 60 * 60;
export const divisorHour = 60 * 60;
export const divisorMinute = 60;
export const divisorSecond = 1;

export const formatTime = (
  timeInSeconds: number,
  formats: TimeFormat[],
): string => {
  return formats.reduce(
    (
      { formattedTime, remainingSeconds },
      { unit, divisor }: TimeFormat,
      index: number,
    ) => {
      const timeValue = Math.floor(remainingSeconds / divisor);

      const seconds = remainingSeconds % divisor;

      const time =
        formattedTime +
        (index === 0
          ? `${timeValue}${unit} `
          : `${timeValue.toString().padStart(2, "0")}${index < formats.length - 1 ? ":" : ""}`);

      return {
        formattedTime: time,
        remainingSeconds: seconds,
      };
    },
    { formattedTime: "", remainingSeconds: timeInSeconds },
  ).formattedTime;
};

// ---------------------------------------------------------------------------
// Intl.DurationFormat shared duration formatting
// ---------------------------------------------------------------------------

type DurationInput = {
  hours?: number;
  minutes?: number;
  seconds?: number;
  milliseconds?: number;
};

type DurationFormatOptions = {
  style?: "long" | "short" | "narrow" | "digital";
  seconds?: "long" | "short" | "narrow" | "numeric" | "2-digit";
  secondsDisplay?: "auto" | "always";
  milliseconds?: "long" | "short" | "narrow" | "numeric";
  millisecondsDisplay?: "auto" | "always";
  fractionalDigits?: number;
};

type DurationFormatInstance = {
  format: (duration: DurationInput) => string;
};

type DurationFormatConstructor = new (
  locales?: string | string[],
  options?: DurationFormatOptions,
) => DurationFormatInstance;

type IntlWithDurationFormat = typeof Intl & {
  DurationFormat?: DurationFormatConstructor;
};

const durationFormatCache = new Map<string, DurationFormatInstance>();

function getDurationFormatter(
  key: string,
  options: DurationFormatOptions,
  locale?: string,
): DurationFormatInstance | null {
  const Ctor = (Intl as IntlWithDurationFormat).DurationFormat;
  if (typeof Ctor !== "function") {
    return null;
  }
  const cacheKey = `${locale ?? ""}:${key}`;
  let formatter = durationFormatCache.get(cacheKey);
  if (!formatter) {
    formatter = new Ctor(locale, options);
    durationFormatCache.set(cacheKey, formatter);
  }
  return formatter;
}

export interface FormatDurationOptions {
  /** Returned for null, undefined, non-finite, or negative inputs. Defaults to "". */
  empty?: string;
  /** Returned when 0 <= durationMs < 1 (for example, "<1ms"). */
  subMillisecondLabel?: string;
  /**
   * Controls precision under 60 seconds:
   * - "none": whole seconds (0s, 45s, 59.6s -> 1m)
   * - "under10": ms under 1s, 1 decimal under 10s, whole seconds 10s to 59s
   * - "always": ms under 1s, 1 decimal under 60s
   */
  subMinuteMode?: "none" | "under10" | "always";
  /** Optional BCP 47 locale override. */
  locale?: string;
}

/**
 * Formats an elapsed duration in milliseconds using native Intl.DurationFormat
 * when available, rounding before unit decomposition so 119.6s becomes 2m
 * instead of 1m 60s.
 */
export function formatDurationMs(
  durationMs: number | null | undefined,
  options: FormatDurationOptions = {},
): string {
  const {
    empty = "",
    subMillisecondLabel,
    subMinuteMode = "none",
    locale,
  } = options;

  if (
    durationMs === null ||
    durationMs === undefined ||
    !Number.isFinite(durationMs) ||
    durationMs < 0
  ) {
    return empty;
  }

  let effectiveMs = durationMs;

  if (subMinuteMode !== "none" && effectiveMs < 1000) {
    if (subMillisecondLabel !== undefined && effectiveMs < 1) {
      return subMillisecondLabel;
    }
    const roundedMs = Math.round(effectiveMs);
    if (roundedMs < 1000) {
      const formatter = getDurationFormatter(
        "ms",
        { style: "narrow", millisecondsDisplay: "always" },
        locale,
      );
      return formatter
        ? formatter.format({ milliseconds: roundedMs })
        : `${roundedMs}ms`;
    }
    effectiveMs = roundedMs;
  }

  if (
    subMinuteMode === "always" ||
    (subMinuteMode === "under10" && effectiveMs < 10_000)
  ) {
    const tenths = Math.round(effectiveMs / 100);
    const shouldStayDecimal =
      subMinuteMode === "always" ? tenths < 600 : tenths < 100;
    if (shouldStayDecimal) {
      const secs = Math.floor(tenths / 10);
      const msPart = (tenths % 10) * 100;
      const formatter = getDurationFormatter(
        "sec-frac",
        {
          style: "narrow",
          seconds: "narrow",
          milliseconds: "numeric",
          fractionalDigits: 1,
        },
        locale,
      );
      return formatter
        ? formatter.format({ seconds: secs, milliseconds: msPart })
        : `${(tenths / 10).toFixed(1)}s`;
    }
    effectiveMs = tenths * 100;
  }

  const totalSeconds = Math.round(effectiveMs / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;

  if (hours === 0 && minutes === 0) {
    const formatter = getDurationFormatter(
      "sec",
      { style: "narrow", secondsDisplay: "always" },
      locale,
    );
    return formatter ? formatter.format({ seconds }) : `${seconds}s`;
  }

  const formatter = getDurationFormatter("hms", { style: "narrow" }, locale);
  if (formatter) {
    return formatter.format({ hours, minutes, seconds });
  }

  const parts: string[] = [];
  if (hours > 0) parts.push(`${hours}h`);
  if (minutes > 0) parts.push(`${minutes}m`);
  if (seconds > 0) parts.push(`${seconds}s`);
  return parts.join(" ");
}

/**
 * Formats an elapsed duration in seconds using whole-second precision and
 * rollover-safe decomposition.
 */
export function formatDurationSeconds(
  seconds: number | null | undefined,
  options: Omit<FormatDurationOptions, "subMinuteMode"> = {},
): string {
  if (
    seconds === null ||
    seconds === undefined ||
    !Number.isFinite(seconds) ||
    seconds < 0
  ) {
    return options.empty ?? "";
  }
  return formatDurationMs(seconds * 1000, {
    ...options,
    subMinuteMode: "none",
  });
}

// ---------------------------------------------------------------------------
// Feature-detected Temporal.Instant ISO timestamp comparison
// ---------------------------------------------------------------------------

type TemporalInstantNamespace = {
  from: (value: string) => unknown;
  compare: (one: unknown, two: unknown) => number;
};

type GlobalWithTemporal = typeof globalThis & {
  Temporal?: {
    Instant?: TemporalInstantNamespace;
  };
};

const TZ_DESIGNATOR_RE = /(?:Z|[+-]\d{2}:?\d{2})$/i;
const ISO_PARTS_RE =
  /^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$/i;

function parseHighPrecisionFallback(
  iso: string,
): { epochMs: number; subMsNs: number } | null {
  const match = ISO_PARTS_RE.exec(iso.trim());
  if (!match) return null;

  const base = match[1].replace(" ", "T");
  const frac = match[2] ?? "";
  const tz = match[3] ?? "Z";
  const msDigits = frac.slice(0, 3).padEnd(3, "0");
  const subMsDigits = frac.slice(3, 9).padEnd(6, "0");
  const epochMs = Date.parse(`${base}.${msDigits}${tz}`);
  if (Number.isNaN(epochMs)) return null;

  return { epochMs, subMsNs: Number(subMsDigits) };
}

/**
 * Compares two ISO-8601 timestamps chronologically (ascending: negative when
 * a < b, positive when a > b, 0 when equal). Uses Temporal.Instant.compare when
 * available and falls back to nanosecond-preserving epoch comparison for
 * browsers without Temporal (including Safari). Handles both offset-bearing
 * instants and naive ISO timestamps emitted by the backend.
 */
export function compareIsoTimestamps(a: string, b: string): number {
  const trimmedA = a.trim();
  const trimmedB = b.trim();
  if (trimmedA === trimmedB) return 0;

  const hasTzA = TZ_DESIGNATOR_RE.test(trimmedA);
  const hasTzB = TZ_DESIGNATOR_RE.test(trimmedB);
  const normalizedA = !hasTzA && !hasTzB ? `${trimmedA}Z` : trimmedA;
  const normalizedB = !hasTzA && !hasTzB ? `${trimmedB}Z` : trimmedB;

  const instantNs = (globalThis as GlobalWithTemporal).Temporal?.Instant;
  if (
    typeof instantNs?.from === "function" &&
    typeof instantNs?.compare === "function"
  ) {
    try {
      return instantNs.compare(
        instantNs.from(normalizedA),
        instantNs.from(normalizedB),
      );
    } catch {
      // Fall through to non-Temporal parsing for non-strict ISO strings.
    }
  }

  const parsedA = parseHighPrecisionFallback(normalizedA);
  const parsedB = parseHighPrecisionFallback(normalizedB);
  if (parsedA && parsedB) {
    if (parsedA.epochMs !== parsedB.epochMs) {
      return parsedA.epochMs < parsedB.epochMs ? -1 : 1;
    }
    if (parsedA.subMsNs !== parsedB.subMsNs) {
      return parsedA.subMsNs < parsedB.subMsNs ? -1 : 1;
    }
    return 0;
  }

  const msA = Date.parse(normalizedA);
  const msB = Date.parse(normalizedB);
  if (!Number.isNaN(msA) && !Number.isNaN(msB) && msA !== msB) {
    return msA < msB ? -1 : 1;
  }

  return trimmedA < trimmedB ? -1 : 1;
}

export interface TimestampedHistoryRow {
  timestamp_iso?: string | null;
  history_id?: number | null;
}

/**
 * Returns a new array of history rows ordered newest first, breaking identical
 * timestamps by descending history_id.
 */
export function sortHistoryNewestFirst<T extends TimestampedHistoryRow>(
  history: readonly T[] | undefined,
): T[] {
  return (history ?? []).toSorted((a, b) => {
    if (a.timestamp_iso && b.timestamp_iso) {
      const cmp = compareIsoTimestamps(b.timestamp_iso, a.timestamp_iso);
      if (cmp !== 0) return cmp;
    }
    return (b.history_id ?? 0) - (a.history_id ?? 0);
  });
}

// ---------------------------------------------------------------------------
// Intl.RelativeTimeFormat helper
// ---------------------------------------------------------------------------

const RELATIVE_UNITS: ReadonlyArray<{
  unit: Intl.RelativeTimeFormatUnit;
  seconds: number;
}> = [
  { unit: "year", seconds: 31_536_000 },
  { unit: "month", seconds: 2_592_000 },
  { unit: "week", seconds: 604_800 },
  { unit: "day", seconds: 86_400 },
  { unit: "hour", seconds: 3_600 },
  { unit: "minute", seconds: 60 },
  { unit: "second", seconds: 1 },
];

const relativeFormatterCache = new Map<string, Intl.RelativeTimeFormat>();

function getRelativeFormatter(locale?: string): Intl.RelativeTimeFormat {
  const key = locale ?? "";
  let formatter = relativeFormatterCache.get(key);
  if (!formatter) {
    formatter = new Intl.RelativeTimeFormat(locale, { numeric: "auto" });
    relativeFormatterCache.set(key, formatter);
  }
  return formatter;
}

/**
 * Formats a timestamp relative to `nowMs` using native Intl.RelativeTimeFormat.
 */
export function formatRelativeTime(
  targetMs: number,
  nowMs: number = Date.now(),
  locale?: string,
): string {
  if (!Number.isFinite(targetMs) || !Number.isFinite(nowMs)) {
    return "";
  }
  const diffSeconds = Math.round((targetMs - nowMs) / 1000);
  const absSeconds = Math.abs(diffSeconds);
  const formatter = getRelativeFormatter(locale);

  for (const { unit, seconds } of RELATIVE_UNITS) {
    if (absSeconds >= seconds || unit === "second") {
      return formatter.format(Math.trunc(diffSeconds / seconds), unit);
    }
  }
  return formatter.format(0, "second");
}

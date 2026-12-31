import { formatDurationMs as formatSharedDurationMs } from "@/utilities/time";
/**
 * Linear-interpolation percentile over an unsorted sample.
 *
 * Returns null for an empty sample so callers render a dash rather than a
 * misleading zero. Non-finite entries are dropped: the upstream durations come
 * from a JSON job log where a missing field reads back as null/NaN, and a
 * single one of those would otherwise poison every percentile.
 */
export function percentile(values: number[], p: number): number | null {
  const sorted = values.filter((v) => Number.isFinite(v)).sort((a, b) => a - b);
  if (sorted.length === 0) return null;

  const rank = (p / 100) * (sorted.length - 1);
  const lower = Math.floor(rank);
  const upper = Math.ceil(rank);
  if (lower === upper) return sorted[lower];

  return sorted[lower] + (sorted[upper] - sorted[lower]) * (rank - lower);
}

/**
 * Human-readable duration.
 *
 * null means "not recorded" and renders as a dash; 0 is a real measurement and
 * renders as 0ms, so a missing value is never mistaken for an instant one.
 */
export function formatDurationMs(ms: number | null | undefined): string {
  return formatSharedDurationMs(ms, {
    empty: "-",
    subMinuteMode: "always",
  });
}

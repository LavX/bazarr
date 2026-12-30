import { afterEach, describe, expect, it, vi } from "vitest";
import {
  compareIsoTimestamps,
  divisorDay,
  divisorHour,
  divisorMinute,
  divisorSecond,
  formatDurationMs,
  formatDurationSeconds,
  formatRelativeTime,
  formatTime,
  sortHistoryNewestFirst,
} from "./time";

describe("formatTime", () => {
  it("should format day hour minute and second", () => {
    const uptimeInSeconds = 3661;

    const formattedTime = formatTime(uptimeInSeconds, [
      { unit: "d", divisor: divisorDay },
      { unit: "h", divisor: divisorHour },
      { unit: "m", divisor: divisorMinute },
      { unit: "s", divisor: divisorSecond },
    ]);

    expect(formattedTime).toBe("0d 01:01:01");
  });

  it("should format multiple digits of days", () => {
    const uptimeInSeconds = 50203661;

    const formattedTime = formatTime(uptimeInSeconds, [
      { unit: "d", divisor: divisorDay },
      { unit: "h", divisor: divisorHour },
      { unit: "m", divisor: divisorMinute },
      { unit: "s", divisor: divisorSecond },
    ]);

    expect(formattedTime).toBe("581d 01:27:41");
  });

  it("should format time day hour minute", () => {
    const uptimeInSeconds = 3661;

    const formattedTime = formatTime(uptimeInSeconds, [
      { unit: "d", divisor: divisorDay },
      { unit: "h", divisor: divisorHour },
      { unit: "m", divisor: divisorMinute },
    ]);

    expect(formattedTime).toBe("0d 01:01");
  });

  it("should format zero uptime", () => {
    const uptimeInSeconds = 0;

    const formattedTime = formatTime(uptimeInSeconds, [
      { unit: "d", divisor: divisorDay },
      { unit: "h", divisor: divisorHour },
      { unit: "m", divisor: divisorMinute },
      { unit: "s", divisor: divisorSecond },
    ]);

    expect(formattedTime).toBe("0d 00:00:00");
  });
});

describe("formatDurationMs and formatDurationSeconds", () => {
  it("rolls over 119.6s to 2m instead of 1m 60s across all precision modes", () => {
    expect(formatDurationSeconds(119.6, { locale: "en" })).toBe("2m");
    expect(
      formatDurationMs(119_600, { subMinuteMode: "under10", locale: "en" }),
    ).toBe("2m");
    expect(
      formatDurationMs(119_600, { subMinuteMode: "always", locale: "en" }),
    ).toBe("2m");
  });

  it("handles sub-second and boundary rollovers cleanly", () => {
    expect(
      formatDurationMs(999.6, { subMinuteMode: "always", locale: "en" }),
    ).toBe("1.0s");
    expect(
      formatDurationMs(9_960, { subMinuteMode: "under10", locale: "en" }),
    ).toBe("10s");
    expect(
      formatDurationMs(59_960, { subMinuteMode: "always", locale: "en" }),
    ).toBe("1m");
    expect(formatDurationSeconds(59.6, { locale: "en" })).toBe("1m");
    expect(formatDurationSeconds(3599.6, { locale: "en" })).toBe("1h");
  });

  it("returns empty placeholder for null, undefined, negative, or non-finite values", () => {
    expect(formatDurationMs(null)).toBe("");
    expect(formatDurationMs(undefined, { empty: "-" })).toBe("-");
    expect(formatDurationMs(-10, { empty: "-" })).toBe("-");
    expect(formatDurationSeconds(Number.NaN)).toBe("");
    expect(formatDurationSeconds(Number.POSITIVE_INFINITY)).toBe("");
  });
});

describe("compareIsoTimestamps and sortHistoryNewestFirst", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("orders mixed timezone offsets chronologically without Temporal", () => {
    vi.stubGlobal("Temporal", undefined);
    // 12:00+02:00 is 10:00Z, which is earlier than 10:00:00.5Z
    expect(
      compareIsoTimestamps(
        "2026-05-01T12:00:00+02:00",
        "2026-05-01T10:00:00.5Z",
      ),
    ).toBeLessThan(0);
    // Equivalent instants across offsets compare equal
    expect(
      compareIsoTimestamps("2026-05-01T12:00:00+02:00", "2026-05-01T10:00:00Z"),
    ).toBe(0);
  });

  it("orders mixed fractional digit precision accurately without Temporal", () => {
    vi.stubGlobal("Temporal", undefined);
    expect(
      compareIsoTimestamps(
        "2026-05-01T10:00:00.5Z",
        "2026-05-01T10:00:00.123456Z",
      ),
    ).toBeGreaterThan(0);
    expect(
      compareIsoTimestamps(
        "2026-05-01T10:00:00.123456Z",
        "2026-05-01T10:00:00.123457Z",
      ),
    ).toBeLessThan(0);
    expect(
      compareIsoTimestamps(
        "2024-01-01T00:00:00.123456",
        "2024-01-01T00:00:00.123457",
      ),
    ).toBeLessThan(0);
  });

  it("delegates to Temporal.Instant.compare when available", () => {
    const from = vi.fn((iso: string) => ({ iso }));
    const compare = vi.fn(() => -1);
    vi.stubGlobal("Temporal", { Instant: { from, compare } });

    expect(
      compareIsoTimestamps("2026-05-01T10:00:00.1Z", "2026-05-01T10:00:00.2Z"),
    ).toBe(-1);
    expect(from).toHaveBeenCalledTimes(2);
    expect(compare).toHaveBeenCalledTimes(1);
  });

  it("sorts history newest-first without mutating input and breaks ties by history_id", () => {
    vi.stubGlobal("Temporal", undefined);
    const input = [
      { history_id: 10, timestamp_iso: "2026-05-01T12:00:00+02:00" },
      { history_id: 5, timestamp_iso: "2026-05-01T10:00:00.5Z" },
      { history_id: 12, timestamp_iso: "2026-05-01T10:00:00Z" },
    ];
    const snapshot = [...input];
    const ordered = sortHistoryNewestFirst(input);

    expect(input).toEqual(snapshot);
    expect(ordered.map((r) => r.history_id)).toEqual([5, 12, 10]);
  });
});

describe("formatRelativeTime", () => {
  it("formats elapsed times with Intl.RelativeTimeFormat", () => {
    const now = Date.UTC(2026, 4, 1, 12, 0, 0);
    expect(formatRelativeTime(now - 30_000, now, "en")).toBe("30 seconds ago");
    expect(formatRelativeTime(now - 120_000, now, "en")).toBe("2 minutes ago");
    expect(formatRelativeTime(now - 7_200_000, now, "en")).toBe("2 hours ago");
  });
});

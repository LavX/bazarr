import { describe, expect, it } from "vitest";
import { formatDurationMs, percentile } from "@/pages/Statistics/utils";

describe("percentile", () => {
  it("returns null for an empty sample", () => {
    expect(percentile([], 50)).toBeNull();
  });

  it("returns the single value for a one-element sample", () => {
    expect(percentile([42], 95)).toBe(42);
  });

  it("returns the median of an odd-length sample regardless of input order", () => {
    expect(percentile([30, 10, 20], 50)).toBe(20);
  });

  it("interpolates between neighbours for a fractional rank", () => {
    // p50 of [10,20,30,40] sits at rank 1.5, halfway between 20 and 30.
    expect(percentile([10, 20, 30, 40], 50)).toBe(25);
  });

  it("returns the maximum at p100", () => {
    expect(percentile([5, 1, 9], 100)).toBe(9);
  });

  it("ignores non-finite samples rather than poisoning the result", () => {
    expect(percentile([10, Number.NaN, 20], 50)).toBe(15);
  });
});

describe("formatDurationMs", () => {
  it("renders a dash when no duration was recorded", () => {
    expect(formatDurationMs(null)).toBe("-");
  });

  it("renders sub-second durations in milliseconds", () => {
    expect(formatDurationMs(450)).toBe("450ms");
  });

  it("renders seconds with one decimal", () => {
    expect(formatDurationMs(2000)).toBe("2.0s");
  });

  it("renders durations over a minute as minutes and seconds with clean rollover", () => {
    expect(formatDurationMs(95_000)).toBe("1m 35s");
    expect(formatDurationMs(119_600)).toBe("2m");
  });

  it("treats zero as a real measurement, not a missing one", () => {
    expect(formatDurationMs(0)).toBe("0ms");
  });
});

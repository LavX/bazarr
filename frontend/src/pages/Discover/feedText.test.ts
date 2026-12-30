import { afterEach, describe, expect, it, vi } from "vitest";
import { readableFeedDate } from "./feedText";

describe("readableFeedDate", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders a feed day in the reader's own date words", () => {
    const formatted = readableFeedDate("2026-09-09");
    expect(formatted).not.toBe("2026-09-09");
    expect(formatted).toContain("2026");
  });

  it("returns a non-day value untouched instead of inventing a date", () => {
    expect(readableFeedDate("not-a-date")).toBe("not-a-date");
    expect(readableFeedDate("2026-13-45")).toBe("2026-13-45");
    expect(readableFeedDate("2026-02-30")).toBe("2026-02-30");
  });

  it("uses Temporal.PlainDate when available and falls back safely on invalid dates", () => {
    const toLocaleString = vi.fn(() => "Sep 9, 2026");
    const from = vi.fn((value: string) => {
      if (value === "2026-02-30") {
        throw new RangeError("Invalid date");
      }
      return { toLocaleString };
    });

    vi.stubGlobal("Temporal", { PlainDate: { from } });

    expect(readableFeedDate("2026-09-09")).toBe("Sep 9, 2026");
    expect(from).toHaveBeenCalledWith("2026-09-09");
    expect(toLocaleString).toHaveBeenCalledWith(undefined, {
      dateStyle: "medium",
    });
    expect(readableFeedDate("2026-02-30")).toBe("2026-02-30");
  });

  it("falls back cleanly to local Date parsing when Temporal is absent", () => {
    vi.stubGlobal("Temporal", undefined);
    const formatted = readableFeedDate("2026-09-09");
    expect(formatted).toContain("2026");
    expect(readableFeedDate("2026-02-30")).toBe("2026-02-30");
  });
});

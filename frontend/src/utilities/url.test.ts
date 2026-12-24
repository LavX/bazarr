import { describe, expect, it } from "vitest";
import { safeHttpUrl } from "./url";

describe("safeHttpUrl", () => {
  it("accepts clean http and https URLs", () => {
    expect(safeHttpUrl("https://example.test/docs?a=1#top")).toBe(
      "https://example.test/docs?a=1#top",
    );
    expect(safeHttpUrl("http://example.test:8080/guide")).toBe(
      "http://example.test:8080/guide",
    );
  });

  it("rejects non-http schemes, credentials, whitespace, control chars, and malformed URLs", () => {
    expect(safeHttpUrl("javascript:alert(1)")).toBeNull();
    expect(safeHttpUrl("data:text/html,<script>alert(1)</script>")).toBeNull();
    expect(safeHttpUrl("file:///etc/passwd")).toBeNull();
    expect(safeHttpUrl("mailto:user@example.test")).toBeNull();
    expect(safeHttpUrl("ftp://example.test/file")).toBeNull();
    expect(safeHttpUrl("https://user:pass@example.test/docs")).toBeNull();
    expect(safeHttpUrl("https://@example.test/docs")).toBeNull();
    expect(safeHttpUrl("  https://example.test/docs  ")).toBeNull();
    expect(safeHttpUrl("https://example.test/bad\nline")).toBeNull();
    expect(safeHttpUrl("https://[::1")).toBeNull();
    expect(safeHttpUrl("not a url")).toBeNull();
    expect(safeHttpUrl("")).toBeNull();
    expect(safeHttpUrl(null)).toBeNull();
    expect(safeHttpUrl(undefined)).toBeNull();
    expect(safeHttpUrl(`https://example.test/${"a".repeat(2050)}`)).toBeNull();
  });
});

import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

describe("frontend/index.html head hygiene", () => {
  const html = fs.readFileSync(
    path.resolve(import.meta.dirname, "../index.html"),
    "utf-8",
  );

  it("places meta charset before base and title", () => {
    const charsetIdx = html.indexOf('<meta charset="utf-8"');
    const baseIdx = html.indexOf("<base ");
    const titleIdx = html.indexOf("<title>");

    expect(charsetIdx).toBeGreaterThan(-1);
    expect(baseIdx).toBeGreaterThan(charsetIdx);
    expect(titleIdx).toBeGreaterThan(baseIdx);
  });

  it("does not include deprecated mask-icon link", () => {
    expect(html).not.toContain('rel="mask-icon"');
  });

  it("allows user zooming in viewport meta tag", () => {
    expect(html).toContain(
      '<meta name="viewport" content="width=device-width, initial-scale=1" />',
    );
    expect(html).not.toContain("minimum-scale=");
    expect(html).not.toContain("maximum-scale=");
  });
});

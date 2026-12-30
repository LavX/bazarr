import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const assetsDir = import.meta.dirname;
const srcDir = path.resolve(assetsDir, "..");
const frontendDir = path.resolve(srcDir, "..");

function collectScssFiles(dir: string): string[] {
  const results: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...collectScssFiles(fullPath));
    } else if (entry.name.endsWith(".scss")) {
      results.push(fullPath);
    }
  }
  return results;
}

describe("CSS architecture and typography hygiene", () => {
  it("injects zero-output _tokens.scss instead of _bazarr.scss in vite.config.ts", () => {
    const viteConfig = fs.readFileSync(
      path.join(frontendDir, "vite.config.ts"),
      "utf-8",
    );
    expect(viteConfig).toContain('src/assets/_tokens"');
    expect(viteConfig).not.toContain('src/assets/_bazarr"');
  });

  it("keeps _tokens.scss free of CSS rules so additionalData emits zero bytes", () => {
    const tokens = fs.readFileSync(
      path.join(assetsDir, "_tokens.scss"),
      "utf-8",
    );
    expect(tokens).not.toContain("{");
    expect(tokens).not.toContain("}");
    expect(tokens).toContain("$color-brand-0:");
    expect(tokens).toContain("$header-height:");
  });

  it("imports _bazarr.scss once in ThemeProvider and keeps it free of :global wrappers", () => {
    const themeProvider = fs.readFileSync(
      path.join(srcDir, "App/ThemeProvider.tsx"),
      "utf-8",
    );
    const bazarrScss = fs.readFileSync(
      path.join(assetsDir, "_bazarr.scss"),
      "utf-8",
    );

    expect(themeProvider).toContain('import "@/assets/_bazarr.scss";');
    expect(bazarrScss).not.toContain(":global");
    expect(bazarrScss).toContain("font-size-adjust: from-font;");
    expect(bazarrScss).toContain("text-wrap: balance;");
  });

  it("avoids raw px font-size declarations across SCSS stylesheets", () => {
    const rawPxFontSize = /font-size\s*:\s*\d+(?:\.\d+)?px\b/;
    const offenders: string[] = [];

    for (const file of collectScssFiles(srcDir)) {
      const content = fs.readFileSync(file, "utf-8");
      if (rawPxFontSize.test(content)) {
        offenders.push(path.relative(frontendDir, file));
      }
    }

    expect(offenders).toEqual([]);
  });
});

import { config as faConfig } from "@fortawesome/fontawesome-svg-core";
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it, vi } from "vitest";
import { smiParser } from "@/pages/SubtitleEditor/parsers/smi";
import {
  createSamiParserHtml,
  installTrustedTypesPolicy,
  SAMI_PARSER_POLICY_NAME,
  validateTrustedHtml,
  validateTrustedScriptUrl,
} from "./trustedTypes";

describe("trustedTypes policy validators", () => {
  it("allows empty string and Mantine color-scheme transition reset CSS", () => {
    expect(validateTrustedHtml("")).toBe("");
    expect(
      validateTrustedHtml(
        "*, *::before, *::after {transition: none !important;}",
      ),
    ).toBe("*, *::before, *::after {transition: none !important;}");
  });

  it("allows WaveSurfer shadow DOM static style template including child combinators", () => {
    const template = `
      <style>
        :host {
          user-select: none;
          min-width: 1px;
        }
        :host .canvases {
          min-height: 128px;
          pointer-events: none;
        }
        :host .canvases > div {
          position: relative;
        }
        :host .progress > div {
          position: relative;
        }
      </style>

      <div class="scroll" part="scroll">
        <div class="wrapper" part="wrapper">
          <div class="canvases" part="canvases"></div>
          <div class="progress" part="progress"></div>
          <div class="cursor" part="cursor"></div>
        </div>
      </div>
    `;
    expect(validateTrustedHtml(template)).toBe(template);
  });

  it("rejects untrusted HTML and XSS payloads", () => {
    expect(() => validateTrustedHtml('<img src=x onerror="alert(1)">')).toThrow(
      TypeError,
    );
    expect(() => validateTrustedHtml("<script>alert(1)</script>")).toThrow(
      TypeError,
    );
    expect(() => validateTrustedHtml("<i>untrusted cue</i>")).toThrow(
      TypeError,
    );
    expect(() =>
      validateTrustedHtml(`
        <style>
          :host { min-width: 1px; }
        </style><img src=x onerror="alert(1)"><style>
        </style>
        <div class="scroll" part="scroll">
          <div class="wrapper" part="wrapper">
            <div class="canvases" part="canvases"></div>
            <div class="progress" part="progress"></div>
            <div class="cursor" part="cursor"></div>
          </div>
        </div>
      `),
    ).toThrow(TypeError);
    expect(() =>
      validateTrustedHtml(`
        <style>
          :host { background: url(javascript:alert(1)); }
        </style>
        <div class="scroll" part="scroll">
          <div class="wrapper" part="wrapper">
            <div class="canvases" part="canvases"></div>
            <div class="progress" part="progress"></div>
            <div class="cursor" part="cursor"></div>
          </div>
        </div>
      `),
    ).toThrow(TypeError);
  });

  it("allows same-origin and same-origin blob script URLs and rejects cross-origin URLs", () => {
    const origin = "https://bazarr.local";
    expect(validateTrustedScriptUrl("/assets/chunk.js", origin)).toBe(
      "/assets/chunk.js",
    );
    expect(
      validateTrustedScriptUrl("https://bazarr.local/assets/app.js", origin),
    ).toBe("https://bazarr.local/assets/app.js");
    expect(
      validateTrustedScriptUrl(
        "blob:https://bazarr.local/12345678-1234-1234-1234-1234567890ab",
        origin,
      ),
    ).toBe("blob:https://bazarr.local/12345678-1234-1234-1234-1234567890ab");

    expect(() =>
      validateTrustedScriptUrl("https://evil.example/payload.js", origin),
    ).toThrow(TypeError);
    expect(() =>
      validateTrustedScriptUrl("javascript:alert(1)", origin),
    ).toThrow(TypeError);
    expect(() =>
      validateTrustedScriptUrl(
        "blob:https://evil.example/12345678-1234-1234-1234-1234567890ab",
        origin,
      ),
    ).toThrow(TypeError);
  });

  it("registers the default policy and disables FontAwesome autoAddCss", () => {
    const createPolicy = vi.fn().mockReturnValue({});
    const prev = window.trustedTypes;
    const prevAutoAddCss = faConfig.autoAddCss;
    faConfig.autoAddCss = true;
    window.trustedTypes = {
      defaultPolicy: null,
      createPolicy,
    };
    try {
      installTrustedTypesPolicy();
      expect(faConfig.autoAddCss).toBe(false);
      expect(createPolicy).toHaveBeenCalledTimes(1);
      expect(createPolicy.mock.calls[0][0]).toBe("default");
      const rules = createPolicy.mock.calls[0][1];
      expect(() => rules.createScript("alert(1)")).toThrow(TypeError);
    } finally {
      faConfig.autoAddCss = prevAutoAddCss;
      window.trustedTypes = prev;
    }

    const domSource = fs.readFileSync(
      path.resolve(import.meta.dirname, "../dom.tsx"),
      "utf-8",
    );
    expect(domSource).toContain("@fortawesome/fontawesome-svg-core/styles.css");
    expect(domSource).toContain("autoAddCss = false");
  });

  it("parses SAMI subtitles through the scoped bazarr-sami-parser Trusted Types policy", () => {
    const policyCalls: string[] = [];
    const createPolicy = vi.fn(
      (name: string, rules: { createHTML?: (s: string) => string }) => {
        return {
          createHTML: (input: string) => {
            policyCalls.push(name);
            return rules.createHTML ? rules.createHTML(input) : input;
          },
        };
      },
    );
    const prev = window.trustedTypes;
    window.trustedTypes = {
      defaultPolicy: null,
      createPolicy,
    };
    try {
      expect(createSamiParserHtml("<p>test</p>")).toBe("<p>test</p>");
      const result = smiParser.parse(
        "<SAMI><HEAD><TITLE>Test &amp; Title</TITLE></HEAD><BODY>" +
          "<SYNC Start=1000><P>Hello<br>World &amp; Friends</P>" +
          "<SYNC Start=3000><P>&nbsp;</P>" +
          "</BODY></SAMI>",
      );
      expect(createPolicy).toHaveBeenCalledWith(
        SAMI_PARSER_POLICY_NAME,
        expect.objectContaining({ createHTML: expect.any(Function) }),
      );
      expect(
        policyCalls.every((name) => name === SAMI_PARSER_POLICY_NAME),
      ).toBe(true);
      expect(policyCalls.length).toBeGreaterThanOrEqual(2);
      expect(result.metadata.title).toBe("Test & Title");
      expect(result.cues).toHaveLength(1);
      expect(result.cues[0].text).toBe("Hello\nWorld & Friends");
    } finally {
      window.trustedTypes = prev;
    }
  });
});

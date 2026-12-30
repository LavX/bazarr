import { describe, expect, it, vi } from "vitest";
import {
  installTrustedTypesPolicy,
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

  it("registers the default policy when window.trustedTypes is available", () => {
    const createPolicy = vi.fn();
    const prev = window.trustedTypes;
    window.trustedTypes = {
      defaultPolicy: null,
      createPolicy,
    };
    try {
      installTrustedTypesPolicy();
      expect(createPolicy).toHaveBeenCalledTimes(1);
      expect(createPolicy.mock.calls[0][0]).toBe("default");
      const rules = createPolicy.mock.calls[0][1];
      expect(() => rules.createScript("alert(1)")).toThrow(TypeError);
    } finally {
      window.trustedTypes = prev;
    }
  });
});

import { afterEach, describe, expect, it, vi } from "vitest";
import { copyText } from "./clipboard";

describe("copyText", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("uses navigator.clipboard.writeText in a secure context", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("isSecureContext", true);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    await expect(copyText("secret-token")).resolves.toBe(true);
    expect(writeText).toHaveBeenCalledWith("secret-token");
  });

  it("falls back to execCommand copy over plain HTTP LAN contexts and restores focus", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("isSecureContext", false);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, "execCommand", {
      value: execCommand,
      configurable: true,
    });

    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.textContent = "Copy";
    document.body.appendChild(trigger);
    trigger.focus();
    expect(document.activeElement).toBe(trigger);

    try {
      await expect(copyText("lan-api-key")).resolves.toBe(true);
      expect(writeText).not.toHaveBeenCalled();
      expect(execCommand).toHaveBeenCalledWith("copy");
      expect(document.activeElement).toBe(trigger);
    } finally {
      document.body.removeChild(trigger);
    }
  });

  it("returns false for empty strings", async () => {
    await expect(copyText("")).resolves.toBe(false);
  });
});

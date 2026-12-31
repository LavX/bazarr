import { afterEach, describe, expect, it } from "vitest";
import { Environment, hydrateInjectedEnvironment } from "./env";

describe("non-inline JSON bootstrap environment", () => {
  const originalBazarr = window.Bazarr;

  afterEach(() => {
    window.Bazarr = originalBazarr;
    document.getElementById("bazarr-server-inject")?.remove();
  });

  it("parses window.Bazarr from the application/json script element", () => {
    delete (window as { Bazarr?: unknown }).Bazarr;
    const script = document.createElement("script");
    script.id = "bazarr-server-inject";
    script.type = "application/json";
    script.textContent = JSON.stringify({
      baseUrl: "/bazarr/",
      canUpdate: true,
      hasUpdate: false,
      apiKey: "secret-key",
    });
    document.body.appendChild(script);

    const env = hydrateInjectedEnvironment();
    expect(env?.baseUrl).toBe("/bazarr/");
    expect(Environment.baseUrl).toBe("/bazarr");
    expect(Environment.apiKey).toBe("secret-key");
    expect(Environment.canUpdate).toBe(true);
  });

  it("ignores unrendered template placeholders without throwing", () => {
    delete (window as { Bazarr?: unknown }).Bazarr;
    const script = document.createElement("script");
    script.id = "bazarr-server-inject";
    script.type = "application/json";
    script.textContent = "{{BAZARR_SERVER_INJECT | tojson | safe}}";
    document.body.appendChild(script);

    expect(hydrateInjectedEnvironment()).toBeUndefined();
    expect(Environment.baseUrl).toBe("");
  });
});

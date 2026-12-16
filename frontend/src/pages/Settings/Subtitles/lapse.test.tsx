/* eslint-disable camelcase */

import { notifications } from "@mantine/notifications";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { forgetPasswordConfirmation } from "@/modules/passwordConfirm";
import SettingsSubtitlesView from "@/pages/Settings/Subtitles";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

describe("Subtitles settings, LAPSE sync engine", () => {
  let saved: FormData | undefined;
  let tested: FormData | undefined;

  const mockSettings = (subsyncOverrides: Record<string, unknown> = {}) => {
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: { theme: "auto" },
          ocr: { tessdata_dir: "" },
          subsync: {
            use_subsync: true,
            concurrent_syncs: 1,
            enabled_engines: ["ffsubsync", "autosubsync", "alass"],
            lapse_url: "",
            lapse_path: "",
            output_mode: "overwrite",
            max_offset_seconds: 60,
            ...subsyncOverrides,
          },
        }),
      ),
    );
  };

  const mockStatus = (
    lapseAvailability?: System.Status["lapse_availability"],
  ) => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            cpu_cores: 4,
            lapse_availability: lapseAvailability,
          },
        }),
      ),
    );
  };

  beforeEach(() => {
    saved = undefined;
    tested = undefined;
    forgetPasswordConfirmation();
    vi.restoreAllMocks();
    mockSettings();
    mockStatus({
      available: false,
      mode: "unconfigured",
      target: "lapse",
      reason: "LAPSE executable not found (lapse is not in PATH)",
    });
    server.use(
      http.post("/api/system/settings", async ({ request }) => {
        saved = await request.formData();
        return new HttpResponse(null, { status: 204 });
      }),
      http.post("/api/system/lapse/test", async ({ request }) => {
        tested = await request.formData();
        return HttpResponse.json({
          data: { success: true, message: "Connected to LAPSE 2.5.1" },
        });
      }),
    );
  });

  it("hides LAPSE settings until LAPSE is selected as an engine and saves changes", async () => {
    const user = userEvent.setup();
    customRender(<SettingsSubtitlesView />);

    const enginesInput = await screen.findByLabelText(
      "Synchronization Engines",
    );

    expect(
      screen.getByRole("textbox", { name: "LAPSE URL", hidden: true }),
    ).not.toBeVisible();

    await user.click(enginesInput);
    await user.click(await screen.findByRole("option", { name: "LAPSE" }));

    const urlInput = screen.getByRole("textbox", { name: "LAPSE URL" });
    const pathInput = screen.getByRole("textbox", {
      name: "LAPSE Executable Path",
    });
    await waitFor(() => expect(urlInput).toBeVisible());
    expect(pathInput).toBeVisible();
    expect(
      screen.getByRole("link", { name: "Installing LAPSE for Bazarr" }),
    ).toHaveAttribute(
      "href",
      "https://github.com/Schwponaco-org/lapse/blob/main/docs/bazarr.md",
    );

    await user.type(urlInput, "http://lapse:8080");
    await user.type(pathInput, "/usr/local/bin/lapse");

    await user.click(
      await screen.findByRole("button", { name: /Save 3 pending changes/ }),
    );

    await waitFor(() => expect(saved).toBeDefined());
    expect(saved?.getAll("settings-subsync-enabled_engines")).toEqual([
      "ffsubsync",
      "autosubsync",
      "alass",
      "lapse",
    ]);
    expect(saved?.get("settings-subsync-lapse_url")).toBe("http://lapse:8080");
    expect(saved?.get("settings-subsync-lapse_path")).toBe(
      "/usr/local/bin/lapse",
    );
  });

  it("shows availability status and tests LAPSE with unsaved URL and path", async () => {
    const user = userEvent.setup();
    const showSpy = vi.spyOn(notifications, "show");

    mockSettings({
      enabled_engines: ["lapse", "ffsubsync"],
      lapse_url: "http://lapse:8080",
      lapse_path: "/usr/bin/lapse",
    });
    mockStatus({
      available: true,
      mode: "remote",
      target: "http://lapse:8080",
      reason: "",
    });

    customRender(<SettingsSubtitlesView />);

    expect(
      await screen.findByText("LAPSE service configured: http://lapse:8080"),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Test Connection" }));

    await waitFor(() => expect(tested).toBeDefined());
    expect(tested?.get("url")).toBe("http://lapse:8080");
    expect(tested?.get("path")).toBe("/usr/bin/lapse");
    expect(showSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Connection successful",
        message: "Connected to LAPSE 2.5.1",
      }),
    );
  });

  it("reports connection test failures and detected local executable", async () => {
    const user = userEvent.setup();
    const showSpy = vi.spyOn(notifications, "show");

    mockSettings({
      enabled_engines: ["lapse"],
      lapse_path: "/usr/local/bin/lapse",
    });
    mockStatus({
      available: true,
      mode: "local",
      target: "/usr/local/bin/lapse",
      reason: "",
    });
    server.use(
      http.post("/api/system/lapse/test", () =>
        HttpResponse.json({
          data: { success: false, message: "LAPSE executable not found" },
        }),
      ),
    );

    customRender(<SettingsSubtitlesView />);

    expect(
      await screen.findByText(
        "LAPSE executable detected: /usr/local/bin/lapse",
      ),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Test Connection" }));

    await waitFor(() =>
      expect(showSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Connection failed",
          message: "LAPSE executable not found",
        }),
      ),
    );
  });

  it("prompts for password confirmation before testing LAPSE or saving LAPSE path when auth is enabled", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          auth: { type: "form" },
          general: { theme: "auto" },
          ocr: { tessdata_dir: "" },
          subsync: {
            use_subsync: true,
            concurrent_syncs: 1,
            enabled_engines: ["lapse"],
            lapse_url: "http://lapse:8080",
            lapse_path: "",
            output_mode: "overwrite",
            max_offset_seconds: 60,
          },
        }),
      ),
    );

    customRender(<SettingsSubtitlesView />);

    await user.click(
      await screen.findByRole("button", { name: "Test Connection" }),
    );

    expect(
      await screen.findByText(/test the LAPSE connection/i),
    ).toBeInTheDocument();
    expect(tested).toBeUndefined();

    await user.click(screen.getByRole("button", { name: "Cancel" }));

    const pathInput = screen.getByRole("textbox", {
      name: "LAPSE Executable Path",
    });
    await user.type(pathInput, "/usr/local/bin/lapse");
    await user.click(
      await screen.findByRole("button", { name: /Save 1 pending change/ }),
    );

    expect(await screen.findByText(/save these settings/i)).toBeInTheDocument();
    expect(saved).toBeUndefined();
  });
});

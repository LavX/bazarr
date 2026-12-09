/* eslint-disable camelcase */

import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SettingsProvidersView from "@/pages/Settings/Providers";
import { customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";

const manifest = {
  schema_version: 1,
  provider_id: "officialhub",
  name: "Official Hub Provider",
  version: "1.0.0",
  source: {
    type: "github",
    repo: "LavX/bazarr-provider-catalog",
    ref: "main",
    commit: "a".repeat(40),
    trusted: true,
  },
};

const smokeManifest = {
  ...manifest,
  provider_id: "smokehub",
  name: "SmokeHub",
  description: "Deterministic Provider Hub smoke provider.",
  version: "0.2.0",
  config_schema: {
    type: "object",
    properties: {
      profile_name: {
        type: "string",
        title: "Profile name",
      },
      api_token: {
        type: "string",
        title: "API token",
        secret: true,
      },
    },
  },
  secret_fields: ["api_token"],
};

describe("Settings > Providers (Provider Hub)", () => {
  beforeEach(() => {
    server.use(
      http.get("/api/system/settings", () => {
        return HttpResponse.json({ general: {} });
      }),
      http.get("/api/provider-hub/catalog", () => {
        return HttpResponse.json({
          sources: [
            {
              id: "official",
              name: "Official",
              type: "github",
              url: "https://github.com/bazarr/provider-hub/blob/main/catalog.json",
              enabled: true,
              trusted: true,
              last_error: null,
            },
          ],
          entries: [
            {
              source: "Official",
              provider_id: "officialhub",
              name: "Official Hub Provider",
              version: "1.0.0",
              trusted: true,
              manifest,
            },
          ],
        });
      }),
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({
          data: [
            {
              provider_id: "officialhub",
              name: "Official Hub Provider",
              active_version: null,
              staged_version: "1.0.0",
              state: "staged",
              needs_restart: true,
              trusted: true,
              staged_path: "/config/provider_hub/staged/officialhub",
              staged_python_path:
                "/config/provider_hub/venvs/officialhub/bin/python",
              last_error: "Restart required before activation",
              manifest,
            },
          ],
        });
      }),
      http.get("/api/provider-hub/jobs", () => {
        return HttpResponse.json({ data: [] });
      }),
    );
  });

  it("surfaces the restart-required banner when a hub provider is staged", async () => {
    const restartRequest = vi.fn();
    sessionStorage.clear();
    server.use(
      http.post("/api/system", ({ request }) => {
        const url = new URL(request.url);
        if (url.searchParams.get("action") === "restart") {
          restartRequest();
        }
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<SettingsProvidersView />);

    await waitFor(() => {
      expect(
        screen.getByText(/Restart Bazarr\+ to apply/i),
      ).toBeInTheDocument();
    });

    await userEvent.click(
      screen.getByRole("button", { name: /Restart Bazarr now/i }),
    );

    await waitFor(() => expect(restartRequest).toHaveBeenCalledTimes(1));
    expect(
      sessionStorage.getItem("bazarr.restart.reload_after_reconnect"),
    ).toBe("1");
  });

  it("manages installed hub plugins from the Marketplace card", async () => {
    const uninstallRequest = vi.fn();
    server.use(
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({
          data: [
            {
              provider_id: "officialhub",
              name: "Official Hub Provider",
              active_version: "1.0.0",
              staged_version: null,
              state: "active",
              needs_restart: false,
              trusted: true,
              active_path: "/config/provider_hub/active/officialhub",
              python_path: "/config/provider_hub/venvs/officialhub/bin/python",
              last_error: null,
              manifest,
            },
          ],
        });
      }),
      http.post("/api/provider-hub/providers/officialhub/test", () => {
        return HttpResponse.json({
          provider_id: "officialhub",
          ok: true,
          status: "ready",
          message: "Worker health check passed",
        });
      }),
      http.delete("/api/provider-hub/installations/officialhub", () => {
        uninstallRequest();
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<SettingsProvidersView />);

    const myProvidersPanel = await screen.findByRole("tabpanel", {
      name: /My Providers/i,
    });

    expect(
      within(myProvidersPanel).getByText("Enabled search providers"),
    ).toBeInTheDocument();
    expect(
      within(myProvidersPanel).queryByText("Installed plugins"),
    ).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: /Marketplace/i }));
    const marketplacePanel = await screen.findByRole("tabpanel", {
      name: /Marketplace/i,
    });

    expect(
      within(marketplacePanel).getByText("Official Hub Provider"),
    ).toBeInTheDocument();

    await userEvent.click(
      within(marketplacePanel).getByLabelText("Official Hub Provider actions"),
    );
    await userEvent.click(await screen.findByText("Test connection"));

    await screen.findByText("Worker health check passed");

    await userEvent.click(
      within(marketplacePanel).getByLabelText("Official Hub Provider actions"),
    );
    await userEvent.click(await screen.findByText("Uninstall"));

    await waitFor(() => expect(uninstallRequest).toHaveBeenCalledTimes(1));
  });

  it("flags a plugin whose environment is broken and repairs it from the card", async () => {
    const repairRequest = vi.fn();
    server.use(
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({
          data: [
            {
              provider_id: "officialhub",
              name: "Official Hub Provider",
              active_version: "1.0.0",
              staged_version: null,
              state: "active",
              needs_restart: false,
              trusted: true,
              active_path: "/config/provider_hub/active/officialhub",
              python_path: "/config/provider_hub/shared_envs/abc/bin/python",
              last_error:
                "The plugin's Python environment is missing or broken.",
              needs_repair: true,
              manifest,
            },
          ],
        });
      }),
      http.post("/api/provider-hub/installations/officialhub/repair", () => {
        repairRequest();
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );

    customRender(<SettingsProvidersView />);

    await userEvent.click(
      await screen.findByRole("tab", { name: /Marketplace/i }),
    );
    const marketplacePanel = await screen.findByRole("tabpanel", {
      name: /Marketplace/i,
    });

    expect(
      await within(marketplacePanel).findByRole("status", {
        name: /Needs repair/i,
      }),
    ).toBeInTheDocument();
    expect(
      within(marketplacePanel).queryByRole("button", { name: /^Installed$/i }),
    ).not.toBeInTheDocument();

    await userEvent.click(
      within(marketplacePanel).getByRole("button", { name: /^Repair$/i }),
    );

    await waitFor(() => expect(repairRequest).toHaveBeenCalledTimes(1));
  });

  it("shows staged install actions as activation pending and cancelable", async () => {
    const uninstallRequest = vi.fn();
    server.use(
      http.delete("/api/provider-hub/installations/officialhub", () => {
        uninstallRequest();
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<SettingsProvidersView />);

    await userEvent.click(screen.getByRole("tab", { name: /Marketplace/i }));
    const panel = await screen.findByRole("tabpanel", {
      name: /Marketplace/i,
    });

    expect(within(panel).getByText("Install staged")).toBeInTheDocument();
    expect(within(panel).getByText("Pending restart")).toBeInTheDocument();
    expect(
      within(panel).queryByRole("button", { name: /Restart to activate/i }),
    ).not.toBeInTheDocument();

    await userEvent.click(
      within(panel).getByLabelText("Official Hub Provider actions"),
    );

    expect(
      await screen.findByRole("menuitem", { name: "Test after restart" }),
    ).toHaveAttribute("data-disabled", "true");

    await userEvent.click(await screen.findByText("Cancel staged install"));

    await waitFor(() => expect(uninstallRequest).toHaveBeenCalledTimes(1));
  });

  it("shows a removal that finishes without a restart as removing, with no action and no restart prompt", async () => {
    server.use(
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({
          data: [
            {
              provider_id: "officialhub",
              name: "Official Hub Provider",
              active_version: "1.0.0",
              staged_version: null,
              state: "removed",
              needs_restart: false,
              trusted: true,
              active_path: "/config/provider_hub/active/officialhub",
              python_path: "/config/provider_hub/venvs/officialhub/bin/python",
              last_error: null,
              manifest,
            },
          ],
        });
      }),
    );

    customRender(<SettingsProvidersView />);

    await userEvent.click(screen.getByRole("tab", { name: /Marketplace/i }));
    const panel = await screen.findByRole("tabpanel", {
      name: /Marketplace/i,
    });

    expect(within(panel).getAllByText("Removing").length).toBeGreaterThan(0);
    expect(
      within(panel).queryByText("Pending restart"),
    ).not.toBeInTheDocument();
    expect(
      within(panel).queryByLabelText("Official Hub Provider actions"),
    ).not.toBeInTheDocument();
  });

  it("shows staged uninstall as removal pending without another uninstall action", async () => {
    server.use(
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({
          data: [
            {
              provider_id: "officialhub",
              name: "Official Hub Provider",
              active_version: "1.0.0",
              staged_version: null,
              state: "removed",
              needs_restart: true,
              trusted: true,
              active_path: "/config/provider_hub/active/officialhub",
              python_path: "/config/provider_hub/venvs/officialhub/bin/python",
              last_error: null,
              manifest,
            },
          ],
        });
      }),
    );

    customRender(<SettingsProvidersView />);

    await userEvent.click(screen.getByRole("tab", { name: /Marketplace/i }));
    const panel = await screen.findByRole("tabpanel", {
      name: /Marketplace/i,
    });

    expect(within(panel).getByText("Removal staged")).toBeInTheDocument();
    expect(within(panel).getByText("Pending restart")).toBeInTheDocument();
    expect(
      within(panel).queryByRole("button", { name: /Restart to remove/i }),
    ).not.toBeInTheDocument();
    expect(
      within(panel).queryByLabelText("Official Hub Provider actions"),
    ).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: /Updates/i }));
    const updatesPanel = await screen.findByRole("tabpanel", {
      name: /Updates/i,
    });

    expect(
      within(updatesPanel).getByText("Staged for restart"),
    ).toBeInTheDocument();
    expect(
      within(updatesPanel).getByText("Pending restart"),
    ).toBeInTheDocument();
    expect(within(updatesPanel).getByText("v1.0.0")).toBeInTheDocument();
  });

  it("offers active hub plugins in the same add-provider flow as shipped providers", async () => {
    server.use(
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({
          data: [
            {
              provider_id: "smokehub",
              name: "SmokeHub",
              active_version: "0.2.0",
              staged_version: null,
              state: "active",
              needs_restart: false,
              trusted: true,
              active_path: "/config/provider_hub/bundles/smokehub",
              python_path: "/config/provider_hub/envs/smokehub/bin/python",
              last_error: null,
              manifest: smokeManifest,
            },
          ],
        });
      }),
    );

    customRender(<SettingsProvidersView />);

    const panel = await screen.findByRole("tabpanel", {
      name: /My Providers/i,
    });

    await userEvent.click(
      await within(panel).findByRole("button", {
        name: /Add search provider/i,
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: /Provider settings/i,
    });
    const [smokeOption] = await within(dialog).findAllByText("SmokeHub");
    await userEvent.click(smokeOption);

    expect(screen.getByLabelText("Profile name")).toBeInTheDocument();
    expect(screen.getByLabelText("API token")).toBeInTheDocument();
    expect(
      screen.getByText(/Provider Hub plugin is installed but not enabled/i),
    ).toBeInTheDocument();
  });

  it("replaces the shipped built-in card with its same-id replacement plugin", async () => {
    const embeddedPluginManifest = {
      ...manifest,
      provider_id: "embeddedsubtitles",
      name: "Embedded Subtitles",
      description: "Embedded subtitles plugin.",
      version: "0.1.2",
      config_schema: {
        type: "object",
        properties: {
          ffmpeg_path: {
            type: "string",
            title: "ffmpeg path",
          },
        },
      },
    };
    server.use(
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({
          data: [
            {
              // Catalog plugin reuses the built-in id it replaces.
              provider_id: "embeddedsubtitles",
              name: "Embedded Subtitles",
              active_version: "0.1.2",
              staged_version: null,
              state: "active",
              needs_restart: false,
              trusted: true,
              last_error: null,
              manifest: embeddedPluginManifest,
            },
          ],
        });
      }),
    );

    customRender(<SettingsProvidersView />);

    const panel = await screen.findByRole("tabpanel", {
      name: /My Providers/i,
    });

    await userEvent.click(
      await within(panel).findByRole("button", {
        name: /Add search provider/i,
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: /Provider settings/i,
    });

    // Exactly one "Embedded Subtitles" option: the plugin replaces the shipped
    // built-in card instead of appearing as a second, duplicate provider.
    const embeddedOptions =
      await within(dialog).findAllByText("Embedded Subtitles");
    expect(embeddedOptions).toHaveLength(1);

    await userEvent.click(embeddedOptions[0]);

    // The single card is plugin-backed: it renders the plugin's config schema
    // and the Provider Hub notice (not the shipped built-in inputs).
    expect(screen.getByLabelText("ffmpeg path")).toBeInTheDocument();
    expect(
      screen.getByText(/Provider Hub plugin is installed but not enabled/i),
    ).toBeInTheDocument();
  });

  it("keeps the plugin card while a same-id update is staged for restart", async () => {
    const subdlPluginManifest = {
      ...manifest,
      provider_id: "subdl",
      name: "SubDL",
      description: "SubDL plugin.",
      version: "0.1.0",
      config_schema: {
        type: "object",
        properties: {
          api_key: { type: "string", title: "API key", secret: true },
        },
      },
      secret_fields: ["api_key"],
    };
    server.use(
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({
          data: [
            {
              // An update is staged: the backend keeps active_version serving and
              // marks needs_restart, so the plugin must still own the card.
              provider_id: "subdl",
              name: "SubDL",
              active_version: "0.1.0",
              staged_version: "0.2.0",
              state: "staged",
              needs_restart: true,
              trusted: true,
              last_error: null,
              manifest: subdlPluginManifest,
            },
          ],
        });
      }),
    );

    customRender(<SettingsProvidersView />);

    const panel = await screen.findByRole("tabpanel", {
      name: /My Providers/i,
    });
    await userEvent.click(
      await within(panel).findByRole("button", {
        name: /Add search provider/i,
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: /Provider settings/i,
    });

    // Exactly one SubDL option (the plugin), not the shipped built-in card.
    const subdlOptions = await within(dialog).findAllByText("SubDL");
    expect(subdlOptions).toHaveLength(1);
    await userEvent.click(subdlOptions[0]);
    expect(screen.getByLabelText("API key")).toBeInTheDocument();
    expect(
      screen.getByText(/Provider Hub plugin is installed but not enabled/i),
    ).toBeInTheDocument();
  });

  it("stages per-provider excluded language configuration from the provider drawer", async () => {
    const updateRequest = vi.fn();
    server.use(
      http.get("/api/system/settings", () => {
        return HttpResponse.json({
          general: {
            enabled_providers: ["opensubtitlescom"],
            provider_priorities: {
              opensubtitlescom: 10,
            },
            provider_languages: {},
            use_provider_priority: true,
          },
          opensubtitlescom: {
            username: "",
            password: "",
            use_hash: true,
            include_ai_translated: false,
            include_machine_translated: false,
          },
        });
      }),
      http.post("/api/system/settings", async ({ request }) => {
        const data = await request.formData();
        updateRequest(data.get("settings-general-provider_languages"));
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<SettingsProvidersView />);

    const panel = await screen.findByRole("tabpanel", {
      name: /My Providers/i,
    });
    await userEvent.click(await within(panel).findByText("OpenSubtitles.com"));

    const dialog = await screen.findByRole("dialog", {
      name: /Provider settings/i,
    });
    const languageInput =
      await within(dialog).findByLabelText("Excluded languages");

    await userEvent.click(languageInput);
    await userEvent.type(languageInput, "English");
    await userEvent.click(await screen.findByText("English"));
    await userEvent.clear(languageInput);
    await userEvent.type(languageInput, "Bulgarian");
    await userEvent.click(await screen.findByText("Bulgarian"));

    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await userEvent.click(
      await screen.findByRole("button", { name: /Save \d+ pending changes/i }),
    );

    await waitFor(() =>
      expect(updateRequest).toHaveBeenCalledWith(
        JSON.stringify({ opensubtitlescom: ["eng", "bul"] }),
      ),
    );
  });

  it("nudges to the Marketplace when no providers are enabled", async () => {
    server.use(
      http.get("/api/system/settings", () => {
        return HttpResponse.json({
          general: {
            enabled_providers: [],
            provider_priorities: {},
            provider_languages: {},
            use_provider_priority: true,
          },
        });
      }),
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({ data: [] });
      }),
    );

    customRender(<SettingsProvidersView />);

    const panel = await screen.findByRole("tabpanel", {
      name: /My Providers/i,
    });
    expect(
      await within(panel).findByText(/no providers enabled/i),
    ).toBeInTheDocument();

    // The add-provider control stays available in the empty state so a shipped
    // provider can still be added directly (not only via the Marketplace).
    expect(
      within(panel).getByRole("button", { name: /Add search provider/i }),
    ).toBeInTheDocument();

    await userEvent.click(
      within(panel).getByRole("button", { name: /browse the marketplace/i }),
    );
    expect(
      await screen.findByRole("tabpanel", { name: /Marketplace/i }),
    ).toBeInTheDocument();
  });

  describe("installing a local package", () => {
    const MiB = 1024 * 1024;

    function packageOfSize(name: string, size: number) {
      const file = new File(["PK"], name, { type: "application/zip" });
      Object.defineProperty(file, "size", { value: size });
      return file;
    }

    async function pickPackage(file: File) {
      customRender(<SettingsProvidersView />);
      await userEvent.click(screen.getByRole("tab", { name: /Marketplace/i }));
      const panel = await screen.findByRole("tabpanel", {
        name: /Marketplace/i,
      });
      // The package picker is a hidden native file input behind the button.
      // eslint-disable-next-line testing-library/no-node-access
      const input = panel.querySelector<HTMLInputElement>('input[type="file"]');
      expect(input).not.toBeNull();
      await userEvent.upload(input!, file);
    }

    it("refuses a package over 100 MiB without uploading it", async () => {
      const uploadRequest = vi.fn();
      server.use(
        http.post("/api/provider-hub/installations/local", () => {
          uploadRequest();
          return HttpResponse.json({ job_id: null }, { status: 202 });
        }),
      );

      await pickPackage(packageOfSize("large.zip", 100 * MiB + 1));

      expect(
        await screen.findByText(/large\.zip is larger than 100 MiB/i),
      ).toBeInTheDocument();
      expect(uploadRequest).not.toHaveBeenCalled();
    });

    it("uploads a package of exactly 100 MiB", async () => {
      const uploadRequest = vi.fn();
      server.use(
        http.post("/api/provider-hub/installations/local", () => {
          uploadRequest();
          return HttpResponse.json({ job_id: null }, { status: 202 });
        }),
      );

      await pickPackage(packageOfSize("plugin.zip", 100 * MiB));

      await waitFor(() => expect(uploadRequest).toHaveBeenCalledTimes(1));
    });
  });

  it("installs a catalog card by its source, provider id and version", async () => {
    const installRequest = vi.fn();
    server.use(
      http.post("/api/provider-hub/installations", async ({ request }) => {
        installRequest(await request.json());
        return HttpResponse.json({
          provider_id: "officialhub",
          name: "Official Hub Provider",
          active_version: null,
          staged_version: "1.0.0",
          state: "staged",
          needs_restart: true,
          trusted: true,
          manifest,
        });
      }),
      // When there are no installed providers, the catalog entry's CTA reads "Install".
      http.get("/api/provider-hub/providers", () => {
        return HttpResponse.json({ data: [] });
      }),
    );

    customRender(<SettingsProvidersView />);

    await userEvent.click(screen.getByRole("tab", { name: /Marketplace/i }));
    const panel = await screen.findByRole("tabpanel", {
      name: /Marketplace/i,
    });
    await within(panel).findByText("Official Hub Provider");

    await userEvent.click(
      within(panel).getByRole("button", { name: /^Install$/i }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(installRequest).not.toHaveBeenCalled();
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Install" }),
    );

    await waitFor(() => {
      expect(installRequest).toHaveBeenCalledWith({
        source: "Official",
        provider_id: "officialhub",
        version: "1.0.0",
      });
    });
  });

  it("names an installed card's source from Bazarr+'s records, not its manifest", async () => {
    server.use(
      http.get("/api/provider-hub/catalog", () =>
        HttpResponse.json({ sources: [], entries: [] }),
      ),
      http.get("/api/provider-hub/providers", () =>
        HttpResponse.json({
          data: [
            {
              provider_id: "officialhub",
              name: "Official Hub Provider",
              active_version: "1.0.0",
              state: "active",
              needs_restart: false,
              trusted: false,
              origin: "catalog",
              source_bound: true,
              source_id: null,
              source_name: null,
              trust_note:
                "Its catalog source was removed, so it gets no updates.",
              manifest: {
                ...manifest,
                source: { ...manifest.source, name: "Official catalog" },
              },
            },
          ],
        }),
      ),
    );

    customRender(<SettingsProvidersView />);
    await userEvent.click(screen.getByRole("tab", { name: /Marketplace/i }));
    const panel = await screen.findByRole("tabpanel", { name: /Marketplace/i });

    expect(
      await within(panel).findByText("v1.0.0 from Unknown source"),
    ).toBeInTheDocument();
    expect(
      within(panel).getByText(/Its catalog source was removed/),
    ).toBeInTheDocument();
    expect(
      within(panel).queryByText(/Official catalog/),
    ).not.toBeInTheDocument();
  });

  it("warns before a Dev mode ref other than main or beta leaves the official source", async () => {
    server.use(
      http.get("/api/provider-hub/catalog", () =>
        HttpResponse.json({
          sources: [
            {
              id: "official",
              name: "Official",
              url: "https://github.com/LavX/bazarr-provider-catalog/blob/main/catalog.json",
              official: true,
              trusted: true,
            },
          ],
          entries: [],
        }),
      ),
    );

    customRender(<SettingsProvidersView />);
    await userEvent.click(screen.getByRole("tab", { name: /Marketplace/i }));
    await userEvent.click(
      await screen.findByRole("button", { name: /Manage sources/i }),
    );
    await userEvent.click(await screen.findByLabelText("Dev mode"));
    const branch = await screen.findByLabelText("Branch");
    const warning = /Only main and beta are trusted/;

    await userEvent.clear(branch);
    await userEvent.type(branch, "beta");
    expect(screen.queryByText(warning)).not.toBeInTheDocument();

    await userEvent.clear(branch);
    await userEvent.type(branch, "feat/someone-else");
    expect(screen.getByText(warning)).toBeInTheDocument();
  });

  it("hides remove menu for official provider sources and keeps custom source actions on provider-hub routes", async () => {
    const deleted: string[] = [];
    const confirmMessages: string[] = [];
    const confirmSpy = vi
      .spyOn(window, "confirm")
      .mockImplementation((msg?: string) => {
        confirmMessages.push(msg ?? "");
        return true;
      });
    server.use(
      http.get("/api/provider-hub/catalog", () =>
        HttpResponse.json({
          sources: [
            {
              id: "official",
              name: "Official",
              url: "https://github.com/LavX/bazarr-provider-catalog/blob/main/catalog.json",
              official: true,
              trusted: true,
            },
            {
              id: "community",
              name: "Community Providers",
              url: "https://github.com/example/providers/blob/main/catalog.json",
              official: false,
              trusted: false,
            },
          ],
          entries: [],
        }),
      ),
      http.delete("/api/provider-hub/catalog/sources/:name", ({ params }) => {
        deleted.push(String(params.name));
        return new HttpResponse(null, { status: 204 });
      }),
    );

    try {
      customRender(<SettingsProvidersView />);
      await userEvent.click(screen.getByRole("tab", { name: /Marketplace/i }));
      await userEvent.click(
        await screen.findByRole("button", { name: /Manage sources/i }),
      );
      const drawer = await screen.findByRole("dialog", {
        name: "Catalog sources",
      });
      await waitFor(() =>
        expect(
          within(drawer).getByText(/discover community-maintained providers/i),
        ).toBeVisible(),
      );
      expect(
        within(drawer).queryByRole("button", { name: "Actions for Official" }),
      ).not.toBeInTheDocument();

      await userEvent.click(
        within(drawer).getByRole("button", {
          name: "Actions for Community Providers",
        }),
      );
      await userEvent.click(
        await screen.findByRole("menuitem", { name: "Remove source" }),
      );
      expect(confirmMessages).toEqual(['Remove "Community Providers"?']);
      await waitFor(() => expect(deleted).toEqual(["Community Providers"]));
    } finally {
      confirmSpy.mockRestore();
    }
  });
});

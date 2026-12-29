/* eslint-disable camelcase -- API transport fields. */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import type { PluginConsentSummary } from "@/apis/raw/plugins";
import { customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import BatchPluginConsent, {
  type BatchInstallTarget,
} from "./BatchPluginConsent";

function makeTarget(
  pluginId: string,
  name: string,
  version = "1.0.0",
  wording?: "install" | "update",
): BatchInstallTarget {
  return {
    action: "install",
    pluginId,
    name,
    source: "official_plugins",
    version,
    ...(wording ? { wording } : {}),
  };
}

function makeSummary(
  id: string,
  name: string,
  version: string,
  permissions: Array<{ name: string; mark: "enforced" | "declared" }>,
  destinations: string[] = [],
): PluginConsentSummary {
  return {
    plugin: { id, name, version, kind: "extension" },
    members: [
      {
        id,
        name,
        version,
        kind: "extension",
        reason: "root",
        source: {
          id: "official_plugins",
          name: "Official Plugins",
          official: true,
          trusted: true,
        },
        permissions,
        destinations,
        binaries: [],
        download_size: 10240,
        memory_request: null,
      },
    ],
    already_installed: [],
    external_requirements: [],
    permissions,
    destinations,
    binaries: [],
    download_size: 10240,
    memory_request: null,
    digest: `sha256:${id}-${version}`,
  };
}

const TARGETS = [
  makeTarget("ai_repair", "AI Subtitle Repair", "0.1.0"),
  makeTarget("context_memory", "Per-Title Context Memory", "1.0.0"),
  makeTarget("context_sources", "External Context Sources", "1.0.0"),
];

describe("BatchPluginConsent", () => {
  beforeEach(() => {
    queryClient.clear();
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({ general: {} }),
      ),
      http.get("/api/plugins/catalog/consent", ({ request }) => {
        const id = new URL(request.url).searchParams.get("id") ?? "";
        if (id === "ai_repair") {
          return HttpResponse.json(
            makeSummary("ai_repair", "AI Subtitle Repair", "0.1.0", []),
          );
        }
        if (id === "context_memory") {
          return HttpResponse.json(
            makeSummary("context_memory", "Per-Title Context Memory", "1.0.0", [
              { name: "data_dir", mark: "enforced" },
            ]),
          );
        }
        return HttpResponse.json(
          makeSummary(
            "context_sources",
            "External Context Sources",
            "1.0.0",
            [{ name: "network", mark: "enforced" }],
            ["https://api.themoviedb.org", "https://www.wikidata.org"],
          ),
        );
      }),
    );
  });

  it("loads consent in parallel, shows combined permissions and destinations, and mass-installs all 3 in one click", async () => {
    const installed: Array<Record<string, unknown>> = [];
    server.use(
      http.post("/api/plugins/installations", async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        installed.push(body);
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );

    const onClose = vi.fn();
    const onPluginDone = vi.fn();
    const user = userEvent.setup();

    customRender(
      <BatchPluginConsent
        targets={TARGETS}
        onClose={onClose}
        onPluginDone={onPluginDone}
      />,
    );

    const dialog = await screen.findByRole("dialog", {
      name: /Install 3 plugins\?/,
    });

    expect(
      await within(dialog).findByText(
        "Keep its own data folder, Network access",
      ),
    ).toBeVisible();
    expect(
      within(dialog).getByText(
        "https://api.themoviedb.org, https://www.wikidata.org",
      ),
    ).toBeVisible();

    const installBtn = within(dialog).getByRole("button", {
      name: "Install all (3)",
    });
    await waitFor(() => expect(installBtn).toBeEnabled());
    await user.click(installBtn);

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onPluginDone).toHaveBeenCalledTimes(3);
    expect(installed).toEqual([
      {
        source: "official_plugins",
        id: "ai_repair",
        version: "0.1.0",
        consent: "sha256:ai_repair-0.1.0",
      },
      {
        source: "official_plugins",
        id: "context_memory",
        version: "1.0.0",
        consent: "sha256:context_memory-1.0.0",
      },
      {
        source: "official_plugins",
        id: "context_sources",
        version: "1.0.0",
        consent: "sha256:context_sources-1.0.0",
      },
    ]);
  });

  it("excludes plugins whose consent failed to load and still installs ready plugins", async () => {
    const installedIds: string[] = [];
    server.use(
      http.get("/api/plugins/catalog/consent", ({ request }) => {
        const id = new URL(request.url).searchParams.get("id") ?? "";
        if (id === "context_sources") {
          return HttpResponse.json(
            { message: "Consent lookup failed for context_sources" },
            { status: 503 },
          );
        }
        return HttpResponse.json(
          makeSummary(id, id, "1.0.0", [
            { name: "data_dir", mark: "enforced" },
          ]),
        );
      }),
      http.post("/api/plugins/installations", async ({ request }) => {
        const body = (await request.json()) as { id: string };
        installedIds.push(body.id);
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );

    const onClose = vi.fn();
    const onPluginDone = vi.fn();
    const onPluginError = vi.fn();
    const user = userEvent.setup();

    customRender(
      <BatchPluginConsent
        targets={TARGETS}
        onClose={onClose}
        onPluginDone={onPluginDone}
        onPluginError={onPluginError}
      />,
    );

    const dialog = await screen.findByRole("dialog", {
      name: /Install 3 plugins\?/,
    });
    expect(
      await within(dialog).findByText(
        "Consent lookup failed for context_sources",
      ),
    ).toBeVisible();

    const installBtn = within(dialog).getByRole("button", {
      name: "Install all (2)",
    });
    await waitFor(() => expect(installBtn).toBeEnabled());
    await user.click(installBtn);

    await waitFor(() =>
      expect(
        within(dialog).getAllByRole("button", { name: "Close" }).length,
      ).toBeGreaterThanOrEqual(2),
    );
    expect(installedIds).toEqual(["ai_repair", "context_memory"]);
    expect(onPluginDone).toHaveBeenCalledTimes(2);
    expect(onPluginError).toHaveBeenCalledWith(
      TARGETS[2],
      "Consent lookup failed for context_sources",
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  it("continues installing remaining plugins on partial install failure and keeps modal open with Close", async () => {
    const installedIds: string[] = [];
    server.use(
      http.post("/api/plugins/installations", async ({ request }) => {
        const body = (await request.json()) as { id: string };
        installedIds.push(body.id);
        if (body.id === "context_memory") {
          return HttpResponse.json(
            { message: "Disk full during extract" },
            { status: 500 },
          );
        }
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );

    const onClose = vi.fn();
    const onPluginDone = vi.fn();
    const onPluginError = vi.fn();
    const user = userEvent.setup();

    customRender(
      <BatchPluginConsent
        targets={TARGETS}
        onClose={onClose}
        onPluginDone={onPluginDone}
        onPluginError={onPluginError}
      />,
    );

    const dialog = await screen.findByRole("dialog", {
      name: /Install 3 plugins\?/,
    });
    const installBtn = await within(dialog).findByRole("button", {
      name: "Install all (3)",
    });
    await waitFor(() => expect(installBtn).toBeEnabled());
    await user.click(installBtn);

    expect(
      await within(dialog).findByText("Disk full during extract"),
    ).toBeVisible();
    expect(installedIds).toEqual([
      "ai_repair",
      "context_memory",
      "context_sources",
    ]);
    expect(onPluginDone).toHaveBeenCalledTimes(2);
    expect(onPluginError).toHaveBeenCalledWith(
      TARGETS[1],
      "Disk full during extract",
    );
    expect(onClose).not.toHaveBeenCalled();

    await user.click(
      within(dialog).getAllByRole("button", { name: "Close" }).at(-1)!,
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

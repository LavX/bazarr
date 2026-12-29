/* eslint-disable camelcase -- transport names. */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import type {
  PluginCatalog,
  PluginInstallation,
  PluginJob,
} from "@/apis/raw/plugins";
import {
  installSummary,
  quietDelta,
  updateDelta,
} from "@/components/plugin-consent/fixtures";
import { customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import {
  aiTranslator,
  catalog,
  communitySource,
  flaresolverr,
  googleTranslate,
  installation,
  installedBackend,
  installedTranslator,
  jobs as fixtureJobs,
  lookalike,
  officialSource,
  opencodeBackend,
  subdl,
  translatorWithBackend,
} from "./fixtures";
import PluginHubView from ".";

let calls: Array<{ method: string; path: string; body: unknown }>;
let current: PluginCatalog;
let installed: PluginInstallation[];
let jobs: PluginJob[];
let sandbox: Record<string, unknown>;

const record = (method: string, path: string, body: unknown = null) => {
  calls.push({ method, path, body });
};

beforeEach(() => {
  queryClient.clear();
  calls = [];
  window.history.replaceState({}, "", "/");
  current = catalog([
    aiTranslator,
    googleTranslate,
    opencodeBackend,
    flaresolverr,
    subdl,
  ]);
  installed = [];
  jobs = fixtureJobs;
  sandbox = {
    workers_sandboxed: true,
    network: "enforced",
    filesystem: "declared",
    label: "Sandboxed (Landlock ABI 4)",
    pending: false,
  };
  server.use(
    http.get("/api/plugins/catalog", () => HttpResponse.json(current)),
    http.get("/api/plugins/installations", () =>
      HttpResponse.json({ data: installed }),
    ),
    http.get("/api/plugins/jobs", () => HttpResponse.json({ data: jobs })),
    http.get("/api/system/status", () =>
      HttpResponse.json({ data: { sandbox } }),
    ),
    http.get("/api/system/settings", () => HttpResponse.json({ general: {} })),
    http.get(
      "/api/translation/state",
      () => new HttpResponse(null, { status: 404 }),
    ),
    http.get("/api/plugins/catalog/consent", ({ request }) => {
      record(
        "get",
        "install-consent",
        Object.fromEntries(new URL(request.url).searchParams),
      );
      return HttpResponse.json(installSummary);
    }),
    http.post("/api/plugins/installations", async ({ request }) => {
      record("post", "install", await request.json());
      return HttpResponse.json({ job_id: null }, { status: 202 });
    }),
    http.get("/api/plugins/updates/consent", () => {
      record("get", "update-consent");
      return HttpResponse.json(updateDelta);
    }),
    http.get("/api/plugins/installations/:id", ({ params }) =>
      HttpResponse.json(
        installed.find((item) => item.provider_id === params.id),
      ),
    ),
    http.post("/api/plugins/updates/apply", async ({ request }) => {
      record("post", "apply", await request.json());
      return HttpResponse.json({ job_id: null }, { status: 202 });
    }),
  );
});

const showPage = (search = "") => {
  window.history.replaceState({}, "", `/${search}`);
  customRender(<PluginHubView />);
};

/** The dialog with this name, once it has finished fading in. */
const dialogNamed = async (name: string) => {
  const dialog = await screen.findByRole("dialog", { name });
  await waitFor(() => expect(dialog).toBeVisible());
  return dialog;
};

const card = async (name: string) => {
  const title = await screen.findByText(name);
  return title;
};

describe("the tabs", () => {
  it("lists the catalog's plugins of the kinds it shows, and no subtitle provider, on the Marketplace tab", async () => {
    showPage();
    expect(
      await screen.findByRole("tab", { name: "Marketplace" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(await card("AI Subtitle Translator")).toBeVisible();
    expect(screen.getByText("Google Translate")).toBeVisible();
    expect(screen.getByText("Opencode back end")).toBeVisible();
    expect(screen.getByText("FlareSolverr")).toBeVisible();
    // The Subtitle Hub's, not this page's.
    expect(screen.queryByText("SubDL")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Install AI Subtitle Translator" }),
    ).toBeEnabled();
  });

  it("lists what is installed on the Installed tab, with who needs what", async () => {
    installed = [translatorWithBackend, installedBackend];
    showPage("?tab=installed");
    expect(await card("AI Subtitle Translator")).toBeVisible();
    // The back end extends the translator, so the translator says it is needed.
    const dependencies = within(
      screen.getAllByRole("list", { name: "Dependencies" })[0],
    );
    expect(dependencies.getByText(/Opencode back end/)).toBeVisible();
    // The translator has a newer release listed, so its status says that, and the back end is active.
    expect(screen.getByText("Update available")).toBeVisible();
    expect(screen.getByText("Active")).toBeVisible();
    // Installed cards offer no install.
    expect(
      screen.queryByRole("button", { name: /^Install / }),
    ).not.toBeInTheDocument();
  });

  it("lists the updates on the Updates tab, with a count on the tab", async () => {
    installed = [installedTranslator];
    showPage();
    const tab = await screen.findByRole("tab", { name: /Updates/ });
    expect(await within(tab).findByLabelText("1 pending update")).toBeVisible();
    await userEvent.click(tab);
    expect(
      await screen.findByRole("button", {
        name: "Update AI Subtitle Translator to 2.0.0",
      }),
    ).toBeVisible();
    expect(
      screen.getByRole("heading", { name: "Updates for your plugins" }),
    ).toBeVisible();
  });

  it("lists the jobs of its own plugins on the Activity tab, and not a provider's", async () => {
    showPage("?tab=activity");
    expect(
      await screen.findByText("Installed AI Subtitle Translator"),
    ).toBeVisible();
    expect(screen.getAllByText("Catalog refreshed").length).toBeGreaterThan(0);
    expect(screen.queryByText("Installed SubDL")).not.toBeInTheDocument();
  });
});

describe("the type filter", () => {
  it("narrows the cards to one kind, and keeps the choice in the address", async () => {
    const user = userEvent.setup();
    showPage();
    await card("AI Subtitle Translator");
    await user.click(
      screen.getByRole("radio", { name: "Translator back end" }),
    );
    await waitFor(() =>
      expect(
        screen.queryByText("AI Subtitle Translator"),
      ).not.toBeInTheDocument(),
    );
    expect(screen.getByText("Opencode back end")).toBeVisible();
    expect(screen.queryByText("Google Translate")).not.toBeInTheDocument();
    expect(window.location.search).toBe("?type=translator_backend");
    await user.click(screen.getByRole("radio", { name: "Service" }));
    expect(await screen.findByText("FlareSolverr")).toBeVisible();
    expect(screen.queryByText("Opencode back end")).not.toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: "All" }));
    expect(await screen.findByText("Google Translate")).toBeVisible();
    expect(window.location.search).toBe("");
  });

  it("opens on the kind the address names", async () => {
    showPage("?type=service");
    expect(await screen.findByText("FlareSolverr")).toBeVisible();
    expect(screen.queryByText("Google Translate")).not.toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Service" })).toBeChecked();
  });
});

describe("the empty states", () => {
  it("says what a kind is for when the catalog has none of it", async () => {
    current = catalog([aiTranslator]);
    showPage("?type=service");
    expect(
      await screen.findByText("Nothing in the catalog for this"),
    ).toBeVisible();
    expect(
      screen.getByText(/Services are helpers other plugins can call/),
    ).toBeVisible();
  });

  it("says nothing is installed, and where to look, on the Installed tab", async () => {
    const user = userEvent.setup();
    showPage("?tab=installed");
    expect(await screen.findByText("Nothing installed yet")).toBeVisible();
    await user.click(
      screen.getByRole("button", { name: "Browse the Marketplace" }),
    );
    expect(
      await screen.findByRole("heading", { name: "Browse the catalog" }),
    ).toBeVisible();
  });

  it("says everything is current on the Updates tab, and nothing happened on the Activity tab", async () => {
    jobs = [];
    const user = userEvent.setup();
    showPage("?tab=updates");
    expect(await screen.findByText("Everything is up to date")).toBeVisible();
    await user.click(screen.getByRole("tab", { name: /Activity/ }));
    expect(await screen.findByText("No plugin activity yet")).toBeVisible();
  });

  it("says no plugin matches a search", async () => {
    const user = userEvent.setup();
    showPage();
    await card("AI Subtitle Translator");
    await user.type(screen.getByLabelText("Search plugins"), "zzzz");
    expect(await screen.findByText("No matching plugins")).toBeVisible();
  });
});

describe("the Official mark", () => {
  it("is on every plugin from the official source, and not on third-party sources", async () => {
    current = catalog([
      aiTranslator,
      googleTranslate,
      opencodeBackend,
      flaresolverr,
      { ...lookalike, provider_id: "community_tool", name: "Community Tool" },
    ]);
    showPage();
    await card("AI Subtitle Translator");
    expect(screen.getAllByLabelText("Official")).toHaveLength(4);
    for (const title of [
      "AI Subtitle Translator",
      "Google Translate",
      "Opencode back end",
      "FlareSolverr",
    ]) {
      const heading = screen.getByText(title);
      expect(within(heading).getByLabelText("Official")).toBeVisible();
    }
    const thirdParty = screen.getByText("Community Tool");
    expect(
      within(thirdParty).queryByLabelText("Official"),
    ).not.toBeInTheDocument();
  });

  it("is not given to a plugin from a third-party source, whatever its manifest says about itself", async () => {
    current = catalog([lookalike]);
    showPage();
    expect(await card("AI Subtitle Translator")).toBeVisible();
    expect(screen.queryByLabelText("Official")).not.toBeInTheDocument();
    // The source is Bazarr+'s record of it, not the manifest's own name for itself.
    expect(screen.getByText(/from Community/)).toBeVisible();
    expect(screen.queryByText(/from Official/)).not.toBeInTheDocument();
    // And it says why it cannot be installed.
    expect(
      screen.getByRole("button", {
        name: /unavailable: New kinds of plugin install only from the official catalog/,
      }),
    ).toBeVisible();
  });

  it("is not given when the source that is named official is not the official one", async () => {
    current = catalog(
      [{ ...aiTranslator, source: "official_plugins" }],
      [{ ...officialSource, official: false }, communitySource],
    );
    showPage();
    await card("AI Subtitle Translator");
    expect(screen.queryByLabelText("Official")).not.toBeInTheDocument();
  });

  it("is on installed cards only while the install is bound to the official source", async () => {
    installed = [
      installedTranslator,
      {
        ...installedBackend,
        provider_id: "google_translate",
        name: "Google Translate",
        source_id: "official_plugins",
        source_name: "Official",
      },
      {
        ...installedBackend,
        provider_id: "ai_translator",
        name: "Impostor",
        source_id: "community",
        source_name: "Community",
      },
      {
        ...installedBackend,
        provider_id: "local_pkg",
        name: "Local Package",
        origin: "local",
        source_id: null,
        source_name: null,
      },
    ];
    showPage("?tab=installed");
    await card("AI Subtitle Translator");
    expect(screen.getAllByLabelText("Official")).toHaveLength(2);
    expect(
      within(screen.getByText("AI Subtitle Translator")).getByLabelText(
        "Official",
      ),
    ).toBeVisible();
    expect(
      within(screen.getByText("Google Translate")).getByLabelText("Official"),
    ).toBeVisible();
    expect(
      within(screen.getByText("Impostor")).queryByLabelText("Official"),
    ).not.toBeInTheDocument();
    expect(
      within(screen.getByText("Local Package")).queryByLabelText("Official"),
    ).not.toBeInTheDocument();
  });
});

describe("what the cards say about this host", () => {
  it("marks a permission enforced only where the sandbox probe says so in the details modal", async () => {
    const user = userEvent.setup();
    showPage();
    await card("AI Subtitle Translator");
    // The workers are sandboxed here, so no card says they are not.
    expect(
      screen.queryByText("Not sandboxed on this host"),
    ).not.toBeInTheDocument();
    // Permissions stay out of the card face and live inside the details modal.
    expect(
      screen.queryByText("Network access: enforced"),
    ).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("button", {
        name: "Details for AI Subtitle Translator",
      }),
    );
    const dialog = await dialogNamed("AI Subtitle Translator Official");
    expect(within(dialog).getByText("Network access: enforced")).toBeVisible();
    expect(
      within(dialog).getByText("Keep its own data folder: declared"),
    ).toBeVisible();
  });

  it("calls everything declared, in neutral words, on a host that cannot sandbox", async () => {
    const user = userEvent.setup();
    sandbox = {
      workers_sandboxed: false,
      network: "declared",
      filesystem: "declared",
      label: "Not sandboxed on this host",
      pending: false,
    };
    showPage();
    await card("AI Subtitle Translator");
    expect(
      screen.getAllByText("Not sandboxed on this host").length,
    ).toBeGreaterThan(0);
    await user.click(
      screen.getByRole("button", {
        name: "Details for AI Subtitle Translator",
      }),
    );
    const dialog = await dialogNamed("AI Subtitle Translator Official");
    expect(within(dialog).queryByText(/: enforced/)).not.toBeInTheDocument();
    expect(within(dialog).getByText("Network access: declared")).toBeVisible();
  });

  it("omits the Python worker Landlock note and keeps permissions declared on OCI container services", async () => {
    const user = userEvent.setup();
    current = catalog([flaresolverr]);
    sandbox = {
      workers_sandboxed: false,
      network: "declared",
      filesystem: "declared",
      label: "Not sandboxed on this host",
      pending: false,
    };
    showPage();
    await card("FlareSolverr");
    expect(
      screen.queryByText("Not sandboxed on this host"),
    ).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "Details for FlareSolverr" }),
    );
    const dialog = await dialogNamed("FlareSolverr Official");
    expect(within(dialog).getByText("Network access: declared")).toBeVisible();
  });

  it("keeps OCI container service permissions declared rather than Landlock-enforced", async () => {
    const user = userEvent.setup();
    current = catalog([flaresolverr]);
    showPage();
    await card("FlareSolverr");
    await user.click(
      screen.getByRole("button", { name: "Details for FlareSolverr" }),
    );
    const dialog = await dialogNamed("FlareSolverr Official");
    expect(within(dialog).getByText("Network access: declared")).toBeVisible();
    expect(
      within(dialog).queryByText("Network access: enforced"),
    ).not.toBeInTheDocument();
  });
});

describe("what an installed plugin asks the host for", () => {
  it("surfaces unmet requirements on the card and lists every capability in the details modal", async () => {
    const user = userEvent.setup();
    installed = [
      installation(
        "ai_translator",
        "translator",
        { requires: ["flaresolverr.v1", "host.captcha.v1"] },
        {
          name: "AI Subtitle Translator",
          capabilities: [
            {
              capability: "flaresolverr.v1",
              source: "none",
              ready: false,
              reason: "No FlareSolverr address is set.",
            },
            {
              capability: "host.captcha.v1",
              source: "host",
              ready: true,
              reason: "",
            },
          ],
        },
      ),
    ];
    showPage("?tab=installed");
    const alerts = await screen.findByRole("list", {
      name: "Unmet requirements",
    });
    expect(within(alerts).getByText("FlareSolverr")).toBeVisible();
    expect(
      within(alerts).getByText(/No FlareSolverr address is set\./),
    ).toBeVisible();
    expect(
      screen.queryByRole("list", { name: "Host capabilities" }),
    ).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("button", {
        name: "Details for AI Subtitle Translator",
      }),
    );
    const dialog = await dialogNamed("AI Subtitle Translator Official");
    const list = within(dialog).getByRole("list", {
      name: "Host capabilities",
    });
    const [solver, captcha] = within(list).getAllByRole("listitem");
    expect(within(solver).getByText("Not ready")).toBeVisible();
    expect(
      within(solver).getByText("No FlareSolverr address is set."),
    ).toBeVisible();
    expect(within(captcha).getByText("Ready")).toBeVisible();
  });

  it("shows no capability alert or capability list for a plugin that needs nothing", async () => {
    const user = userEvent.setup();
    installed = [installedTranslator];
    showPage("?tab=installed");
    await card("AI Subtitle Translator");
    expect(
      screen.queryByRole("list", { name: "Unmet requirements" }),
    ).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("button", {
        name: "Details for AI Subtitle Translator",
      }),
    );
    const dialog = await dialogNamed("AI Subtitle Translator Official");
    expect(
      within(dialog).queryByRole("list", { name: "Host capabilities" }),
    ).not.toBeInTheDocument();
  });
});

describe("creator metadata, links, and the details modal", () => {
  it("shows creator name, Docs, GitHub, and Website links, strips unsafe URLs, and searches by creator", async () => {
    const user = userEvent.setup();
    current = catalog([
      {
        ...aiTranslator,
        manifest: {
          ...(aiTranslator.manifest as Record<string, unknown>),
          author: "LavX",
          docs_url: "https://lavx.github.io/bazarr/guides/ai-translation.html",
          repository: "https://github.com/LavX/ai-subtitle-translator",
          homepage: "https://lavx.github.io/bazarr/",
        },
      },
      {
        ...googleTranslate,
        manifest: {
          ...(googleTranslate.manifest as Record<string, unknown>),
          author: "Community Dev",
          docs_url: "javascript:alert(1)",
          repository: "https://codeberg.org/dev/google-translate",
        },
      },
    ]);
    showPage();
    expect(await screen.findByText(/by LavX, Translator/)).toBeVisible();
    const docsLink = screen.getByRole("link", {
      name: "Docs for AI Subtitle Translator",
    });
    expect(docsLink).toHaveAttribute(
      "href",
      "https://lavx.github.io/bazarr/guides/ai-translation.html",
    );
    expect(docsLink).toHaveAttribute("target", "_blank");
    expect(docsLink).toHaveAttribute("rel", "noopener noreferrer");
    expect(
      screen.getByRole("link", {
        name: "GitHub repository for AI Subtitle Translator",
      }),
    ).toHaveAttribute("href", "https://github.com/LavX/ai-subtitle-translator");
    expect(
      screen.getByRole("link", { name: "Website for AI Subtitle Translator" }),
    ).toHaveAttribute("href", "https://lavx.github.io/bazarr/");
    expect(
      screen.getByRole("link", {
        name: "Source repository for Google Translate",
      }),
    ).toHaveAttribute("href", "https://codeberg.org/dev/google-translate");
    // Unsafe javascript: docs_url is rejected so only the one valid Docs link renders.
    expect(screen.getAllByRole("link", { name: /^Docs for / })).toHaveLength(1);
    // Official cards do not duplicate Trusted in the footer.
    expect(screen.queryByText("Trusted")).not.toBeInTheDocument();

    await user.type(screen.getByLabelText("Search plugins"), "Community Dev");
    expect(await screen.findByText("Google Translate")).toBeVisible();
    expect(
      screen.queryByText("AI Subtitle Translator"),
    ).not.toBeInTheDocument();
  });

  it("filters Post-processor, Workflow, and Extension kinds", async () => {
    const user = userEvent.setup();
    current = catalog([
      {
        ...aiTranslator,
        provider_id: "ai_repair",
        name: "AI Subtitle Repair",
        manifest: {
          schema_version: 2,
          id: "ai_repair",
          kind: "post_processor",
          name: "AI Subtitle Repair",
          version: "0.1.0",
        },
      },
      {
        ...aiTranslator,
        provider_id: "workflow",
        name: "Subtitle Workflows",
        manifest: {
          schema_version: 2,
          id: "workflow",
          kind: "workflow",
          name: "Subtitle Workflows",
          version: "0.1.0",
        },
      },
      {
        ...aiTranslator,
        provider_id: "context_memory",
        name: "Per-Title Context Memory",
        manifest: {
          schema_version: 2,
          id: "context_memory",
          kind: "extension",
          name: "Per-Title Context Memory",
          version: "1.0.0",
        },
      },
    ]);
    showPage();
    await card("AI Subtitle Repair");
    await user.click(screen.getByRole("radio", { name: "Workflow" }));
    expect(await screen.findByText("Subtitle Workflows")).toBeVisible();
    expect(screen.queryByText("AI Subtitle Repair")).not.toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: "Extension" }));
    expect(await screen.findByText("Per-Title Context Memory")).toBeVisible();
    expect(screen.queryByText("Subtitle Workflows")).not.toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: "Post-processor" }));
    expect(await screen.findByText("AI Subtitle Repair")).toBeVisible();
  });

  it("shows declared requires in the details modal when an installed plugin has no live capabilities list", async () => {
    const user = userEvent.setup();
    installed = [
      installation(
        "ai_translator",
        "translator",
        { requires: ["host.ai_transform.v1", "host.subtitles.v1"] },
        {
          name: "AI Subtitle Translator",
          state: "staged",
          staged_version: "2.0.0",
          capabilities: [],
        },
      ),
    ];
    showPage("?tab=installed");
    await user.click(
      await screen.findByRole("button", {
        name: "Details for AI Subtitle Translator",
      }),
    );
    const dialog = await dialogNamed("AI Subtitle Translator Official");
    expect(
      within(dialog).getByText("Requires AI text transform, Subtitle files"),
    ).toBeVisible();
  });
});

describe("the official source's standing", () => {
  it("says when the catalog was checked and how it is signed", async () => {
    showPage();
    const band = await screen.findByRole("group", {
      name: "Official plugin catalog status",
    });
    expect(within(band).getByText("Checked 5m ago")).toBeVisible();
    expect(within(band).getByText("Signed catalog")).toBeVisible();
    expect(within(band).getByText("beta")).toBeVisible();
  });

  it("warns when the catalog has expired, and says running plugins are untouched", async () => {
    current = catalog(
      [aiTranslator],
      [
        { ...officialSource, catalog_expires_at: "2020-01-01T00:00:00Z" },
        communitySource,
      ],
    );
    showPage();
    expect(
      await screen.findByText("The official plugin catalog has expired"),
    ).toBeVisible();
    expect(
      screen.getByText(/Plugins that are running are not touched/),
    ).toBeVisible();
  });

  it("says when what it shows is the snapshot that shipped with the release", async () => {
    current = catalog(
      [aiTranslator],
      [{ ...officialSource, catalog_status: "bundled" }, communitySource],
    );
    showPage();
    expect(await screen.findByText("Bundled snapshot")).toBeVisible();
  });
});

describe("installing and updating from a card", () => {
  it("opens the consent dialog, sends nothing until it is confirmed, and sends the digest with the install", async () => {
    const user = userEvent.setup();
    showPage();
    await user.click(
      await screen.findByRole("button", {
        name: "Install AI Subtitle Translator",
      }),
    );
    const dialog = await dialogNamed("Install AI Subtitle Translator?");
    const confirm = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(confirm).toBeEnabled());
    expect(calls.map((call) => call.path)).toEqual(["install-consent"]);
    expect(calls[0].body).toEqual({
      source: "official_plugins",
      id: "ai_translator",
      version: "2.0.0",
    });
    await user.click(confirm);
    await waitFor(() =>
      expect(calls.map((call) => call.path)).toEqual([
        "install-consent",
        "install",
      ]),
    );
    expect(calls[1].body).toEqual({
      source: "official_plugins",
      id: "ai_translator",
      version: "2.0.0",
      consent: "sha256:aaaa",
    });
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("shows the server's refusal in the dialog", async () => {
    server.use(
      http.post("/api/plugins/installations", () =>
        HttpResponse.json(
          "This kind of plugin needs your consent before it is installed.",
          { status: 400 },
        ),
      ),
    );
    const user = userEvent.setup();
    showPage();
    await user.click(
      await screen.findByRole("button", { name: "Install Google Translate" }),
    );
    const dialog = await dialogNamed("Install Google Translate?");
    const confirm = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);
    expect(
      await within(dialog).findByText(
        "This kind of plugin needs your consent before it is installed.",
      ),
    ).toBeVisible();
  });

  it("asks again for an update that adds something, and goes ahead with one that does not", async () => {
    installed = [installedTranslator];
    const user = userEvent.setup();
    showPage("?tab=updates");
    await user.click(
      await screen.findByRole("button", {
        name: "Update AI Subtitle Translator to 2.0.0",
      }),
    );
    const dialog = await dialogNamed("Update AI Subtitle Translator?");
    expect(
      await within(dialog).findByRole("group", { name: "What changes" }),
    ).toBeVisible();
    expect(calls.map((call) => call.path)).not.toContain("apply");
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    server.use(
      http.get("/api/plugins/updates/consent", () => {
        record("get", "update-consent");
        return HttpResponse.json(quietDelta);
      }),
    );
    await user.click(
      screen.getByRole("button", {
        name: "Update AI Subtitle Translator to 2.0.0",
      }),
    );
    await waitFor(() =>
      expect(calls.map((call) => call.path)).toContain("apply"),
    );
    expect(calls.findLast((call) => call.path === "apply")?.body).toEqual({
      id: "ai_translator",
      consent: "sha256:quiet",
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows a loading spinner on Install buttons while jobs run in the background, including multiple queued installs", async () => {
    const systemJobs: Array<{
      job_id: number;
      job_name: string;
      status: "running" | "completed";
      is_progress: boolean;
      progress_value: number;
      progress_max: number;
      progress_message: string;
    }> = [];
    let nextJobId = 900;
    server.use(
      http.post("/api/plugins/installations", async ({ request }) => {
        const body = (await request.json()) as { id: string };
        record("post", "install", body);
        const jobId = ++nextJobId;
        systemJobs.push({
          job_id: jobId,
          job_name: `Installing plugin ${body.id}`,
          status: "running",
          is_progress: true,
          progress_value: 1,
          progress_max: 5,
          progress_message: "Downloading plugin bundle",
        });
        return HttpResponse.json({ job_id: jobId }, { status: 202 });
      }),
      http.get("/api/system/jobs", () =>
        HttpResponse.json({ data: systemJobs }),
      ),
    );

    const user = userEvent.setup();
    showPage();

    // Send first plugin install to background.
    await user.click(
      await screen.findByRole("button", {
        name: "Install AI Subtitle Translator",
      }),
    );
    const firstDialog = await dialogNamed("Install AI Subtitle Translator?");
    const firstConfirm = await within(firstDialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(firstConfirm).toBeEnabled());
    await user.click(firstConfirm);
    await user.click(
      await within(firstDialog).findByRole("button", {
        name: "Run in background",
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    const firstInstallBtn = screen.getByRole("button", {
      name: "Install AI Subtitle Translator",
    });
    expect(firstInstallBtn).toHaveAttribute("data-loading", "true");
    expect(firstInstallBtn).toBeDisabled();

    // Second card stays clickable so another install can also be queued in the background.
    const secondInstallBtn = screen.getByRole("button", {
      name: "Install Google Translate",
    });
    expect(secondInstallBtn).toBeEnabled();
    expect(secondInstallBtn).not.toHaveAttribute("data-loading", "true");

    await user.click(secondInstallBtn);
    const secondDialog = await dialogNamed("Install Google Translate?");
    const secondConfirm = await within(secondDialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(secondConfirm).toBeEnabled());
    await user.click(secondConfirm);
    await user.click(
      await within(secondDialog).findByRole("button", {
        name: "Run in background",
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    expect(
      screen.getByRole("button", { name: "Install AI Subtitle Translator" }),
    ).toHaveAttribute("data-loading", "true");
    expect(
      screen.getByRole("button", { name: "Install Google Translate" }),
    ).toHaveAttribute("data-loading", "true");

    // Completing the first job transitions it to Installed while the second keeps spinning.
    installed = [installedTranslator];
    systemJobs[0] = {
      ...systemJobs[0],
      status: "completed",
      progress_value: 5,
    };
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [...systemJobs],
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("button", {
          name: "Install AI Subtitle Translator",
        }),
      ).not.toBeInTheDocument(),
    );
    expect(
      screen.getByRole("button", { name: "Install Google Translate" }),
    ).toHaveAttribute("data-loading", "true");

    // Completing the second job finishes it cleanly.
    installed = [
      installedTranslator,
      installation(
        "google_translate",
        "translator",
        {},
        { name: "Google Translate" },
      ),
    ];
    systemJobs[1] = {
      ...systemJobs[1],
      status: "completed",
      progress_value: 5,
    };
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [...systemJobs],
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: "Install Google Translate" }),
      ).not.toBeInTheDocument(),
    );
  });

  it("shows a loading spinner on Install when an open install job already exists on load", async () => {
    jobs = [
      {
        id: "open-install",
        action: "install",
        state: "running",
        target_kind: "provider",
        target_id: "ai_translator",
      },
    ];
    showPage();
    const button = await screen.findByRole("button", {
      name: "Install AI Subtitle Translator",
    });
    await waitFor(() => expect(button).toHaveAttribute("data-loading", "true"));
    expect(button).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Install Google Translate" }),
    ).toBeEnabled();
  });

  it("shows a loading spinner on Update when an open stage_update job exists, but only disables for a repair job", async () => {
    current = catalog([aiTranslator, { ...googleTranslate, version: "1.1.0" }]);
    installed = [
      installedTranslator,
      installation(
        "google_translate",
        "translator",
        {},
        { name: "Google Translate", active_version: "1.0.0" },
      ),
    ];
    jobs = [
      {
        id: "open-update",
        action: "stage_update",
        state: "running",
        target_kind: "provider",
        target_id: "ai_translator",
      },
      {
        id: "open-repair",
        action: "repair",
        state: "running",
        target_kind: "provider",
        target_id: "google_translate",
      },
    ];
    showPage("?tab=updates");

    const updatingBtn = await screen.findByRole("button", {
      name: "Update AI Subtitle Translator to 2.0.0",
    });
    await waitFor(() =>
      expect(updatingBtn).toHaveAttribute("data-loading", "true"),
    );
    expect(updatingBtn).toBeDisabled();

    const repairingBtn = screen.getByRole("button", {
      name: "Update Google Translate to 1.1.0",
    });
    expect(repairingBtn).toBeDisabled();
    expect(repairingBtn).not.toHaveAttribute("data-loading", "true");
  });

  it("keeps the Update button spinning after Run in background until the update job finishes", async () => {
    installed = [installedTranslator];
    server.use(
      http.post("/api/plugins/updates/apply", async ({ request }) => {
        record("post", "apply", await request.json());
        return HttpResponse.json({ job_id: 950 }, { status: 202 });
      }),
      http.get("/api/system/jobs", () =>
        HttpResponse.json({
          data: [
            {
              job_id: 950,
              job_name: "Updating plugin AI Subtitle Translator",
              status: "running",
              is_progress: true,
              progress_value: 2,
              progress_max: 5,
              progress_message: "Staging update",
            },
          ],
        }),
      ),
    );

    const user = userEvent.setup();
    showPage("?tab=updates");
    await user.click(
      await screen.findByRole("button", {
        name: "Update AI Subtitle Translator to 2.0.0",
      }),
    );
    const dialog = await dialogNamed("Update AI Subtitle Translator?");
    const confirm = await within(dialog).findByRole("button", {
      name: "Update",
    });
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);
    await user.click(
      await within(dialog).findByRole("button", {
        name: "Run in background",
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    const updateBtn = screen.getByRole("button", {
      name: "Update AI Subtitle Translator to 2.0.0",
    });
    expect(updateBtn).toHaveAttribute("data-loading", "true");
    expect(updateBtn).toBeDisabled();

    installed = [{ ...installedTranslator, active_version: "2.0.0" }];
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [
        {
          job_id: 950,
          job_name: "Updating plugin AI Subtitle Translator",
          status: "completed",
          is_progress: true,
          progress_value: 5,
          progress_max: 5,
          progress_message: "Updated",
        },
      ],
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("button", {
          name: "Update AI Subtitle Translator to 2.0.0",
        }),
      ).not.toBeInTheDocument(),
    );
  });

  it("spins only the matching source card when two sources list the same plugin id", async () => {
    current = {
      sources: [officialSource, communitySource],
      entries: [aiTranslator, { ...lookalike, blocked_reason: undefined }],
    };
    server.use(
      http.post("/api/plugins/installations", async ({ request }) => {
        record("post", "install", await request.json());
        return HttpResponse.json({ job_id: 951 }, { status: 202 });
      }),
      http.get("/api/system/jobs", () =>
        HttpResponse.json({
          data: [
            {
              job_id: 951,
              job_name: "Installing plugin AI Subtitle Translator",
              status: "running",
              is_progress: true,
              progress_value: 1,
              progress_max: 5,
              progress_message: "Downloading",
            },
          ],
        }),
      ),
    );

    const user = userEvent.setup();
    showPage();
    const installButtons = await screen.findAllByRole("button", {
      name: "Install AI Subtitle Translator",
    });
    expect(installButtons).toHaveLength(2);

    await user.click(installButtons[0]);
    const dialog = await dialogNamed("Install AI Subtitle Translator?");
    const confirm = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);
    await user.click(
      await within(dialog).findByRole("button", {
        name: "Run in background",
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    const updatedButtons = screen.getAllByRole("button", {
      name: "Install AI Subtitle Translator",
    });
    expect(updatedButtons[0]).toHaveAttribute("data-loading", "true");
    expect(updatedButtons[0]).toBeDisabled();
    expect(updatedButtons[1]).not.toHaveAttribute("data-loading", "true");
    expect(updatedButtons[1]).toBeDisabled();

    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [
        {
          job_id: 951,
          job_name: "Installing plugin AI Subtitle Translator",
          status: "completed",
          is_progress: true,
          progress_value: 5,
          progress_max: 5,
          progress_message: "Installed",
        },
      ],
    );
    await waitFor(() =>
      expect(updatedButtons[0]).not.toHaveAttribute("data-loading", "true"),
    );
  });
});

describe("a page that cannot load", () => {
  it("says so, with a way to try again", async () => {
    server.use(
      http.get(
        "/api/plugins/catalog",
        () => new HttpResponse(null, { status: 500 }),
      ),
    );
    showPage();
    expect(
      await screen.findByText("The Plugin Hub could not be loaded"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
  });
});

describe("a first install that failed", () => {
  const failed = installation(
    "ai_translator",
    "translator",
    {},
    {
      name: "AI Subtitle Translator",
      state: "failed",
      active_version: null,
      last_error: "Your proxy blocked the download.",
    },
  );

  it("is not shown as installed, says why, and offers the install again, on both tabs", async () => {
    installed = [failed];
    const user = userEvent.setup();
    showPage();
    expect(
      await screen.findByRole("button", {
        name: "Install AI Subtitle Translator",
      }),
    ).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Installed" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeVisible();
    expect(screen.getByText("Your proxy blocked the download.")).toBeVisible();
    await user.click(screen.getByRole("tab", { name: "Installed" }));
    expect(
      await screen.findByRole("button", {
        name: "Install AI Subtitle Translator",
      }),
    ).toBeEnabled();
  });

  it("goes through the consent dialog and sends the digest when it is tried again", async () => {
    installed = [failed];
    const user = userEvent.setup();
    showPage("?tab=installed");
    await user.click(
      await screen.findByRole("button", {
        name: "Install AI Subtitle Translator",
      }),
    );
    const dialog = await dialogNamed("Install AI Subtitle Translator?");
    const confirm = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);
    await waitFor(() =>
      expect(calls.map((call) => call.path)).toContain("install"),
    );
    expect(calls.at(-1)?.body).toEqual({
      source: "official_plugins",
      id: "ai_translator",
      version: "2.0.0",
      consent: "sha256:aaaa",
    });
  });

  it("does not make the plugin it was meant to extend look needed", async () => {
    installed = [
      installedTranslator,
      { ...installedBackend, state: "failed", active_version: null },
    ];
    showPage("?tab=installed");
    await card("AI Subtitle Translator");
    expect(screen.queryByText(/Needed by/)).not.toBeInTheDocument();
  });
});

describe("the Updates tab under a type filter", () => {
  it("says there are none for this type, and that others have some", async () => {
    installed = [installedTranslator];
    showPage("?tab=updates&type=service");
    expect(await screen.findByText("No updates for this type")).toBeVisible();
    expect(
      screen.getByText(/1 update is waiting for other types/),
    ).toBeVisible();
  });

  it("holds the other Update buttons while one update goes ahead on its own", async () => {
    installed = [
      installedTranslator,
      installation(
        "google_translate",
        "translator",
        {},
        { name: "Google Translate" },
      ),
    ];
    current = catalog([aiTranslator, { ...googleTranslate, version: "1.1.0" }]);
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => (release = resolve));
    server.use(
      http.get("/api/plugins/updates/consent", () =>
        HttpResponse.json(quietDelta),
      ),
      http.post("/api/plugins/updates/apply", async () => {
        await held;
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );
    const user = userEvent.setup();
    showPage("?tab=updates");
    await user.click(
      await screen.findByRole("button", {
        name: "Update AI Subtitle Translator to 2.0.0",
      }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", {
          name: "Update Google Translate to 1.1.0",
        }),
      ).toBeDisabled(),
    );
    release();
    await waitFor(() =>
      expect(
        screen.getByRole("button", {
          name: "Update Google Translate to 1.1.0",
        }),
      ).toBeEnabled(),
    );
  });
});

describe("updates waiting for a restart, and the restart prompt", () => {
  const staged: PluginInstallation = {
    ...installedTranslator,
    state: "staged",
    active_version: "1.0.0",
    staged_version: "2.0.0",
    needs_restart: true,
  };

  it("counts a staged update with the ones on offer, and keeps it on the Updates tab until the restart", async () => {
    installed = [staged];
    showPage();
    const tab = await screen.findByRole("tab", { name: /Updates/ });
    expect(await within(tab).findByLabelText("1 pending update")).toBeVisible();
    await userEvent.click(tab);
    expect(
      await screen.findByRole("heading", { name: "Awaiting restart" }),
    ).toBeVisible();
    expect(screen.getAllByText("Awaiting restart").length).toBeGreaterThan(1);
    // Nothing is offered on top of it, and the tab does not claim everything is current.
    expect(
      screen.queryByRole("button", { name: /^Update / }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("Everything is up to date"),
    ).not.toBeInTheDocument();
  });

  it("raises the restart prompt from the field alone, and drops it when the field goes", async () => {
    installed = [{ ...installedTranslator, needs_restart: true }];
    showPage("?tab=installed");
    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent(
      "1 plugin change is waiting for a restart.",
    );
    expect(
      within(banner).getByRole("button", { name: "Restart Bazarr now" }),
    ).toBeEnabled();
    installed = [{ ...installedTranslator, needs_restart: false }];
    await queryClient.invalidateQueries();
    await waitFor(() =>
      expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
    );
  });

  it("lets a revoked running release be updated or removed before the restart that stops it", async () => {
    installed = [
      {
        ...installedTranslator,
        needs_restart: true,
        revoked: true,
        revoked_reason:
          "Version 1.0.0 was revoked. Restart Bazarr+ to stop it.",
      },
    ];
    showPage("?tab=updates");
    // The restart prompt stays, and so do the way out of it: the update and the removal.
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "waiting for a restart",
    );
    expect(
      await screen.findByRole("button", {
        name: "Update AI Subtitle Translator to 2.0.0",
      }),
    ).toBeEnabled();
    expect(screen.queryByText("Awaiting restart")).not.toBeInTheDocument();
    expect(screen.getByText(/Restart Bazarr\+ to stop it/)).toBeVisible();
    await userEvent.click(
      screen.getByRole("button", {
        name: "AI Subtitle Translator actions",
      }),
    );
    expect(
      screen.queryByText("Restart Bazarr+ to finish the change in progress."),
    ).not.toBeInTheDocument();
  });

  it("still waits for the restart when the release is revoked and an update is already staged", async () => {
    installed = [{ ...staged, revoked: true, revoked_reason: "Revoked." }];
    showPage("?tab=installed");
    await card("AI Subtitle Translator");
    expect(screen.getAllByText("Awaiting restart").length).toBeGreaterThan(0);
    expect(
      screen.queryByRole("button", { name: /^Update / }),
    ).not.toBeInTheDocument();
  });

  it("shows no restart prompt for a change the server does not say needs one, whatever else the row holds", async () => {
    installed = [
      {
        ...installedTranslator,
        state: "staged",
        active_version: null,
        staged_version: "2.0.0",
        pending_restart: true,
      } as unknown as PluginInstallation,
    ];
    showPage("?tab=installed");
    await card("AI Subtitle Translator");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("Awaiting restart")).not.toBeInTheDocument();
  });
});

describe("the Activity tab's failure copy", () => {
  it("says what went wrong and what to do next, never the raw error", async () => {
    jobs = [
      {
        id: "9",
        action: "install",
        state: "failed",
        target_kind: "provider",
        target_id: "ai_translator",
        target_name: "AI Subtitle Translator",
        message: "Install failed",
        error: "pip install failed: proxy tunnel returned 407",
        created_at: "2026-11-16T12:00:00Z",
      },
    ];
    const user = userEvent.setup();
    showPage("?tab=activity");
    await user.click(await screen.findByText("Install failed"));
    expect(
      await screen.findByText("Your proxy blocked the download."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Check the proxy setting in Settings > General."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/pip install failed/)).not.toBeInTheDocument();
  });
});

describe("the two states an update can wait in", () => {
  it("marks an update on offer that needs the person's consent, and none that does not", async () => {
    installed = [installedTranslator];
    showPage("?tab=updates");
    expect(await screen.findByText("Needs your consent")).toBeVisible();
    expect(
      screen.getByText(/1 available, 1 that needs your consent/),
    ).toBeVisible();
    expect(screen.queryByText(/awaiting restart/)).not.toBeInTheDocument();
  });

  it("does not mark an update whose summary adds nothing", async () => {
    server.use(
      http.get("/api/plugins/updates/consent", () =>
        HttpResponse.json(quietDelta),
      ),
    );
    installed = [installedTranslator];
    showPage("?tab=updates");
    expect(
      await screen.findByRole("button", {
        name: "Update AI Subtitle Translator to 2.0.0",
      }),
    ).toBeVisible();
    expect(screen.queryByText("Needs your consent")).not.toBeInTheDocument();
    expect(screen.getByText(/^1 available\./)).toBeVisible();
  });

  it("keeps a staged update as awaiting restart, never as needing consent", async () => {
    installed = [
      {
        ...installedTranslator,
        state: "staged",
        staged_version: "2.0.0",
        needs_restart: true,
      },
    ];
    showPage("?tab=updates");
    expect(
      await screen.findByRole("heading", { name: "Awaiting restart" }),
    ).toBeVisible();
    expect(screen.queryByText("Needs your consent")).not.toBeInTheDocument();
    expect(screen.getByText(/0 available, 1 awaiting restart/)).toBeVisible();
  });
});

describe("a plugin that is being removed while Bazarr+ runs", () => {
  it("says Removing on its card, offers no update and disables every action", async () => {
    installed = [
      {
        ...installedTranslator,
        state: "removed",
        needs_restart: false,
      },
    ];
    current = catalog([aiTranslator]);
    showPage("?tab=marketplace");

    expect((await screen.findAllByText("Removing")).length).toBeGreaterThan(0);
    expect(
      screen.queryByRole("button", {
        name: /Update AI Subtitle Translator/,
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Installed" }),
    ).not.toBeInTheDocument();
    await userEvent.click(
      await screen.findByRole("button", {
        name: "AI Subtitle Translator actions",
      }),
    );
    for (const name of [/Turn off/, /Repair/, /Remove/]) {
      expect(
        await screen.findByRole("menuitem", { name, hidden: true }),
      ).toHaveAttribute("aria-disabled", "true");
    }
  });
});

describe("official catalog channel and sources controls", () => {
  it("switches between Stable and Beta and opens the Sources drawer", async () => {
    server.use(
      http.patch("/api/plugins/catalog/sources/:name", async ({ request }) => {
        const body = (await request.json()) as { dev_ref?: string | null };
        record("patch", "source", body);
        current = {
          ...current,
          sources: current.sources.map((item) =>
            item.id === "official_plugins"
              ? {
                  ...item,
                  dev_ref: body.dev_ref ?? null,
                  catalog_channel: body.dev_ref === "beta" ? "beta" : "main",
                }
              : item,
          ),
        };
        return HttpResponse.json(current.sources[0]);
      }),
    );

    showPage();
    expect(
      await screen.findByRole("button", { name: "Sources" }),
    ).toBeVisible();
    await userEvent.click(screen.getByRole("radio", { name: "Beta" }));
    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "patch",
        path: "source",
        body: { dev_ref: "beta" },
      }),
    );

    await userEvent.click(screen.getByRole("button", { name: "Sources" }));
    expect(await dialogNamed("Catalog sources")).toBeVisible();
  });

  it("scopes the Sources drawer to plugins, omits official remove actions, and excludes removed/provider installs from usage", async () => {
    installed = [
      installation(
        "community_translator",
        "translator",
        {},
        { source_id: "community", source_name: "Community", state: "active" },
      ),
      installation(
        "removed_translator",
        "translator",
        {},
        { source_id: "community", source_name: "Community", state: "removed" },
      ),
      installation(
        "community_provider",
        "subtitle_provider",
        {},
        { source_id: "community", source_name: "Community", state: "active" },
      ),
    ];
    const confirmMessages: string[] = [];
    const confirmSpy = vi
      .spyOn(window, "confirm")
      .mockImplementation((msg?: string) => {
        confirmMessages.push(msg ?? "");
        return true;
      });
    server.use(
      http.post("/api/plugins/catalog/sources", async ({ request }) => {
        record("post", "plugin-source", await request.json());
        return HttpResponse.json({ id: "extra", name: "extra" });
      }),
      http.delete("/api/plugins/catalog/sources/:name", ({ params }) => {
        record("delete", "plugin-source", params.name);
        return new HttpResponse(null, { status: 204 });
      }),
      http.post("/api/plugins/catalog/refresh", () => {
        record("post", "plugin-refresh");
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );

    try {
      showPage();
      await userEvent.click(
        await screen.findByRole("button", { name: "Sources" }),
      );
      const drawer = await dialogNamed("Catalog sources");
      expect(
        within(drawer).getByText(/discover community-maintained plugins/i),
      ).toBeVisible();
      expect(
        within(drawer).queryByRole("button", { name: "Actions for Official" }),
      ).not.toBeInTheDocument();

      await userEvent.click(
        within(drawer).getByRole("button", { name: "Refresh all" }),
      );
      await waitFor(() =>
        expect(calls).toContainEqual({
          method: "post",
          path: "plugin-refresh",
          body: null,
        }),
      );

      await userEvent.type(
        within(drawer).getByLabelText("GitHub catalog URL"),
        "https://github.com/example/plugin-repo/blob/main/catalog.json",
      );
      await userEvent.click(
        within(drawer).getByRole("button", { name: "Add source" }),
      );
      await waitFor(() =>
        expect(calls).toContainEqual({
          method: "post",
          path: "plugin-source",
          body: {
            name: "example/plugin-repo",
            url: "https://github.com/example/plugin-repo/blob/main/catalog.json",
          },
        }),
      );

      await userEvent.click(
        within(drawer).getByRole("button", { name: "Actions for Community" }),
      );
      await userEvent.click(
        await screen.findByRole("menuitem", { name: "Remove source" }),
      );
      expect(confirmMessages).toEqual([
        'Remove "Community"? 1 installed plugin stays but will no longer receive updates from this source.',
      ]);
      await waitFor(() =>
        expect(calls).toContainEqual({
          method: "delete",
          path: "plugin-source",
          body: "Community",
        }),
      );
    } finally {
      confirmSpy.mockRestore();
    }
  });

  it("links unavailable managed container services to the setup guide", async () => {
    current = catalog([
      {
        ...flaresolverr,
        blocked_reason:
          "needs the oci daemon runtime, which this Bazarr+ does not provide",
      },
    ]);
    showPage("?type=service");
    const link = await screen.findByRole("link", {
      name: "Managed container setup guide",
    });
    expect(link).toHaveAttribute(
      "href",
      "https://lavx.github.io/bazarr/guides/managed-services.html",
    );
  });

  it("shows Local package metadata for local installations and opens consent flow on zip upload", async () => {
    const file = new File(["zip-bytes"], "custom-translator.zip", {
      type: "application/zip",
    });
    const localSummary = {
      ...installSummary,
      plugin: {
        id: "local_translator",
        name: "Local Translator",
        version: "1.0.0",
        kind: "translator",
      },
      members: [
        {
          ...installSummary.members[0],
          id: "local_translator",
          name: "Local Translator",
          version: "1.0.0",
          source: {
            id: null,
            name: "Local package",
            official: false,
            trusted: false,
            local: true,
          },
        },
      ],
      digest: "sha256:hub-local",
    };
    installed = [
      installation(
        "local_translator",
        "translator",
        { name: "Local Translator" },
        {
          name: "Local Translator",
          origin: "local",
          source_id: null,
          source_name: null,
          trusted: false,
          source_bound: false,
        },
      ),
    ];
    server.use(
      http.post("/api/plugins/installations/local/consent", () =>
        HttpResponse.json(localSummary),
      ),
      http.post("/api/plugins/installations/local", async ({ request }) => {
        const body = await request.text();
        record("post", "local-install", {
          hasDigest: body.includes("sha256:hub-local"),
        });
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );

    const user = userEvent.setup();
    showPage("?tab=installed");
    expect(await screen.findByText(/v.*Local package/)).toBeVisible();
    await user.click(screen.getByRole("tab", { name: "Marketplace" }));
    const panel = await screen.findByRole("tabpanel", { name: /Marketplace/i });
    // The package picker is a hidden native file input behind the button.
    // eslint-disable-next-line testing-library/no-node-access
    const input = panel.querySelector<HTMLInputElement>('input[type="file"]');
    expect(input).not.toBeNull();
    await user.upload(input!, file);
    const dialog = await dialogNamed("Install custom-translator?");
    const confirm = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);
    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "post",
        path: "local-install",
        body: { hasDigest: true },
      }),
    );
  });
});

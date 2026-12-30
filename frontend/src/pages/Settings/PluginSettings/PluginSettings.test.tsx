/* eslint-disable camelcase -- transport field names match backend API. */
import { createMemoryRouter, RouterProvider } from "react-router";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import type {
  LinkedServices,
  PluginObjectRow,
  PluginSettingsData,
  PluginSettingsPageSchema,
} from "@/apis/raw/pluginSettings";
import PluginSettingsView from "@/pages/Settings/PluginSettings";
import {
  initialConfig,
  isEmpty,
  matchesWhen,
} from "@/pages/Settings/PluginSettings/schema";
import { AllProviders } from "@/providers";
import { useRoutes } from "@/Router";
import type { CustomRouteObject } from "@/Router/type";
import { customRender, rawRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";

const PLUGIN = "acme_transcriber";

const ACME_PAGE: PluginSettingsPageSchema = {
  slug: "acme",
  title: "Acme Transcriber",
  description: "Speech to text by Acme.",
  test_action: { label: "Test Acme", op: "test" },
  service_capability: "acme_gpu.v1",
  service_field: "service_id",
  service_mode_field: "mode",
  service_mode_value: "managed",
  origin_field: "endpoint",
  sections: [
    {
      id: "engine",
      title: "Engine",
      description: "Choose where Acme runs.",
      fields: [
        {
          key: "mode",
          type: "choice",
          label: "Run Mode",
          default: "local",
          options: [
            { value: "local", label: "On this box" },
            { value: "remote", label: "Remote server" },
            { value: "managed", label: "Managed container" },
          ],
        },
        {
          key: "service_id",
          type: "service_picker",
          label: "Container Service",
          visible_when: { mode: ["managed"] },
        },
        {
          key: "endpoint",
          type: "text",
          label: "Server URL",
          required: true,
          visible_when: { mode: ["remote"] },
        },
        {
          key: "api_key",
          type: "secret",
          label: "Access Token",
          origin_bound_secret: true,
          visible_when: { mode: ["remote"] },
        },
      ],
    },
    {
      id: "model",
      title: "Model",
      fields: [
        {
          key: "model",
          type: "model_picker",
          label: "Local Model",
          default: "tiny",
          options: [
            { value: "tiny", label: "Tiny" },
            { value: "base", label: "Base" },
          ],
          options_op: "options",
          download_action: "download_model",
          delete_action: "delete_model",
          visible_when: { mode: ["local"] },
        },
        {
          key: "model",
          type: "model_picker",
          label: "Remote Model",
          free_text: true,
          default: "acme-1",
          options: [{ value: "acme-1", label: "acme-1" }],
          options_op: "options",
          visible_when: { mode: ["remote", "managed"] },
        },
        {
          key: "threads",
          type: "integer",
          label: "Threads",
          min: 0,
          max: 16,
          default: 0,
        },
        {
          key: "temperature",
          type: "number",
          label: "Temperature",
          min: 0,
          max: 1,
          step: 0.1,
          default: 0,
        },
        { key: "vad", type: "toggle", label: "Skip Silence", default: true },
        { key: "prompt", type: "textarea", label: "Prompt Hint" },
      ],
    },
  ],
  actions: [
    { id: "download_model", op: "download_model", label: "Download Model" },
    { id: "delete_model", op: "delete_model", label: "Delete Model" },
    {
      id: "fetch_vad",
      op: "download_model",
      label: "Fetch Silence Model",
      section: "model",
      params: { model: "vad" },
      visible_when: { mode: ["local"], vad: true },
    },
    {
      id: "import_model",
      op: "download_model",
      label: "Import Model",
      section: "model",
      inputs: [
        {
          key: "url",
          label: "Model URL",
          required: true,
          pattern: "^https://",
        },
        { key: "name", label: "Model Name" },
      ],
      result_field: "model",
      visible_when: { mode: ["local"] },
    },
  ],
};

function payload(
  overrides: Partial<PluginSettingsData> = {},
): PluginSettingsData {
  return {
    plugin_id: PLUGIN,
    name: "Acme Transcriber",
    kind: "transcriber",
    installed: true,
    enabled: true,
    available: true,
    configured: true,
    reason: "",
    version: "1.2.0",
    settings_page: ACME_PAGE,
    config: { mode: "local", model: "tiny", threads: 0, temperature: 0 },
    secrets_configured: { api_key: false },
    linked_services: null,
    host_flags: {
      title: "Automatic Fallback",
      flags: [
        {
          key: "use_fallback",
          label: "Use Acme as Fallback",
          description: "Runs when no provider matches.",
          value: false,
        },
        {
          key: "use_fallback_series",
          label: "Also for Single Series Searches",
          value: false,
          visible_when: { use_fallback: true },
        },
      ],
    },
    ...overrides,
  };
}

const settingsUrl = `/api/plugins/${PLUGIN}/settings`;
const actionUrl = (id: string) => `/api/plugins/${PLUGIN}/actions/${id}`;

async function chooseOption(
  user: ReturnType<typeof userEvent.setup>,
  label: RegExp,
  option: RegExp,
) {
  await user.click(await screen.findByRole("combobox", { name: label }));
  const listbox = await screen.findByRole("listbox");
  await user.click(within(listbox).getByText(option));
}

function SettingsRoutesObserver() {
  const [{ children }] = useRoutes();
  const top: CustomRouteObject[] = children ?? [];
  const settings = top.find((route) => route.path === "settings");
  const { children: settingsChildren = [] } = settings ?? {};
  const visible = settingsChildren.filter(
    (route: CustomRouteObject) => !route.hidden,
  );
  return (
    <span data-testid="visible-settings">
      {visible
        .map((route: CustomRouteObject) => `${route.path}=${route.name}`)
        .join(",")}
    </span>
  );
}

describe("Schema-driven plugin settings", () => {
  beforeEach(() => {
    server.use(
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
    );
  });

  it("lists every plugin settings page in the Settings menu", async () => {
    server.use(
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
      http.get("/api/badges", () => HttpResponse.json({})),
      http.get("/api/plugins/settings-pages", () =>
        HttpResponse.json({
          data: [
            {
              plugin_id: PLUGIN,
              slug: "acme",
              title: "Acme Transcriber",
              kind: "transcriber",
              enabled: true,
              available: true,
              version: "1.2.0",
              route: `/settings/plugins/${PLUGIN}`,
            },
          ],
        }),
      ),
    );

    rawRender(
      <AllProviders>
        <SettingsRoutesObserver />
      </AllProviders>,
    );

    await waitFor(() => {
      const visible =
        screen.getByTestId("visible-settings").textContent?.split(",") ?? [];
      const subtitles = visible.indexOf("subtitles=Subtitles");
      expect(subtitles).toBeGreaterThan(-1);
      expect(visible[subtitles + 1]).toBe(`plugins/${PLUGIN}=Acme Transcriber`);
    });
  });

  it("redirects /settings/plugins to /plugin-hub while keeping /settings/plugins/:pluginId", async () => {
    server.use(
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
      http.get("/api/badges", () => HttpResponse.json({})),
    );
    function PluginsIndexProbe() {
      const [{ children }] = useRoutes();
      const top: CustomRouteObject[] = children ?? [];
      const settings = top.find((route) => route.path === "settings");
      const { children: settingsChildren = [] } = settings ?? {};
      const pluginsRoute = settingsChildren.find(
        (route: CustomRouteObject) => route.path === "plugins",
      ) as CustomRouteObject | undefined;
      const router = createMemoryRouter(
        [
          {
            path: "/settings/plugins",
            element: pluginsRoute?.element ?? <span>Missing</span>,
          },
          {
            path: "/settings/plugins/:pluginId",
            element: <span>Plugin Detail</span>,
          },
          { path: "/plugin-hub", element: <span>Plugin Hub Page</span> },
        ],
        { initialEntries: ["/settings/plugins"] },
      );
      return (
        <>
          {pluginsRoute?.hidden && <span>Hidden</span>}
          <RouterProvider router={router} />
        </>
      );
    }
    rawRender(
      <AllProviders>
        <PluginsIndexProbe />
      </AllProviders>,
    );
    expect(await screen.findByText("Plugin Hub Page")).toBeVisible();
    expect(screen.getByText("Hidden")).toBeInTheDocument();
  });

  it("shows an install prompt when the plugin is not installed", async () => {
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json(
          { message: "Plugin not installed", code: "not_found" },
          { status: 404 },
        ),
      ),
    );

    customRender(<PluginSettingsView pluginId={PLUGIN} />);
    expect(await screen.findByText(/Plugin Not Installed/i)).toBeVisible();
    expect(
      screen.getByRole("link", { name: /Open Plugin Hub/i }),
    ).toHaveAttribute("href", "/plugin-hub");
  });

  it("shows No Settings Page linking to Subtitle Hub for an installed subtitle provider", async () => {
    server.use(
      http.get("/api/plugins/workflow_provider/settings", () =>
        HttpResponse.json(
          { message: "This plugin has no settings page.", code: "not_found" },
          { status: 404 },
        ),
      ),
      http.get("/api/plugins/installations/workflow_provider", () =>
        HttpResponse.json({
          provider_id: "workflow_provider",
          name: "Workflow Provider",
          kind: "subtitle_provider",
          state: "active",
        }),
      ),
    );

    customRender(<PluginSettingsView pluginId="workflow_provider" />);
    expect(await screen.findByText("No Settings Page")).toBeVisible();
    expect(
      screen.getByRole("heading", { name: "Workflow Provider" }),
    ).toBeVisible();
    expect(screen.queryByText(/Plugin Not Installed/i)).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Open Subtitle Hub" }),
    ).toHaveAttribute("href", "/subtitle-hub");
  });

  it("shows No Settings Page linking to Plugin Hub for an installed plugin without settings", async () => {
    server.use(
      http.get("/api/plugins/sample_ext/settings", () =>
        HttpResponse.json(
          { message: "This plugin has no settings page.", code: "not_found" },
          { status: 404 },
        ),
      ),
      http.get("/api/plugins/installations/sample_ext", () =>
        HttpResponse.json({
          provider_id: "sample_ext",
          name: "Sample Extension",
          kind: "extension",
          state: "active",
        }),
      ),
    );

    customRender(<PluginSettingsView pluginId="sample_ext" />);
    expect(await screen.findByText("No Settings Page")).toBeVisible();
    expect(
      screen.getByRole("heading", { name: "Sample Extension" }),
    ).toBeVisible();
    expect(screen.queryByText(/Plugin Not Installed/i)).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Open Plugin Hub" }),
    ).toHaveAttribute("href", "/plugin-hub?tab=installed&type=extension");
  });

  it("still shows No Settings Page when settings returns code no_settings_page and installation lookup fails", async () => {
    server.use(
      http.get("/api/plugins/sample_ext/settings", () =>
        HttpResponse.json(
          {
            message: "This plugin has no settings page.",
            code: "no_settings_page",
          },
          { status: 404 },
        ),
      ),
      http.get(
        "/api/plugins/installations/sample_ext",
        () => new HttpResponse(null, { status: 500 }),
      ),
    );

    customRender(<PluginSettingsView pluginId="sample_ext" />);
    expect(await screen.findByText("No Settings Page")).toBeVisible();
    expect(screen.queryByText(/Plugin Not Installed/i)).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Open Plugin Hub" }),
    ).toHaveAttribute("href", "/plugin-hub?tab=installed");
  });

  it("treats an installation with state removed as not installed", async () => {
    server.use(
      http.get("/api/plugins/sample_ext/settings", () =>
        HttpResponse.json(
          { message: "Plugin not found.", code: "not_found" },
          { status: 404 },
        ),
      ),
      http.get("/api/plugins/installations/sample_ext", () =>
        HttpResponse.json({
          provider_id: "sample_ext",
          name: "Sample Extension",
          kind: "extension",
          state: "removed",
        }),
      ),
    );

    customRender(<PluginSettingsView pluginId="sample_ext" />);
    expect(await screen.findByText(/Plugin Not Installed/i)).toBeVisible();
    expect(screen.queryByText("No Settings Page")).not.toBeInTheDocument();
  });

  it("shows an error with retry instead of Plugin Not Installed when installation lookup fails with a non-404 status", async () => {
    let attempts = 0;
    server.use(
      http.get("/api/plugins/sample_ext/settings", () =>
        HttpResponse.json(
          { message: "Plugin not found.", code: "not_found" },
          { status: 404 },
        ),
      ),
      http.get("/api/plugins/installations/sample_ext", () => {
        attempts += 1;
        if (attempts === 1) {
          return new HttpResponse(null, { status: 503 });
        }
        return HttpResponse.json({
          provider_id: "sample_ext",
          name: "Sample Extension",
          kind: "extension",
          state: "active",
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId="sample_ext" />);
    expect(
      await screen.findByText("Could Not Load Plugin Settings"),
    ).toBeVisible();
    expect(
      screen.getByText(/Could not verify whether sample_ext is installed\./),
    ).toBeVisible();
    expect(screen.queryByText(/Plugin Not Installed/i)).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No Settings Page")).toBeVisible();
  });

  it("renders declared fields, follows visible_when, and saves config, secrets and host flags", async () => {
    const saved: Array<Record<string, unknown>> = [];
    server.use(
      http.get(settingsUrl, () => HttpResponse.json({ data: payload() })),
      http.post(settingsUrl, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        saved.push(body);
        return HttpResponse.json({ data: payload() });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    expect(
      await screen.findByRole("heading", { name: "Acme Transcriber" }),
    ).toBeVisible();
    expect(screen.getByText("v1.2.0")).toBeVisible();
    expect(screen.getByText("Ready")).toBeVisible();
    expect(
      screen.getByRole("link", { name: /Manage in Plugin Hub/i }),
    ).toHaveAttribute("href", "/plugin-hub?tab=installed&type=transcriber");
    expect(screen.getByText("Choose where Acme runs.")).toBeVisible();
    expect(screen.getByRole("combobox", { name: /Local Model/i })).toHaveValue(
      "Tiny",
    );
    expect(screen.getByLabelText("Threads")).toBeVisible();
    expect(screen.getByLabelText("Temperature")).toBeVisible();
    expect(screen.getByLabelText("Skip Silence")).toBeChecked();
    expect(screen.getByLabelText("Prompt Hint")).toBeVisible();
    expect(screen.queryByLabelText(/Server URL/i)).not.toBeInTheDocument();
    expect(
      screen.queryByLabelText(/Also for Single Series Searches/i),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Save$/i })).toBeDisabled();

    await chooseOption(user, /Run Mode/i, /Remote server/i);

    const endpoint = await screen.findByLabelText(/Server URL/i);
    expect(
      screen.queryByRole("combobox", { name: /Local Model/i }),
    ).not.toBeInTheDocument();
    // The local model only belongs to the hidden picker, so the remote picker starts at its default.
    const remoteModelInput = screen.getByRole("combobox", {
      name: /Remote Model/i,
    });
    expect(remoteModelInput).toHaveValue("acme-1");
    expect(remoteModelInput).toHaveAttribute(
      "placeholder",
      "Select or type a model",
    );
    await user.click(remoteModelInput);
    expect(await screen.findByRole("option", { name: "acme-1" })).toBeVisible();
    await user.keyboard("{Escape}");
    expect(screen.getByRole("button", { name: /Test Acme/i })).toBeDisabled();

    await user.type(endpoint, "https://acme.example");
    await user.type(screen.getByLabelText(/Access Token/i), "secret-token");
    await user.click(screen.getByLabelText(/Use Acme as Fallback/i));
    await user.click(
      await screen.findByLabelText(/Also for Single Series Searches/i),
    );
    expect(screen.getByRole("button", { name: /Test Acme/i })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: /^Save$/i }));
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(saved[0]).toEqual({
      config: expect.objectContaining({
        mode: "remote",
        endpoint: "https://acme.example",
        model: "acme-1",
        vad: true,
      }),
      secrets: { api_key: "secret-token" },
      clear_secrets: [],
      host_flags: { use_fallback: true, use_fallback_series: true },
    });
  });

  it("clears a stored secret and warns when its origin changes", async () => {
    const saved: Array<Record<string, unknown>> = [];
    const remote = payload({
      config: { mode: "remote", endpoint: "https://a.example", model: "x" },
      secrets_configured: { api_key: true },
    });
    server.use(
      http.get(settingsUrl, () => HttpResponse.json({ data: remote })),
      http.post(settingsUrl, async ({ request }) => {
        saved.push((await request.json()) as Record<string, unknown>);
        return HttpResponse.json({ data: remote });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    const token = await screen.findByLabelText(/Access Token/i);
    expect(token).toHaveAttribute(
      "placeholder",
      "Stored securely (enter a new value to replace)",
    );
    expect(
      screen.getByLabelText(/Remote Model/i, { selector: "input" }),
    ).toHaveValue("x");

    const endpointInput = screen.getByLabelText(/Server URL/i);
    // Changing only the path keeps the same origin, so the secret is not cleared.
    await user.type(endpointInput, "/v2");
    expect(
      screen.queryByText(
        /stored value is cleared on save because Server URL changed/i,
      ),
    ).not.toBeInTheDocument();

    // Changing the host changes the origin, triggering the origin-bound secret warning.
    await user.clear(endpointInput);
    await user.type(endpointInput, "https://b.example");
    expect(
      await screen.findByText(
        /stored value is cleared on save because Server URL changed/i,
      ),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: /^Clear$/i }));
    expect(
      screen.getByText(/stored value will be removed when you save/i),
    ).toBeVisible();
    await user.click(screen.getByRole("button", { name: /^Save$/i }));
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(saved[0]).toMatchObject({
      secrets: {},
      clear_secrets: ["api_key"],
    });
  });

  it("tests the draft and shows structured diagnostics", async () => {
    const tested: Array<Record<string, unknown>> = [];
    server.use(
      http.get(settingsUrl, () => HttpResponse.json({ data: payload() })),
      http.post(`/api/plugins/${PLUGIN}/test`, async ({ request }) => {
        tested.push((await request.json()) as Record<string, unknown>);
        return HttpResponse.json({
          data: {
            ok: true,
            server: "Acme Engine 3",
            message: "Acme is ready.",
            latency_ms: 12,
            details: [
              { label: "ffmpeg", value: "ffmpeg 7.1" },
              { label: "Threads", value: "8" },
            ],
          },
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    await user.click(await screen.findByRole("button", { name: /Test Acme/i }));
    expect(await screen.findByText("Acme is ready.")).toBeVisible();
    expect(screen.getByText("Acme Engine 3")).toBeVisible();
    expect(screen.getByText("Latency: 12 ms")).toBeVisible();
    expect(screen.getByText("ffmpeg: ffmpeg 7.1")).toBeVisible();
    expect(tested[0]).toMatchObject({
      config: expect.objectContaining({ mode: "local", model: "tiny" }),
      clear_secrets: [],
    });
  });

  it("reports a failed test inline", async () => {
    server.use(
      http.get(settingsUrl, () => HttpResponse.json({ data: payload() })),
      http.post(`/api/plugins/${PLUGIN}/test`, () =>
        HttpResponse.json(
          { message: "Engine binary missing." },
          { status: 400 },
        ),
      ),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    await user.click(await screen.findByRole("button", { name: /Test Acme/i }));
    expect(await screen.findByText("Test Acme Failed")).toBeVisible();
    expect(screen.getByText("Engine binary missing.")).toBeVisible();
  });

  it("fetches live options, downloads and deletes a model, and runs section actions", async () => {
    const downloaded = new Set<string>();
    const optionCalls: Array<Record<string, unknown>> = [];
    const actionCalls: Array<{ id: string; body: Record<string, unknown> }> =
      [];
    server.use(
      http.get(settingsUrl, () => HttpResponse.json({ data: payload() })),
      http.post(`/api/plugins/${PLUGIN}/options`, async ({ request }) => {
        optionCalls.push((await request.json()) as Record<string, unknown>);
        return HttpResponse.json({
          data: [
            {
              value: "tiny",
              label: "Tiny (75 MB)",
              downloaded: downloaded.has("tiny"),
              size_bytes: downloaded.has("tiny") ? 75 * 1024 * 1024 : null,
            },
            { value: "custom/mine", label: "custom/mine", custom: true },
          ],
        });
      }),
      http.post(actionUrl(":actionId"), async ({ request, params }) => {
        const id = String(params.actionId);
        const body = (await request.json()) as Record<string, unknown>;
        actionCalls.push({ id, body });
        if (id === "download_model") {
          downloaded.add(String(body.value));
          return HttpResponse.json({
            data: { ok: true, value: body.value, size_bytes: 75 * 1024 * 1024 },
          });
        }
        if (id === "delete_model") {
          downloaded.delete(String(body.value));
          return HttpResponse.json({ data: { ok: true } });
        }
        if (id === "import_model") {
          return HttpResponse.json({
            data: { ok: true, value: "custom/mine", message: "Imported." },
          });
        }
        return HttpResponse.json({ data: { ok: true, message: "VAD ready." } });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    await user.click(await screen.findByRole("button", { name: /^Fetch$/i }));
    await waitFor(() => expect(optionCalls).toHaveLength(1));
    expect(optionCalls[0]).toMatchObject({
      field: "model",
      config: expect.objectContaining({ mode: "local" }),
    });
    expect(
      await screen.findByRole("combobox", { name: /Local Model/i }),
    ).toHaveValue("Tiny (75 MB)");

    await user.click(screen.getByRole("button", { name: /Download Model/i }));
    await waitFor(() =>
      expect(actionCalls.map((call) => call.id)).toContain("download_model"),
    );
    expect(actionCalls[0].body).toMatchObject({
      field: "model",
      value: "tiny",
    });
    // A finished download asks for the options again, which now report the file on disk.
    expect(
      await screen.findByRole("button", { name: /Delete Model/i }),
    ).toBeVisible();
    expect(
      screen.getByText(/"tiny" is stored locally \(75 MB\)/i),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: /Delete Model/i }));
    expect(
      await screen.findByRole("button", { name: /Download Model/i }),
    ).toBeVisible();

    await user.click(
      screen.getByRole("button", { name: /Fetch Silence Model/i }),
    );
    await waitFor(() =>
      expect(actionCalls.map((call) => call.id)).toContain("fetch_vad"),
    );
    await user.click(screen.getByLabelText("Skip Silence"));
    expect(
      screen.queryByRole("button", { name: /Fetch Silence Model/i }),
    ).not.toBeInTheDocument();

    const importButton = screen.getByRole("button", { name: /Import Model/i });
    expect(importButton).toBeDisabled();
    await user.type(screen.getByLabelText(/Model URL/i), "http://insecure");
    expect(importButton).toBeDisabled();
    await user.clear(screen.getByLabelText(/Model URL/i));
    await user.type(
      screen.getByLabelText(/Model URL/i),
      "https://models.example/mine.bin",
    );
    await user.type(screen.getByLabelText(/Model Name/i), "mine");
    await user.click(importButton);
    await waitFor(() =>
      expect(actionCalls.map((call) => call.id)).toContain("import_model"),
    );
    const importCall = actionCalls.find((call) => call.id === "import_model");
    expect(importCall?.body).toMatchObject({
      params: { url: "https://models.example/mine.bin", name: "mine" },
    });
    // result_field writes the imported model back into the form.
    await waitFor(() =>
      expect(
        screen.getByRole("combobox", { name: /Local Model/i }),
      ).toHaveValue("custom/mine"),
    );
  });

  it("prepares a linked managed service with live progress and re-tests when it is ready", async () => {
    const service = {
      id: "acme_gpu",
      name: "Acme GPU",
      version: "0.4.0",
      installed: true,
      enabled: true,
      active: true,
      ready: false,
      gpu_help: "Run `ls -l /dev/dri` on the host.",
    };
    let phase: "idle" | "pulling" | "ready" = "idle";
    let statusCalls = 0;
    const status = (): LinkedServices => ({
      capability: "acme_gpu.v1",
      managed_containers_available: true,
      managed_containers_reason: "",
      services: [
        {
          ...service,
          image_present: phase !== "idle",
          prepare: {
            service_id: "acme_gpu",
            phase,
            image_present: phase !== "idle",
            downloaded_bytes: 0,
            total_bytes: 0,
            percent: phase === "pulling" ? 40 : null,
            layers_done: phase === "pulling" ? 2 : 0,
            layers_total: phase === "pulling" ? 5 : 0,
            message: phase === "pulling" ? "Downloading layers" : "",
            error: "",
            updated_at: 0,
          },
        },
      ],
    });
    const prepared: Array<Record<string, unknown>> = [];
    let testCalls = 0;
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({
            config: { mode: "managed", service_id: "", model: "acme-1" },
            linked_services: status(),
          }),
        }),
      ),
      http.post(actionUrl("service_status"), () => {
        statusCalls += 1;
        if (phase === "pulling" && statusCalls > 2) {
          phase = "ready";
        }
        return HttpResponse.json({ data: status() });
      }),
      http.post(actionUrl("prepare_service"), async ({ request }) => {
        prepared.push((await request.json()) as Record<string, unknown>);
        phase = "pulling";
        statusCalls = 0;
        return HttpResponse.json({ data: status() });
      }),
      http.post(`/api/plugins/${PLUGIN}/test`, () => {
        testCalls += 1;
        return HttpResponse.json({
          data: { ok: true, message: "GPU transcription ready." },
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    expect(
      await screen.findByRole("combobox", { name: /Container Service/i }),
    ).toHaveValue("Automatic (use the active service)");
    expect(await screen.findByText("Image Not Pulled")).toBeVisible();
    expect(screen.getAllByText("Acme GPU").length).toBeGreaterThan(0);

    await user.click(screen.getByRole("button", { name: /Pull and Start/i }));
    await waitFor(() => expect(prepared).toHaveLength(1));
    expect(prepared[0]).toMatchObject({ service_id: "acme_gpu" });
    expect(await screen.findByText("Downloading layers")).toBeVisible();
    expect(screen.getByText("Layers: 2/5")).toBeVisible();
    expect(
      screen.getByRole("progressbar", {
        name: /Service image download progress/i,
      }),
    ).toHaveAttribute("aria-valuenow", "40");

    expect(
      await screen.findByText("GPU transcription ready.", undefined, {
        timeout: 10000,
      }),
    ).toBeVisible();
    expect(screen.getByText("Running and Ready")).toBeVisible();
    expect(testCalls).toBe(1);
  }, 20000);

  it("polls a pending test until the service is ready and shows setup errors with help", async () => {
    let phase: "idle" | "starting" | "ready" | "error" = "idle";
    let statusCalls = 0;
    const status = (): LinkedServices => ({
      capability: "acme_gpu.v1",
      managed_containers_available: true,
      managed_containers_reason: "",
      services: [
        {
          id: "acme_gpu",
          name: "Acme GPU",
          version: null,
          installed: true,
          enabled: true,
          active: true,
          ready: phase === "ready",
          image_present: true,
          gpu_help: "Run `ls -l /dev/dri` on the host.",
          help_url: "https://example.org/guide",
          prepare: {
            service_id: "acme_gpu",
            phase,
            image_present: true,
            downloaded_bytes: 0,
            total_bytes: 0,
            percent: null,
            layers_done: 0,
            layers_total: 0,
            message: phase === "starting" ? "Starting container" : "",
            error: phase === "error" ? "No /dev/dri render node." : "",
            updated_at: 0,
          },
        },
      ],
    });
    const tests: boolean[] = [];
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({
            config: { mode: "managed", service_id: "acme_gpu", model: "m" },
            linked_services: status(),
          }),
        }),
      ),
      http.post(actionUrl("service_status"), () => {
        statusCalls += 1;
        if (phase === "starting" && statusCalls > 1) {
          phase = "ready";
        }
        return HttpResponse.json({ data: status() });
      }),
      http.post(`/api/plugins/${PLUGIN}/test`, () => {
        if (tests.length === 0) {
          tests.push(true);
          phase = "starting";
          statusCalls = 0;
          return HttpResponse.json({
            data: { ok: false, pending: true, service_id: "acme_gpu" },
          });
        }
        tests.push(false);
        return HttpResponse.json({ data: { ok: true, message: "Warm." } });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    expect(await screen.findByText("Image Cached")).toBeVisible();
    await user.click(screen.getByRole("button", { name: /Test Acme/i }));
    expect(
      await screen.findByText("Warm.", undefined, { timeout: 10000 }),
    ).toBeVisible();
    expect(tests).toEqual([true, false]);

    phase = "error";
    server.use(
      http.post(`/api/plugins/${PLUGIN}/test`, () =>
        HttpResponse.json({ message: "Container failed." }, { status: 502 }),
      ),
    );
    await user.click(screen.getByRole("button", { name: /Test Acme/i }));
    expect(await screen.findByText("Container failed.")).toBeVisible();
    expect(screen.getAllByText("ls -l /dev/dri")[0]).toBeVisible();
    expect(
      screen.getAllByRole("link", { name: /Setup guide/i })[0],
    ).toHaveAttribute("href", "https://example.org/guide");
  }, 20000);

  it("explains when managed containers are unavailable", async () => {
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({
            config: { mode: "managed", service_id: "", model: "m" },
            linked_services: {
              capability: "acme_gpu.v1",
              managed_containers_available: false,
              managed_containers_reason: "Docker is not reachable.",
              services: [],
            },
          }),
        }),
      ),
      http.post(actionUrl("service_status"), () =>
        HttpResponse.json({
          data: {
            capability: "acme_gpu.v1",
            managed_containers_available: false,
            managed_containers_reason: "Docker is not reachable.",
            services: [],
          },
        }),
      ),
    );

    customRender(<PluginSettingsView pluginId={PLUGIN} />);
    expect(await screen.findByText("Docker is not reachable.")).toBeVisible();
    expect(screen.getByText("Service Plugin Required")).toBeVisible();
    expect(screen.getByRole("button", { name: /Test Acme/i })).toBeDisabled();
  });

  it("evaluates section-level visible_when, shows disabled alert, and strips unsafe help URLs", async () => {
    const gatedSchema: PluginSettingsPageSchema = {
      ...ACME_PAGE,
      sections: [
        ...ACME_PAGE.sections,
        {
          id: "remote_tuning",
          title: "Remote Tuning",
          visible_when: { mode: ["remote"] },
          fields: [
            {
              key: "retries",
              type: "integer",
              label: "Retry Count",
              default: 2,
            },
          ],
        },
      ],
    };
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({
            enabled: false,
            available: false,
            settings_page: gatedSchema,
            config: { mode: "managed", service_id: "acme_gpu", model: "m" },
            linked_services: {
              capability: "acme_gpu.v1",
              managed_containers_available: true,
              managed_containers_reason: "",
              services: [
                {
                  id: "acme_gpu",
                  name: "Acme GPU",
                  version: null,
                  installed: true,
                  enabled: true,
                  active: true,
                  ready: false,
                  image_present: true,
                  gpu_help: "Check GPU drivers.",
                  help_url: "javascript:alert(1)",
                  prepare: {
                    service_id: "acme_gpu",
                    phase: "error",
                    image_present: true,
                    downloaded_bytes: 0,
                    total_bytes: 0,
                    percent: null,
                    layers_done: 0,
                    layers_total: 0,
                    message: "",
                    error: "GPU runtime unavailable.",
                    updated_at: 0,
                  },
                },
              ],
            },
          }),
        }),
      ),
      http.post(actionUrl("service_status"), () =>
        HttpResponse.json({
          data: {
            capability: "acme_gpu.v1",
            managed_containers_available: true,
            managed_containers_reason: "",
            services: [
              {
                id: "acme_gpu",
                name: "Acme GPU",
                version: null,
                installed: true,
                enabled: true,
                active: true,
                ready: false,
                image_present: true,
                gpu_help: "Check GPU drivers.",
                help_url: "javascript:alert(1)",
                prepare: {
                  service_id: "acme_gpu",
                  phase: "error",
                  image_present: true,
                  downloaded_bytes: 0,
                  total_bytes: 0,
                  percent: null,
                  layers_done: 0,
                  layers_total: 0,
                  message: "",
                  error: "GPU runtime unavailable.",
                  updated_at: 0,
                },
              },
            ],
          },
        }),
      ),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    expect(await screen.findByText("Plugin Disabled")).toBeVisible();
    expect(screen.getByText("GPU runtime unavailable.")).toBeVisible();
    expect(screen.getByText("Check GPU drivers.")).toBeVisible();
    expect(
      screen.queryByRole("link", { name: /Setup guide/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Remote Tuning")).not.toBeInTheDocument();

    await chooseOption(user, /Run Mode/i, /Remote server/i);
    expect(await screen.findByText("Remote Tuning")).toBeVisible();
    expect(screen.getByLabelText("Retry Count")).toHaveValue("2");
  });

  it("re-tests when a cached service finishes starting directly from idle to ready", async () => {
    let phase: "idle" | "ready" = "idle";
    const status = (): LinkedServices => ({
      capability: "acme_gpu.v1",
      managed_containers_available: true,
      managed_containers_reason: "",
      services: [
        {
          id: "acme_gpu",
          name: "Acme GPU",
          version: "0.4.0",
          installed: true,
          enabled: true,
          active: true,
          ready: phase === "ready",
          image_present: true,
          prepare: {
            service_id: "acme_gpu",
            phase,
            image_present: true,
            downloaded_bytes: 0,
            total_bytes: 0,
            percent: null,
            layers_done: 0,
            layers_total: 0,
            message: "",
            error: "",
            updated_at: 0,
          },
        },
      ],
    });
    let testCalls = 0;
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({
            config: { mode: "managed", service_id: "acme_gpu", model: "m" },
            linked_services: status(),
          }),
        }),
      ),
      http.post(actionUrl("service_status"), () =>
        HttpResponse.json({ data: status() }),
      ),
      http.post(`/api/plugins/${PLUGIN}/test`, () => {
        testCalls += 1;
        if (testCalls === 1) {
          // Simulates a cached service starting in <1.5s so the next poll jumps from idle straight to ready.
          phase = "ready";
          return HttpResponse.json({
            data: { ok: false, pending: true, service_id: "acme_gpu" },
          });
        }
        return HttpResponse.json({
          data: { ok: true, message: "Fast-start service ready." },
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    expect(await screen.findByText("Image Cached")).toBeVisible();
    await user.click(screen.getByRole("button", { name: /Test Acme/i }));
    expect(
      await screen.findByText("Fast-start service ready.", undefined, {
        timeout: 10000,
      }),
    ).toBeVisible();
    expect(testCalls).toBe(2);
  }, 15000);

  it("hides GPU setup help when a healthy container fails with an unrelated error, and shows it for GPU errors", async () => {
    let errorMessage = "cancelled";
    const readyStatus: LinkedServices = {
      capability: "acme_gpu.v1",
      managed_containers_available: true,
      managed_containers_reason: "",
      services: [
        {
          id: "acme_gpu",
          name: "Acme GPU",
          version: "0.9.1",
          installed: true,
          enabled: true,
          active: true,
          ready: true,
          image_present: true,
          gpu_help: "Install the NVIDIA Container Toolkit on the Docker host.",
          prepare: {
            service_id: "acme_gpu",
            phase: "ready",
            image_present: true,
            downloaded_bytes: 0,
            total_bytes: 0,
            percent: 100,
            layers_done: 0,
            layers_total: 0,
            message: "Container is running and healthy.",
            error: "",
            updated_at: 0,
          },
        },
      ],
    };
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({
            config: { mode: "managed", service_id: "acme_gpu", model: "m" },
            linked_services: readyStatus,
          }),
        }),
      ),
      http.post(actionUrl("service_status"), () =>
        HttpResponse.json({ data: readyStatus }),
      ),
      http.post(`/api/plugins/${PLUGIN}/test`, () =>
        HttpResponse.json({ message: errorMessage }, { status: 499 }),
      ),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    const testButton = await screen.findByRole("button", {
      name: /Test Acme/i,
    });
    await user.click(testButton);
    expect(await screen.findByText("cancelled")).toBeVisible();
    expect(
      screen.queryByText(/Install the NVIDIA Container Toolkit/i),
    ).not.toBeInTheDocument();

    errorMessage = "Docker runtime nvidia not available";
    await user.click(testButton);
    expect(
      await screen.findByText("Docker runtime nvidia not available"),
    ).toBeVisible();
    expect(
      screen.getByText(/Install the NVIDIA Container Toolkit/i),
    ).toBeVisible();
  });

  it("queues heavy model downloads in Jobs, displays live progress, and refreshes on completion", async () => {
    let jobStatus: "running" | "completed" = "running";
    let sentAsync: boolean | undefined;
    let optionsCalls = 0;
    const heavyPage: PluginSettingsPageSchema = {
      ...ACME_PAGE,
      actions: (ACME_PAGE.actions ?? []).map((act) =>
        act.id === "download_model"
          ? { ...act, heavy: true, network: true }
          : act,
      ),
    };
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({ settings_page: heavyPage }),
        }),
      ),
      http.post(actionUrl("download_model"), async ({ request }) => {
        const body = (await request.json()) as { async?: boolean };
        sentAsync = body.async;
        return HttpResponse.json(
          {
            data: {
              ok: true,
              queued: true,
              job_id: 901,
              message: "Download Model started in Jobs.",
            },
          },
          { status: 202 },
        );
      }),
      http.get("/api/system/jobs", () =>
        HttpResponse.json({
          data: [
            {
              job_id: 901,
              job_name: "Acme Transcriber: Download Model (tiny)",
              status: jobStatus,
              is_progress: true,
              progress_value: jobStatus === "completed" ? 100 : 42,
              progress_max: 100,
              progress_message:
                jobStatus === "completed"
                  ? "Model tiny downloaded."
                  : "Downloading tiny (42%)",
            },
          ],
        }),
      ),
      http.get("/api/system/jobs/result", () =>
        HttpResponse.json({
          job_id: 901,
          status: "completed",
          result: {
            ok: true,
            value: "tiny",
            message: "Model tiny downloaded.",
            size_bytes: 1024,
          },
        }),
      ),
      http.post(`/api/plugins/${PLUGIN}/options`, () => {
        optionsCalls += 1;
        return HttpResponse.json({
          data: [{ value: "tiny", label: "Tiny", downloaded: true }],
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    const downloadBtn = await screen.findByRole("button", {
      name: /Download Model/i,
    });
    await user.click(downloadBtn);

    expect(sentAsync).toBe(true);
    expect(await screen.findByText("Downloading tiny (42%)")).toBeVisible();

    jobStatus = "completed";
    await waitFor(() => expect(optionsCalls).toBeGreaterThan(0), {
      timeout: 5000,
    });
  }, 10000);

  it("clears tracked action state and notifies when a backend restart drops or replaces the job session", async () => {
    let pollCount = 0;
    const heavyPage: PluginSettingsPageSchema = {
      ...ACME_PAGE,
      actions: (ACME_PAGE.actions ?? []).map((act) =>
        act.id === "download_model"
          ? { ...act, heavy: true, network: true }
          : act,
      ),
    };
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({ settings_page: heavyPage }),
        }),
      ),
      http.post(actionUrl("download_model"), () =>
        HttpResponse.json(
          {
            data: {
              ok: true,
              queued: true,
              job_id: 902,
              message: "Download Model started in Jobs.",
            },
          },
          { status: 202 },
        ),
      ),
      http.get("/api/system/jobs", () => {
        pollCount += 1;
        if (pollCount === 1) {
          return HttpResponse.json({
            data: [
              {
                job_id: 902,
                session: "run-before-restart",
                job_name: "Acme Transcriber: Download Model (tiny)",
                status: "running",
                is_progress: true,
                progress_value: 10,
                progress_max: 100,
                progress_message: "Downloading tiny (10%)",
              },
            ],
          });
        }
        // Backend restarted with a new session that reused job_id 902 for an unrelated job.
        return HttpResponse.json({
          data: [
            {
              job_id: 902,
              session: "run-after-restart",
              job_name: "Unrelated Library Scan",
              status: "completed",
              is_progress: false,
            },
          ],
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    const downloadBtn = await screen.findByRole("button", {
      name: /Download Model/i,
    });
    await user.click(downloadBtn);

    expect(await screen.findByText("Downloading tiny (10%)")).toBeVisible();
    expect(
      await screen.findByText("Download Model Status Unknown", undefined, {
        timeout: 5000,
      }),
    ).toBeVisible();
    await waitFor(() => expect(downloadBtn).toBeEnabled(), { timeout: 5000 });
  }, 10000);

  it("offers inline Host setup help with copyable commands and a Setup guide link on managed services", async () => {
    const cachedStatus: LinkedServices = {
      capability: "acme_gpu.v1",
      managed_containers_available: true,
      managed_containers_reason: "",
      services: [
        {
          id: "acme_gpu",
          name: "Acme GPU",
          version: "0.9.1",
          installed: true,
          enabled: true,
          active: true,
          ready: false,
          image_present: true,
          gpu_help:
            "Install nvidia-container-toolkit on the Docker host: `sudo nvidia-ctk runtime configure --runtime=docker`",
          help_url:
            "https://lavx.github.io/bazarr/guides/managed-services.html#whisper-gpu-nvidia",
          prepare: {
            service_id: "acme_gpu",
            phase: "idle",
            image_present: true,
            downloaded_bytes: 0,
            total_bytes: 0,
            percent: null,
            layers_done: 0,
            layers_total: 0,
            message: "",
            error: "",
            updated_at: 0,
          },
        },
      ],
    };
    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({
            config: { mode: "managed", service_id: "acme_gpu", model: "m" },
            linked_services: cachedStatus,
          }),
        }),
      ),
      http.post(actionUrl("service_status"), () =>
        HttpResponse.json({ data: cachedStatus }),
      ),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    const guideLink = await screen.findByRole("link", { name: /Setup guide/i });
    expect(guideLink).toHaveAttribute(
      "href",
      "https://lavx.github.io/bazarr/guides/managed-services.html#whisper-gpu-nvidia",
    );
    await user.click(screen.getByRole("button", { name: /Host setup help/i }));
    expect(
      await screen.findByText(
        "sudo nvidia-ctk runtime configure --runtime=docker",
      ),
    ).toBeVisible();
  });

  it("loads dynamic options for choice fields with options_op and options_depends_on without model download or delete buttons", async () => {
    const requestedRegions: unknown[] = [];
    const dynamicPage: PluginSettingsPageSchema = {
      slug: "dynamic-choice",
      title: "Dynamic Choice Plugin",
      sections: [
        {
          id: "general",
          title: "General",
          fields: [
            {
              key: "region",
              type: "choice",
              label: "Region",
              default: "us",
              options: [
                { value: "us", label: "United States" },
                { value: "eu", label: "Europe" },
                { value: "ap", label: "Asia Pacific" },
              ],
            },
            {
              key: "preset",
              type: "choice",
              label: "Preset",
              options_op: "options",
              options_autoload: true,
              options_depends_on: ["region"],
            },
          ],
        },
      ],
    };

    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({
            settings_page: dynamicPage,
            config: { region: "us", preset: "us-alpha" },
            host_flags: null,
          }),
        }),
      ),
      http.post(`/api/plugins/${PLUGIN}/options`, async ({ request }) => {
        const body = (await request.json()) as {
          field: string;
          config: Record<string, unknown>;
        };
        if (body.field === "preset") {
          requestedRegions.push(body.config.region);
          if (body.config.region === "us") {
            return HttpResponse.json({
              data: [
                { value: "us-alpha", label: "US Alpha", downloaded: true },
                { value: "us-beta", label: "US Beta" },
              ],
            });
          }
          if (body.config.region === "eu") {
            return HttpResponse.json({
              data: [{ value: "eu-gamma", label: "EU Gamma" }],
            });
          }
          return HttpResponse.json({ data: [] });
        }
        return HttpResponse.json({ data: [] });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    await waitFor(() => expect(requestedRegions).toEqual(["us"]));
    const presetInput = screen.getByRole("combobox", {
      name: "Preset",
    });
    expect(presetInput).toHaveAttribute("placeholder", "Select an option");
    await waitFor(() => expect(presetInput).toHaveValue("US Alpha"));
    expect(
      screen.queryByRole("button", { name: /Download/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Delete|Remove/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/stored locally/i)).not.toBeInTheDocument();

    await chooseOption(user, /^Region$/i, /^Europe$/);
    await waitFor(() => expect(requestedRegions).toEqual(["us", "eu"]));
    await waitFor(() => expect(presetInput).toHaveValue("EU Gamma"));

    await chooseOption(user, /^Region$/i, /^Asia Pacific$/);
    await waitFor(() => expect(requestedRegions).toEqual(["us", "eu", "ap"]));
    await user.click(presetInput);
    expect(await screen.findByText("No options available")).toBeVisible();
  });

  it("supports adding, editing, reordering, removing, bounds, and row-scoped visibility in object_list", async () => {
    const schemaDefault: PluginObjectRow[] = [
      { name: "Seed", kind: "local", retries: 1, enabled: true },
    ];
    const seededData = payload({
      settings_page: {
        slug: "seed",
        title: "Seed",
        sections: [
          {
            id: "s",
            title: "S",
            fields: [
              {
                key: "rules",
                type: "object_list",
                label: "Rules",
                default: schemaDefault,
                fields: [],
              },
            ],
          },
        ],
      },
      config: {},
    });
    const initialized = initialConfig(seededData);
    (initialized.rules as PluginObjectRow[])[0].name = "Mutated";
    expect(schemaDefault[0].name).toBe("Seed");
    expect(isEmpty([])).toBe(true);
    expect(isEmpty([{ name: "x" }])).toBe(false);
    expect(matchesWhen({ rules: "" }, { rules: [] })).toBe(false);
    expect(matchesWhen({ rules: false }, { rules: [] })).toBe(false);

    const savedPayloads: Array<Record<string, unknown>> = [];
    const listPage: PluginSettingsPageSchema = {
      slug: "rules",
      title: "Rules Plugin",
      sections: [
        {
          id: "rules-section",
          title: "Rules",
          fields: [
            {
              key: "rules",
              type: "object_list",
              label: "Processing Rules",
              description: "Ordered list of rules.",
              min_items: 1,
              max_items: 2,
              item_label_field: "name",
              add_label: "Add rule",
              fields: [
                { key: "name", type: "text", label: "Rule Name" },
                {
                  key: "kind",
                  type: "choice",
                  label: "Kind",
                  default: "local",
                  options: [
                    { value: "local", label: "Local" },
                    { value: "remote", label: "Remote" },
                  ],
                },
                {
                  key: "endpoint",
                  type: "text",
                  label: "Endpoint",
                  visible_when: { kind: "remote" },
                },
                { key: "retries", type: "integer", label: "Retries" },
                { key: "enabled", type: "toggle", label: "Enabled" },
              ],
            },
          ],
        },
      ],
    };

    server.use(
      http.get(settingsUrl, () =>
        HttpResponse.json({
          data: payload({
            settings_page: listPage,
            config: {},
            host_flags: null,
          }),
        }),
      ),
      http.post(settingsUrl, async ({ request }) => {
        const body = (await request.json()) as {
          config: Record<string, unknown>;
        };
        savedPayloads.push(body.config);
        return HttpResponse.json({
          data: payload({
            settings_page: listPage,
            config: body.config as PluginSettingsData["config"],
            host_flags: null,
          }),
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<PluginSettingsView pluginId={PLUGIN} />);

    expect(await screen.findByText("No items configured.")).toBeVisible();
    const addButton = screen.getByRole("button", { name: "Add rule" });
    await user.click(addButton);

    expect(screen.getByText("Item 1")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Move item 1 up" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Move item 1 down" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Remove item 1" }),
    ).toBeDisabled();
    expect(screen.queryByLabelText("Endpoint")).not.toBeInTheDocument();

    await user.type(screen.getByLabelText("Rule Name"), "Primary");
    expect(screen.getByText("Primary")).toBeVisible();

    await chooseOption(user, /^Kind$/i, /^Remote$/);
    const endpointInput = await screen.findByLabelText("Endpoint");
    await user.type(endpointInput, "https://example.test");

    await user.click(addButton);
    expect(addButton).toBeDisabled();
    expect(screen.getByText("Item 2")).toBeVisible();
    expect(screen.getByRole("button", { name: "Remove item 1" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Remove item 2" })).toBeEnabled();
    // Row 2 defaults to local, so only row 1 shows Endpoint.
    expect(screen.getAllByLabelText("Endpoint")).toHaveLength(1);

    const nameInputs = screen.getAllByLabelText("Rule Name");
    await user.type(nameInputs[1], "Secondary");
    expect(screen.getByText("Secondary")).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Move item 2 up" }));
    expect(
      (screen.getAllByLabelText("Rule Name") as HTMLInputElement[]).map(
        (input) => input.value,
      ),
    ).toEqual(["Secondary", "Primary"]);
    await user.click(screen.getByRole("button", { name: "Move item 1 down" }));
    expect(
      (screen.getAllByLabelText("Rule Name") as HTMLInputElement[]).map(
        (input) => input.value,
      ),
    ).toEqual(["Primary", "Secondary"]);
    await user.click(screen.getByRole("button", { name: "Move item 2 up" }));

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(savedPayloads).toHaveLength(1));
    expect(savedPayloads[0].rules).toEqual([
      {
        name: "Secondary",
        kind: "local",
        endpoint: "",
        retries: 0,
        enabled: false,
      },
      {
        name: "Primary",
        kind: "remote",
        endpoint: "https://example.test",
        retries: 0,
        enabled: false,
      },
    ]);

    await user.click(screen.getByRole("button", { name: "Remove item 1" }));
    const remainingNames = screen.getAllByLabelText(
      "Rule Name",
    ) as HTMLInputElement[];
    expect(remainingNames.map((input) => input.value)).toEqual(["Primary"]);
    expect(
      screen.getByRole("button", { name: "Remove item 1" }),
    ).toBeDisabled();
    expect(addButton).toBeEnabled();
  });

  it("defaultObjectRow honors min and first choice option", async () => {
    const { defaultObjectRow } = await import("./schema");
    expect(
      defaultObjectRow([
        { key: "count", type: "integer", label: "Count", min: 3 },
        { key: "ratio", type: "number", label: "Ratio", min: 1.5 },
        {
          key: "mode",
          type: "choice",
          label: "Mode",
          options: [
            { value: "fast", label: "Fast" },
            { value: "slow", label: "Slow" },
          ],
        },
        { key: "flag", type: "toggle", label: "Flag" },
      ]),
    ).toEqual({ count: 3, ratio: 1.5, mode: "fast", flag: false });
  });

  it("mounts sandboxed iframe and bridges save/action when ui_settings_panel is declared", async () => {
    const savedBodies: unknown[] = [];
    const actionBodies: unknown[] = [];
    const panelData: PluginSettingsData = {
      plugin_id: PLUGIN,
      name: "Acme Builder",
      kind: "workflow",
      installed: true,
      enabled: true,
      available: true,
      configured: true,
      version: "0.1.0",
      trusted: true,
      settings_page: { slug: "acme", title: "Acme Builder", sections: [] },
      ui_settings_panel: {
        url: `/api/plugins/${PLUGIN}/ui/index.html`,
        label: "Acme Builder",
        full_bleed: true,
      },
      config: { items_json: "[]" },
      secrets_configured: { webhook_secret: true },
    };

    server.use(
      http.get(`/api/plugins/${PLUGIN}/settings`, () =>
        HttpResponse.json({ data: panelData }),
      ),
      http.post(`/api/plugins/${PLUGIN}/settings`, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        savedBodies.push(body);
        return HttpResponse.json({
          data: { ...panelData, config: body.config },
        });
      }),
      http.post(
        `/api/plugins/${PLUGIN}/actions/validate_all`,
        async ({ request }) => {
          actionBodies.push(await request.json());
          return HttpResponse.json({ data: { ok: true, message: "Valid" } });
        },
      ),
    );

    customRender(<PluginSettingsView pluginId={PLUGIN} />);
    const iframe = (await screen.findByTitle(
      "Acme Builder",
    )) as HTMLIFrameElement;
    expect(iframe.getAttribute("sandbox")).toBe("allow-scripts");
    expect(iframe.getAttribute("referrerpolicy")).toBe("no-referrer");
    expect(iframe.getAttribute("src")).toContain(
      `/api/plugins/${PLUGIN}/ui/index.html?v=0.1.0`,
    );
    expect(screen.getByTestId("plugin-settings-panel")).toHaveAttribute(
      "data-fills-viewport",
      "",
    );

    const received: unknown[] = [];
    const portMessages: unknown[] = [];
    let port: MessagePort | null = null;
    const fakeWindow = {
      postMessage: (
        msg: unknown,
        _origin?: string,
        transfer?: Transferable[],
      ) => {
        received.push(msg);
        const transferred = Array.isArray(transfer) ? transfer[0] : undefined;
        if (
          transferred &&
          "onmessage" in transferred &&
          "postMessage" in transferred
        ) {
          port = transferred as MessagePort;
          port.onmessage = (event: MessageEvent) => {
            portMessages.push(event.data);
          };
          port.start();
        }
      },
    } as unknown as Window;
    Object.defineProperty(iframe, "contentWindow", { value: fakeWindow });

    try {
      // Ignore foreign event.source.
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { type: "bazarr:plugin-ui-ready" },
          origin: "null",
          source: window,
        }),
      );
      expect(received).toHaveLength(0);

      // Ignore settings save sent over window before handshake.
      window.dispatchEvent(
        new MessageEvent("message", {
          data: {
            type: "bazarr:plugin-settings-save",
            id: "s-pre",
            config: { items_json: "[9]" },
          },
          origin: "null",
          source: fakeWindow,
        }),
      );
      expect(savedBodies).toHaveLength(0);

      // Ready -> init (without secret values) and transferred MessagePort.
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { type: "bazarr:plugin-ui-ready" },
          origin: "null",
          source: fakeWindow,
        }),
      );
      expect(received[0]).toMatchObject({
        type: "bazarr:plugin-init",
        protocolVersion: 1,
        sdkVersion: "0.3.0",
        pluginId: PLUGIN,
        panelKind: "settings",
        trusted: true,
        config: { items_json: "[]" },
        secretsConfigured: { webhook_secret: true },
        theme: {
          colorScheme: expect.stringMatching(/^(light|dark)$/),
          vars: expect.objectContaining({ "--bg": expect.any(String) }),
          tokens: expect.objectContaining({
            "--bz-surface-base": expect.any(String),
          }),
        },
      });
      expect(received[0]).not.toHaveProperty("hostVersion");
      expect(port).not.toBeNull();
      const boundPort = port!;

      // Window RPC remains ignored after handshake.
      window.dispatchEvent(
        new MessageEvent("message", {
          data: {
            type: "bazarr:plugin-settings-save",
            id: "s-win",
            config: { items_json: "[8]" },
          },
          origin: "null",
          source: fakeWindow,
        }),
      );
      expect(savedBodies).toHaveLength(0);

      // Action RPC over MessagePort.
      boundPort.postMessage({
        type: "bazarr:plugin-settings-action",
        id: "a1",
        actionId: "validate_all",
        config: { items_json: "[]" },
      });
      await waitFor(() =>
        expect(portMessages).toContainEqual({
          type: "bazarr:plugin-rpc-result",
          id: "a1",
          ok: true,
          data: { ok: true, message: "Valid" },
          error: null,
        }),
      );
      expect(actionBodies).toHaveLength(1);
      expect(received).toHaveLength(1);

      // Invalid actionId refused over port before network.
      boundPort.postMessage({
        type: "bazarr:plugin-settings-action",
        id: "a2",
        actionId: "../bad",
        config: {},
      });
      await waitFor(() =>
        expect(portMessages).toContainEqual({
          type: "bazarr:plugin-rpc-result",
          id: "a2",
          ok: false,
          data: null,
          error: "Invalid plugin action.",
        }),
      );

      // Save RPC over MessagePort.
      boundPort.postMessage({
        type: "bazarr:plugin-settings-save",
        id: "s1",
        config: { items_json: "[1]" },
      });
      await waitFor(() =>
        expect(savedBodies).toEqual([{ config: { items_json: "[1]" } }]),
      );
      await waitFor(() =>
        expect(
          portMessages.some((m) => (m as { id?: string }).id === "s1"),
        ).toBe(true),
      );
      expect(received).toHaveLength(1);
    } finally {
      (port as MessagePort | null)?.close();
    }
  });
});

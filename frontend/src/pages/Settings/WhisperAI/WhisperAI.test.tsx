/* eslint-disable camelcase -- transport field names match backend API. */
import { createMemoryRouter, RouterProvider } from "react-router";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import type {
  LinkedServices,
  PluginFieldOption,
  PluginSettingsData,
  PluginSettingsPageSchema,
} from "@/apis/raw/pluginSettings";
import PluginSettingsView from "@/pages/Settings/PluginSettings";
import SettingsWhisperAIView from "@/pages/Settings/WhisperAI";
import { AllProviders } from "@/providers";
import { useRoutes } from "@/Router";
import type { CustomRouteObject } from "@/Router/type";
import { rawRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import whisperPage from "./whisperSettingsPage.fixture.json";

// The settings page the WhisperAI 2.4.0 manifest declares. Bazarr+ itself carries no Whisper UI.
const WHISPER_PAGE = whisperPage as unknown as PluginSettingsPageSchema;

const BASE_CONFIG = {
  api_mode: "local",
  endpoint: "",
  gpu_service_id: "",
  model: "large-v3-turbo-q5_0",
  custom_model_path: "",
  threads: 0,
  beam_size: 5,
  audio_format: "flac",
  vad_filter: true,
  word_timestamps: false,
  temperature: 0,
  initial_prompt: "",
  ffmpeg_path: "ffmpeg",
  response_timeout_seconds: 30,
  transcription_timeout_seconds: 3600,
  pass_video_name: false,
};

const GPU_SERVICES: LinkedServices = {
  capability: "whisper_gpu.v1",
  managed_containers_available: true,
  managed_containers_reason: "",
  services: [
    {
      id: "whisper_gpu_cuda",
      name: "Whisper GPU (NVIDIA CUDA)",
      version: "1.1.0",
      installed: true,
      enabled: true,
      active: true,
      ready: false,
      image_present: true,
      prepare: {
        service_id: "whisper_gpu_cuda",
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

function whisperPayload(
  overrides: Partial<PluginSettingsData> = {},
): PluginSettingsData {
  return {
    plugin_id: "whisper",
    name: "WhisperAI",
    kind: "transcriber",
    installed: true,
    enabled: true,
    available: true,
    configured: true,
    reason: "",
    version: "2.4.0",
    settings_page: WHISPER_PAGE,
    config: BASE_CONFIG,
    secrets_configured: { api_key: false },
    linked_services: GPU_SERVICES,
    host_flags: {
      title: "Automatic Fallback",
      flags: [
        {
          key: "use_whisper_fallback",
          label: "Use WhisperAI as Fallback for Automated Searches",
          value: false,
        },
        {
          key: "use_whisper_fallback_series",
          label: "Use WhisperAI as Fallback for Single Series Searches",
          value: false,
          visible_when: { use_whisper_fallback: true },
        },
      ],
    },
    ...overrides,
  };
}

const MODEL_OPTIONS: Record<string, PluginFieldOption[]> = {
  local: [
    {
      value: "large-v3-turbo-q5_0",
      label: "large-v3-turbo-q5_0 (~574 MB) - Recommended default",
      recommended: true,
    },
    { value: "medium-q5_0", label: "medium-q5_0 (~539 MB)" },
  ],
  local_parakeet: [
    {
      value: "parakeet-tdt-0.6b-v3-int8",
      label: "parakeet-tdt-0.6b-v3-int8 (~670 MB)",
      recommended: true,
    },
  ],
  openai_compatible: [
    { value: "whisper-1", label: "whisper-1", recommended: true },
    { value: "whisper-large-v3", label: "whisper-large-v3" },
  ],
  whisper_asr: [{ value: "large-v3", label: "large-v3" }],
  managed_gpu: [
    {
      value: "deepdml/faster-whisper-large-v3-turbo-ct2",
      label: "deepdml/faster-whisper-large-v3-turbo-ct2",
      recommended: true,
    },
  ],
};

interface Recorded {
  options: Array<Record<string, unknown>>;
  actions: Array<{ id: string; body: Record<string, unknown> }>;
  saved: Array<Record<string, unknown>>;
  tests: Array<Record<string, unknown>>;
}

function mockWhisper(data: PluginSettingsData = whisperPayload()): Recorded {
  const recorded: Recorded = { options: [], actions: [], saved: [], tests: [] };
  const downloaded = new Set<string>();
  server.use(
    http.get("/api/plugins/whisper/settings", () =>
      HttpResponse.json({ data }),
    ),
    http.post("/api/plugins/whisper/settings", async ({ request }) => {
      recorded.saved.push((await request.json()) as Record<string, unknown>);
      return HttpResponse.json({ data });
    }),
    http.post("/api/plugins/whisper/options", async ({ request }) => {
      const body = (await request.json()) as {
        config: { api_mode: string };
      };
      recorded.options.push(body as unknown as Record<string, unknown>);
      const list = (MODEL_OPTIONS[body.config.api_mode] ?? []).map((item) => ({
        ...item,
        downloaded: downloaded.has(item.value),
        size_bytes: downloaded.has(item.value) ? 574 * 1024 * 1024 : null,
      }));
      return HttpResponse.json({ data: list });
    }),
    http.post(
      "/api/plugins/whisper/actions/:actionId",
      async ({ request, params }) => {
        const id = String(params.actionId);
        const body = (await request.json()) as Record<string, unknown>;
        recorded.actions.push({ id, body });
        if (id === "service_status") {
          return HttpResponse.json({ data: GPU_SERVICES });
        }
        if (id === "download_model") {
          downloaded.add(String(body.value));
          return HttpResponse.json({
            data: {
              ok: true,
              value: body.value,
              size_bytes: 574 * 1024 * 1024,
            },
          });
        }
        if (id === "download_custom_model") {
          return HttpResponse.json({
            data: { ok: true, value: "custom/distil-large-v3" },
          });
        }
        return HttpResponse.json({ data: { ok: true } });
      },
    ),
    http.post("/api/plugins/whisper/test", async ({ request }) => {
      recorded.tests.push((await request.json()) as Record<string, unknown>);
      return HttpResponse.json({
        data: {
          ok: true,
          server: "whisper.cpp",
          message: "Built-in Whisper ready (8 CPU threads).",
          latency_ms: 8,
          details: [{ label: "ffmpeg", value: "ffmpeg 7.1" }],
        },
      });
    }),
  );
  return recorded;
}

function mountAt(path: string) {
  const router = createMemoryRouter(
    [
      { path: "/settings/whisperai", element: <SettingsWhisperAIView /> },
      { path: "/settings/plugins/:pluginId", element: <PluginSettingsView /> },
    ],
    { initialEntries: [path] },
  );
  rawRender(
    <AllProviders>
      <RouterProvider router={router} />
    </AllProviders>,
  );
  return router;
}

async function chooseOption(
  user: ReturnType<typeof userEvent.setup>,
  label: RegExp,
  option: RegExp,
) {
  await user.click(await screen.findByRole("combobox", { name: label }));
  const listbox = await screen.findByRole("listbox");
  await user.click(within(listbox).getByText(option));
}

function SettingsMenuObserver() {
  const [{ children }] = useRoutes();
  const top: CustomRouteObject[] = children ?? [];
  const settings = top.find((route) => route.path === "settings");
  const { children: settingsChildren = [] } = settings ?? {};
  return (
    <span data-testid="menu">
      {settingsChildren
        .filter((route: CustomRouteObject) => !route.hidden)
        .map((route: CustomRouteObject) => route.name)
        .join(",")}
    </span>
  );
}

describe("WhisperAI settings from its plugin manifest", () => {
  beforeEach(() => {
    server.use(
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
    );
  });

  it("shows WhisperAI in the Settings menu only while the plugin declares a page", async () => {
    server.use(
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
      http.get("/api/badges", () => HttpResponse.json({})),
      http.get("/api/plugins/settings-pages", () =>
        HttpResponse.json({
          data: [
            {
              plugin_id: "whisper",
              slug: "whisperai",
              title: "WhisperAI",
              kind: "transcriber",
              enabled: true,
              available: true,
              version: "2.4.0",
              route: "/settings/plugins/whisper",
            },
          ],
        }),
      ),
    );
    rawRender(
      <AllProviders>
        <SettingsMenuObserver />
      </AllProviders>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("menu").textContent?.split(",")).toContain(
        "WhisperAI",
      ),
    );
  });

  it("keeps /settings/whisperai working as an alias of the generic page", async () => {
    mockWhisper();
    const router = mountAt("/settings/whisperai?tab=x#engine");

    expect(
      await screen.findByRole("heading", { name: "WhisperAI" }),
    ).toBeVisible();
    expect(router.state.location.pathname).toBe("/settings/plugins/whisper");
    expect(router.state.location.search).toBe("?tab=x");
    expect(router.state.location.hash).toBe("#engine");
    // The checks existing end-to-end runs make against this page.
    expect(
      screen.getByRole("combobox", { name: /Engine Mode/i }),
    ).toBeVisible();
    expect(screen.getAllByText(/Model/).length).toBeGreaterThan(0);
    expect(screen.getByLabelText(/Enable Silero VAD Filter/i)).toBeChecked();
    expect(screen.getByText("v2.4.0")).toBeVisible();
  });

  it("autoloads local models, downloads and pre-downloads assets, and saves fallback flags", async () => {
    const recorded = mockWhisper();
    const user = userEvent.setup();
    mountAt("/settings/plugins/whisper");

    const model = await screen.findByLabelText(/^Model/, { selector: "input" });
    expect(model).toHaveValue("large-v3-turbo-q5_0");
    await waitFor(() => expect(recorded.options).toHaveLength(1));
    expect(
      await screen.findByText(/large-v3-turbo-q5_0 \(~574 MB\)/, {
        selector: "p",
      }),
    ).toBeVisible();
    expect(screen.getByLabelText(/Beam Size/i)).toBeVisible();
    expect(screen.queryByLabelText(/Endpoint URL/i)).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Download Model/i }));
    expect(
      await screen.findByRole("button", { name: /Delete Model/i }),
    ).toBeVisible();
    expect(recorded.actions[0]).toMatchObject({
      id: "download_model",
      body: { field: "model", value: "large-v3-turbo-q5_0" },
    });

    await user.click(
      screen.getByRole("button", { name: /Pre-download Silero VAD/i }),
    );
    await waitFor(() =>
      expect(recorded.actions.map((call) => call.id)).toContain("download_vad"),
    );

    await user.type(
      screen.getByLabelText(/Download Custom GGML Model URL/i),
      "https://huggingface.co/x/resolve/main/ggml-distil-large-v3.bin",
    );
    await user.click(screen.getByRole("button", { name: /Download Custom/i }));
    await waitFor(() => expect(model).toHaveValue("custom/distil-large-v3"));

    await user.click(screen.getByRole("button", { name: /Test Connection/i }));
    expect(
      await screen.findByText(/Built-in Whisper ready \(8 CPU threads\)/i),
    ).toBeVisible();

    await user.click(
      screen.getByLabelText(
        /Use WhisperAI as Fallback for Automated Searches/i,
      ),
    );
    await user.click(
      await screen.findByLabelText(
        /Use WhisperAI as Fallback for Single Series Searches/i,
      ),
    );
    await user.click(screen.getByRole("button", { name: /^Save$/i }));
    await waitFor(() => expect(recorded.saved).toHaveLength(1));
    expect(recorded.saved[0]).toMatchObject({
      config: expect.objectContaining({
        api_mode: "local",
        model: "custom/distil-large-v3",
      }),
      host_flags: {
        use_whisper_fallback: true,
        use_whisper_fallback_series: true,
      },
    });
  });

  it("switches engines, refreshes model options per mode, and links managed GPU services", async () => {
    const recorded = mockWhisper();
    const user = userEvent.setup();
    mountAt("/settings/plugins/whisper");

    const model = await screen.findByLabelText(/^Model/, { selector: "input" });
    await waitFor(() => expect(recorded.options).toHaveLength(1));

    await chooseOption(user, /Engine Mode/i, /External OpenAI-Compatible/i);
    expect(await screen.findByLabelText(/Endpoint URL/i)).toBeVisible();
    expect(screen.getByLabelText(/API Key \(Optional\)/i)).toBeVisible();
    expect(
      screen.getByRole("combobox", { name: /Audio Format/i }),
    ).toBeVisible();
    expect(screen.queryByLabelText(/Beam Size/i)).not.toBeInTheDocument();
    // The local model is not offered remotely, so the remote recommendation replaces it.
    await waitFor(() => expect(model).toHaveValue("whisper-1"));
    expect(recorded.options.at(-1)).toMatchObject({
      field: "model",
      config: expect.objectContaining({ api_mode: "openai_compatible" }),
    });

    await chooseOption(user, /Engine Mode/i, /Managed GPU Container/i);
    expect(
      await screen.findByRole("combobox", { name: /GPU Container Service/i }),
    ).toBeVisible();
    expect(await screen.findByText("Image Cached")).toBeVisible();
    expect(
      screen.getAllByText("Whisper GPU (NVIDIA CUDA)").length,
    ).toBeGreaterThan(0);
    expect(screen.queryByLabelText(/Endpoint URL/i)).not.toBeInTheDocument();
    await waitFor(() =>
      expect(recorded.actions.map((call) => call.id)).toContain(
        "service_status",
      ),
    );
    await waitFor(() =>
      expect(model).toHaveValue("deepdml/faster-whisper-large-v3-turbo-ct2"),
    );

    await chooseOption(user, /Engine Mode/i, /Built-in Local Whisper/i);
    await waitFor(() => expect(model).toHaveValue("large-v3-turbo-q5_0"));
  });

  it("explains that the plugin is not installed", async () => {
    server.use(
      http.get("/api/plugins/whisper/settings", () =>
        HttpResponse.json(
          { message: "Plugin not installed", code: "not_found" },
          { status: 404 },
        ),
      ),
    );
    mountAt("/settings/whisperai");
    expect(await screen.findByText(/Plugin Not Installed/i)).toBeVisible();
    expect(
      screen.getByRole("link", { name: /Open Plugin Hub/i }),
    ).toHaveAttribute("href", "/plugin-hub");
  });
});

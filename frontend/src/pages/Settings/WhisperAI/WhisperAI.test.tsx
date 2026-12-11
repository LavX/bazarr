/* eslint-disable camelcase -- transport field names match backend API. */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { useSystemStatus } from "@/apis/hooks/system";
import queryClient from "@/apis/queries";
import SettingsWhisperAIView from "@/pages/Settings/WhisperAI";
import { AllProviders } from "@/providers";
import { useRoutes } from "@/Router";
import type { CustomRouteObject } from "@/Router/type";
import { customRender, rawRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

function SettingsRoutesObserver() {
  const [{ children }] = useRoutes();
  const top: CustomRouteObject[] = children ?? [];
  const settings = top.find((route) => route.path === "settings");
  const { children: settingsChildren = [] } = settings ?? {};
  const visibleSettings = settingsChildren
    .filter((route: CustomRouteObject) => !route.hidden)
    .map((route) => route.path);
  const { isFetched } = useSystemStatus();
  return (
    <>
      <span>{isFetched ? "status loaded" : "status loading"}</span>
      <span data-testid="visible-settings">{visibleSettings.join(",")}</span>
    </>
  );
}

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

describe("WhisperAI dynamic Settings route and page", () => {
  it("hides Settings > WhisperAI when plugin is not installed and shows it dynamically when installed", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: false } }),
      ),
      http.get("/api/system/arr-instances", () => HttpResponse.json([])),
      http.get("/api/badges", () => HttpResponse.json({})),
    );

    const { unmount } = rawRender(
      <AllProviders>
        <SettingsRoutesObserver />
      </AllProviders>,
    );
    expect(await screen.findByText("status loaded")).toBeInTheDocument();
    expect(
      screen.getByTestId("visible-settings").textContent?.split(","),
    ).not.toContain("whisperai");
    unmount();
    queryClient.clear();

    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: true } }),
      ),
    );
    rawRender(
      <AllProviders>
        <SettingsRoutesObserver />
      </AllProviders>,
    );
    expect(await screen.findByText("status loaded")).toBeInTheDocument();
    await waitFor(() => {
      const visible =
        screen.getByTestId("visible-settings").textContent?.split(",") ?? [];
      expect(visible).toContain("whisperai");
      expect(visible.indexOf("whisperai")).toBe(
        visible.indexOf("subtitles") + 1,
      );
    });
  });

  it("renders install prompt when visited directly while plugin is not installed", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: false } }),
      ),
      http.get("/api/whisper/settings", () =>
        HttpResponse.json({
          data: {
            installed: false,
            active: false,
            enabled: false,
            configured: false,
            available: false,
            plugin_id: "whisper",
            version: null,
            reason: "Not installed",
            config: BASE_CONFIG,
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        }),
      ),
    );

    customRender(<SettingsWhisperAIView />);
    expect(
      await screen.findByText(/WhisperAI Plugin Not Installed/i),
    ).toBeVisible();
    expect(
      screen.getByRole("link", { name: /Open Plugin Hub/i }),
    ).toHaveAttribute("href", "/plugin-hub?type=transcriber");
  });

  it("defaults to Built-in Local Whisper, tests local engine, downloads a model, and saves settings", async () => {
    const savedBodies: Array<Record<string, unknown>> = [];
    const downloadedModels: string[] = [];
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: true } }),
      ),
      http.get("/api/whisper/settings", () =>
        HttpResponse.json({
          data: {
            installed: true,
            active: true,
            enabled: true,
            configured: true,
            available: true,
            plugin_id: "whisper",
            version: "2.0.0",
            reason: "",
            config: BASE_CONFIG,
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        }),
      ),
      http.post("/api/whisper/models", () =>
        HttpResponse.json({
          data: [
            {
              value: "large-v3-turbo-q5_0",
              label:
                "large-v3-turbo-q5_0 (~574 MB) - Recommended default: fast, near large-v3 accuracy",
              downloaded: downloadedModels.includes("large-v3-turbo-q5_0"),
              size_bytes: downloadedModels.includes("large-v3-turbo-q5_0")
                ? 574 * 1024 * 1024
                : null,
            },
          ],
        }),
      ),
      http.post("/api/whisper/models/download", async ({ request }) => {
        const body = (await request.json()) as { model: string };
        downloadedModels.push(body.model);
        return HttpResponse.json({
          data: {
            model: body.model,
            downloaded: true,
            size_bytes: 148 * 1024 * 1024,
          },
        });
      }),
      http.post("/api/whisper/test", () =>
        HttpResponse.json({
          data: {
            ok: true,
            api_mode: "local",
            server: "whisper.cpp (pywhispercpp)",
            version: "1.5.1",
            latency_ms: 8,
            ffmpeg_available: true,
            ffmpeg_version: "ffmpeg 7.1",
            model_downloaded: false,
            message: "Built-in Whisper ready (8 CPU threads).",
          },
        }),
      ),
      http.post("/api/whisper/settings", async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        savedBodies.push(body);
        return HttpResponse.json({
          data: {
            installed: true,
            active: true,
            enabled: true,
            configured: true,
            available: true,
            plugin_id: "whisper",
            version: "2.0.0",
            reason: "",
            config: { ...BASE_CONFIG, word_timestamps: true },
            api_key_configured: false,
            use_whisper_fallback: true,
            use_whisper_fallback_series: false,
          },
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    expect(
      await screen.findByRole("button", { name: /Test Local Engine/i }),
    ).toBeVisible();
    expect(screen.queryByLabelText(/Endpoint URL/i)).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: /Test Local Engine/i }),
    );
    expect(
      await screen.findByText(/Built-in Whisper ready \(8 CPU threads\)/i),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: /Download Model/i }));
    await waitFor(() => {
      expect(downloadedModels).toEqual(["large-v3-turbo-q5_0"]);
    });

    await user.click(screen.getByLabelText(/Enable Token-Level Timestamps/i));
    await user.click(
      screen.getByLabelText(
        /Use WhisperAI as Fallback for Automated Searches/i,
      ),
    );
    await user.click(screen.getByRole("button", { name: /^Save$/i }));
    await waitFor(() => {
      expect(savedBodies).toHaveLength(1);
    });
    expect(savedBodies[0]).toMatchObject({
      config: expect.objectContaining({
        api_mode: "local",
        model: "large-v3-turbo-q5_0",
        word_timestamps: true,
      }),
      use_whisper_fallback: true,
    });
  });

  it("supports switching to external Whisper ASR server mode and testing connection", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: true } }),
      ),
      http.get("/api/whisper/settings", () =>
        HttpResponse.json({
          data: {
            installed: true,
            active: true,
            enabled: true,
            configured: true,
            available: true,
            plugin_id: "whisper",
            version: "2.0.0",
            reason: "",
            config: {
              ...BASE_CONFIG,
              api_mode: "whisper_asr",
              endpoint: "http://192.168.1.50:9000",
              model: "",
            },
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        }),
      ),
      http.post("/api/whisper/models", () => HttpResponse.json({ data: [] })),
      http.post("/api/whisper/test", () =>
        HttpResponse.json({
          data: {
            ok: true,
            api_mode: "whisper_asr",
            server: "Whisper ASR Webservice",
            version: "1.8.0",
            latency_ms: 14,
            ffmpeg_available: true,
            ffmpeg_version: "ffmpeg 7.1",
            message: "Connected to Whisper ASR Webservice (1.8.0)",
          },
        }),
      ),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    const endpointInput = await screen.findByLabelText(/Endpoint URL/i);
    expect(endpointInput).toHaveValue("http://192.168.1.50:9000");

    await user.click(screen.getByRole("button", { name: /Test Connection/i }));
    expect(
      await screen.findByText(
        /Connected to Whisper ASR Webservice \(1\.8\.0\)/i,
      ),
    ).toBeVisible();
  });

  it("supports local Silero VAD download, custom GGML URL download, and custom local path", async () => {
    const downloadPayloads: Array<{
      model: string;
      custom_model_name?: string;
    }> = [];
    const savedBodies: Array<Record<string, unknown>> = [];
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: true } }),
      ),
      http.get("/api/whisper/settings", () =>
        HttpResponse.json({
          data: {
            installed: true,
            active: true,
            enabled: true,
            configured: true,
            available: true,
            plugin_id: "whisper",
            version: "2.1.0",
            reason: "",
            config: BASE_CONFIG,
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        }),
      ),
      http.post("/api/whisper/models", () =>
        HttpResponse.json({
          data: [
            {
              value: "base",
              label: "base (~148 MB) - Balanced default for CPU",
              downloaded: true,
              size_bytes: 148 * 1024 * 1024,
            },
            ...(downloadPayloads.some((p) => p.model.startsWith("https://"))
              ? [
                  {
                    value: "custom/distil-large-v3",
                    label: "Custom: distil-large-v3",
                    downloaded: true,
                    custom: true,
                    size_bytes: 750 * 1024 * 1024,
                  },
                ]
              : []),
          ],
        }),
      ),
      http.post("/api/whisper/models/download", async ({ request }) => {
        const body = (await request.json()) as {
          model: string;
          custom_model_name?: string;
        };
        downloadPayloads.push(body);
        if (body.model === "silero-vad") {
          return HttpResponse.json({
            data: { model: "silero-vad", downloaded: true, size_bytes: 885098 },
          });
        }
        return HttpResponse.json({
          data: {
            model: "custom/distil-large-v3",
            downloaded: true,
            custom: true,
            size_bytes: 750 * 1024 * 1024,
          },
        });
      }),
      http.post("/api/whisper/settings", async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        savedBodies.push(body);
        return HttpResponse.json({
          data: {
            installed: true,
            active: true,
            enabled: true,
            configured: true,
            available: true,
            plugin_id: "whisper",
            version: "2.1.0",
            reason: "",
            config: {
              ...BASE_CONFIG,
              ...(body.config as Record<string, unknown>),
            },
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    // Local Silero VAD is enabled by default; pre-download the Silero VAD model
    const vadSwitch = await screen.findByLabelText(/Enable Local Silero VAD/i);
    expect(vadSwitch).toBeChecked();
    await user.click(
      await screen.findByRole("button", { name: /Pre-download Silero VAD/i }),
    );
    await waitFor(() => {
      expect(downloadPayloads).toContainEqual(
        expect.objectContaining({ model: "silero-vad" }),
      );
    });

    // Download a custom GGML model from an HTTPS URL
    const urlInput = screen.getByLabelText(/Download Custom GGML Model URL/i);
    await user.type(
      urlInput,
      "https://huggingface.co/distil-whisper/distil-large-v3-ggml/resolve/main/ggml-distil-large-v3.bin",
    );
    const nameInput = screen.getByLabelText(/Custom Name \(Optional\)/i);
    await user.type(nameInput, "distil-large-v3");
    await user.click(screen.getByRole("button", { name: /Download Custom/i }));
    await waitFor(() => {
      expect(downloadPayloads).toContainEqual(
        expect.objectContaining({
          model:
            "https://huggingface.co/distil-whisper/distil-large-v3-ggml/resolve/main/ggml-distil-large-v3.bin",
          custom_model_name: "distil-large-v3",
        }),
      );
    });

    // Set a direct local GGML path override and save
    const pathInput = screen.getByLabelText(/Custom Local GGML Model Path/i);
    await user.type(pathInput, "/models/ggml-custom.bin");
    await user.click(screen.getByRole("button", { name: /^Save$/i }));
    await waitFor(() => {
      expect(savedBodies).toHaveLength(1);
    });
    expect(savedBodies[0]).toMatchObject({
      config: expect.objectContaining({
        vad_filter: true,
        model: "custom/distil-large-v3",
        custom_model_path: "/models/ggml-custom.bin",
      }),
    });
  });

  it("supports Built-in Parakeet TDT v3 mode with model and Silero VAD ONNX downloads", async () => {
    const downloadPayloads: Array<{ model: string }> = [];
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: true } }),
      ),
      http.get("/api/whisper/settings", () =>
        HttpResponse.json({
          data: {
            installed: true,
            active: true,
            enabled: true,
            configured: true,
            available: true,
            plugin_id: "whisper",
            version: "2.2.0",
            reason: "",
            config: {
              ...BASE_CONFIG,
              api_mode: "local_parakeet",
              model: "parakeet-tdt-0.6b-v3-int8",
            },
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        }),
      ),
      http.post("/api/whisper/models", () =>
        HttpResponse.json({
          data: [
            {
              value: "parakeet-tdt-0.6b-v3-int8",
              label:
                "parakeet-tdt-0.6b-v3-int8 (~670 MB) - Fastest CPU (25 European languages)",
              downloaded: false,
              size_bytes: null,
            },
          ],
        }),
      ),
      http.post("/api/whisper/models/download", async ({ request }) => {
        const body = (await request.json()) as { model: string };
        downloadPayloads.push(body);
        return HttpResponse.json({
          data: { model: body.model, downloaded: true, size_bytes: 670000000 },
        });
      }),
      http.post("/api/whisper/test", () =>
        HttpResponse.json({
          data: {
            ok: true,
            api_mode: "local_parakeet",
            server: "NVIDIA Parakeet TDT v3 (sherpa-onnx)",
            version: "2.0.4",
            latency_ms: 4,
            ffmpeg_available: true,
            ffmpeg_version: "ffmpeg 7.1",
            model_downloaded: false,
            vad_downloaded: false,
            message:
              "Built-in Parakeet TDT v3 ready (8 CPU threads, 25 European languages).",
          },
        }),
      ),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    expect(await screen.findByText("Parakeet Model")).toBeVisible();
    await user.click(
      screen.getByRole("button", { name: /Test Local Engine/i }),
    );
    expect(
      await screen.findByText(/Built-in Parakeet TDT v3 ready/i),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: /Download Model/i }));
    await waitFor(() => {
      expect(downloadPayloads).toContainEqual(
        expect.objectContaining({ model: "parakeet-tdt-0.6b-v3-int8" }),
      );
    });

    await user.click(
      screen.getByRole("button", { name: /Pre-download Silero VAD ONNX/i }),
    );
    await waitFor(() => {
      expect(downloadPayloads).toContainEqual(
        expect.objectContaining({ model: "silero-vad-onnx" }),
      );
    });
  });

  it("supports Managed GPU Container mode with active CUDA service test", async () => {
    const cudaSvc = {
      id: "whisper_gpu_cuda",
      name: "Whisper GPU (NVIDIA CUDA)",
      capability: "whisper_gpu_cuda.v1",
      installed: true,
      enabled: true,
      active: true,
      ready: true,
      image_present: true,
      prepare: {
        service_id: "whisper_gpu_cuda",
        phase: "idle",
        image_present: true,
        downloaded_bytes: 0,
        total_bytes: 0,
        percent: 100,
        layers_done: 0,
        layers_total: 0,
        message: "Container image is cached locally and ready to start.",
        error: "",
        updated_at: 0,
      },
      version: "0.9.0",
    };
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: true } }),
      ),
      http.get("/api/whisper/settings", () =>
        HttpResponse.json({
          data: {
            installed: true,
            transcriber_plugin_installed: true,
            active: true,
            enabled: true,
            configured: true,
            available: true,
            plugin_id: "whisper",
            version: "2.2.0",
            reason: "",
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [cudaSvc],
            config: {
              ...BASE_CONFIG,
              api_mode: "managed_gpu",
              gpu_service_id: "whisper_gpu_cuda",
              model: "Systran/faster-whisper-large-v3",
            },
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        }),
      ),
      http.get("/api/whisper/gpu/status", () =>
        HttpResponse.json({
          data: {
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [cudaSvc],
          },
        }),
      ),
      http.post("/api/whisper/test", () =>
        HttpResponse.json({
          data: {
            ok: true,
            pending: false,
            api_mode: "managed_gpu",
            server: "Managed GPU Container (whisper_gpu_cuda)",
            version: "2 models listed",
            latency_ms: 12,
            ffmpeg_available: true,
            ffmpeg_version: "ffmpeg 7.1",
            message:
              "Connected to OpenAI-compatible server (2 models available).",
          },
        }),
      ),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    const testBtn = await screen.findByRole("button", {
      name: /Test GPU Container/i,
    });
    expect(testBtn).toBeEnabled();
    const vadSwitch = screen.getByLabelText(/Enable Silero VAD Filter/i);
    expect(vadSwitch).toBeChecked();
    await user.click(testBtn);
    expect(
      await screen.findByText(/Managed GPU Container \(whisper_gpu_cuda\)/i),
    ).toBeVisible();
  });

  it("shows Pull & Start GPU Container with live progress bar when image is not pulled standalone", async () => {
    let pulling = false;
    const buildSvc = () => ({
      id: "whisper_gpu_vulkan",
      name: "Whisper GPU (AMD / Intel Vulkan)",
      capability: "whisper_gpu_vulkan.v1",
      installed: true,
      enabled: true,
      active: true,
      ready: true,
      image_present: false,
      prepare: pulling
        ? {
            service_id: "whisper_gpu_vulkan",
            phase: "pulling",
            image_present: false,
            downloaded_bytes: 900 * 1024 * 1024,
            total_bytes: 2000 * 1024 * 1024,
            percent: 45,
            layers_done: 4,
            layers_total: 9,
            message: "Pulling GPU image: 900 MB / 1.95 GB (45%)",
            error: "",
            updated_at: 100,
          }
        : {
            service_id: "whisper_gpu_vulkan",
            phase: "idle",
            image_present: false,
            downloaded_bytes: 0,
            total_bytes: 0,
            percent: null,
            layers_done: 0,
            layers_total: 0,
            message: "Container image has not been pulled yet.",
            error: "",
            updated_at: 0,
          },
      version: "0.9.0",
    });

    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: true } }),
      ),
      http.get("/api/whisper/settings", () =>
        HttpResponse.json({
          data: {
            installed: true,
            transcriber_plugin_installed: false,
            active: true,
            enabled: true,
            configured: true,
            available: true,
            plugin_id: "whisper_gpu_vulkan",
            version: "0.9.0",
            reason: "",
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [buildSvc()],
            config: {
              ...BASE_CONFIG,
              api_mode: "managed_gpu",
              gpu_service_id: "whisper_gpu_vulkan",
              model: "large-v3-turbo-q5_0",
            },
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        }),
      ),
      http.get("/api/whisper/gpu/status", () =>
        HttpResponse.json({
          data: {
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [buildSvc()],
          },
        }),
      ),
      http.post("/api/whisper/gpu/prepare", () => {
        pulling = true;
        return HttpResponse.json({
          data: {
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [buildSvc()],
            selected: buildSvc(),
          },
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    const pullBtn = await screen.findByRole("button", {
      name: /Pull & Start GPU Container/i,
    });
    expect(pullBtn).toBeEnabled();
    await user.click(pullBtn);

    expect(
      await screen.findByText(/Pulling GPU image: 900 MB \/ 1\.95 GB \(45%\)/i),
    ).toBeVisible();
    expect(screen.getByText(/Layers: 4\/9/i)).toBeVisible();
  });

  it("shows copyable NVIDIA Container Toolkit fix command and guide link when CUDA check fails", async () => {
    const cudaSvc = {
      id: "whisper_gpu_cuda",
      name: "Whisper GPU (NVIDIA CUDA)",
      capability: "whisper_gpu_cuda.v1",
      installed: true,
      enabled: true,
      active: true,
      ready: true,
      image_present: true,
      prepare: {
        service_id: "whisper_gpu_cuda",
        phase: "idle",
        image_present: true,
        downloaded_bytes: 0,
        total_bytes: 0,
        percent: 100,
        layers_done: 0,
        layers_total: 0,
        message: "Container image is cached locally and ready to start.",
        error: "",
        updated_at: 0,
      },
      version: "0.9.0",
    };

    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { whisper_plugin_installed: true } }),
      ),
      http.get("/api/whisper/settings", () =>
        HttpResponse.json({
          data: {
            installed: true,
            transcriber_plugin_installed: true,
            active: true,
            enabled: true,
            configured: true,
            available: true,
            plugin_id: "whisper",
            version: "2.2.0",
            reason: "",
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [cudaSvc],
            config: {
              ...BASE_CONFIG,
              api_mode: "managed_gpu",
              gpu_service_id: "whisper_gpu_cuda",
              model: "Systran/faster-whisper-large-v3",
            },
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        }),
      ),
      http.get("/api/whisper/gpu/status", () =>
        HttpResponse.json({
          data: {
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [cudaSvc],
          },
        }),
      ),
      http.post("/api/whisper/test", () =>
        HttpResponse.json(
          {
            message:
              "Docker on this host does not have the NVIDIA Container Toolkit runtime enabled. Configure nvidia-container-toolkit on the Docker host, or install 'Whisper GPU (AMD / Intel Vulkan)' which works via /dev/dri with standard runc.",
          },
          { status: 502 },
        ),
      ),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    await user.click(
      await screen.findByRole("button", { name: /Test GPU Container/i }),
    );

    expect(
      await screen.findByText(/GPU Container Check Failed/i),
    ).toBeVisible();
    expect(
      screen.getByText(
        /sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker/i,
      ),
    ).toBeVisible();
    const guideLink = screen.getByRole("link", {
      name: /GPU container setup guide/i,
    });
    expect(guideLink).toHaveAttribute(
      "href",
      "https://lavx.github.io/bazarr/guides/managed-services.html#whisper-gpu",
    );
  });
});

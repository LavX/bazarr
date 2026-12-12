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
              model: "handy-computer/whisper-large-v3-turbo-gguf",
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
    expect(
      screen.getByRole("button", { name: /Fetch Models/i }),
    ).toBeDisabled();
    expect(
      screen.getByRole("link", { name: /Manage in Plugin Hub/i }),
    ).toHaveAttribute("href", "/plugin-hub?tab=installed&type=service");
    expect(screen.getByText(/~14\.5 GB for Vulkan/i)).toBeVisible();
    const vulkanVadSwitch = screen.getByLabelText(/Enable Silero VAD Filter/i);
    expect(vulkanVadSwitch).toBeChecked();
    expect(vulkanVadSwitch).toBeDisabled();

    await user.click(pullBtn);

    expect(
      await screen.findByText(/Pulling GPU image: 900 MB \/ 1\.95 GB \(45%\)/i),
    ).toBeVisible();
    expect(screen.getByText(/Layers: 4\/9/i)).toBeVisible();
    const progressBar = screen.getByRole("progressbar", {
      name: /GPU container image download progress/i,
    });
    expect(progressBar).toHaveAttribute("aria-valuenow", "45");
    expect(progressBar).toHaveAttribute(
      "aria-valuetext",
      "Pulling GPU image: 900 MB / 1.95 GB (45%)",
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      /Pulling GPU image: 900 MB \/ 1\.95 GB \(45%\)/i,
    );
    expect(
      screen.getByRole("button", { name: /Fetch Models/i }),
    ).toBeDisabled();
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

  it("resets incompatible models when switching modes and GPU services", async () => {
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
        message: "Cached",
        error: "",
        updated_at: 0,
      },
      version: "0.8.3",
    };
    const vulkanSvc = {
      id: "whisper_gpu_vulkan",
      name: "Whisper GPU (AMD / Intel Vulkan)",
      capability: "whisper_gpu_vulkan.v1",
      installed: true,
      enabled: true,
      active: true,
      ready: true,
      image_present: true,
      prepare: {
        service_id: "whisper_gpu_vulkan",
        phase: "idle",
        image_present: true,
        downloaded_bytes: 0,
        total_bytes: 0,
        percent: 100,
        layers_done: 0,
        layers_total: 0,
        message: "Cached",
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
            gpu_services: [cudaSvc, vulkanSvc],
            config: {
              ...BASE_CONFIG,
              api_mode: "local",
              gpu_service_id: "",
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
            gpu_services: [cudaSvc, vulkanSvc],
          },
        }),
      ),
      http.post("/api/whisper/models", () => HttpResponse.json({ data: [] })),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    const modeSelect = await screen.findByRole("combobox", {
      name: /Engine Mode/i,
    });
    await user.click(modeSelect);
    await user.click(await screen.findByText(/Managed GPU Container/i));

    const modelInput = await screen.findByLabelText(/^Model$/i, {
      selector: "input",
    });
    expect(modelInput).toHaveValue("deepdml/faster-whisper-large-v3-turbo-ct2");

    const gpuSelect = screen.getByRole("combobox", {
      name: /GPU Container Service/i,
    });
    await user.click(gpuSelect);
    await user.click(
      await screen.findByText(
        /Whisper GPU \(AMD \/ Intel Vulkan: Whisper Turbo & Parakeet TDT v3\)/i,
      ),
    );
    expect(modelInput).toHaveValue(
      "handy-computer/whisper-large-v3-turbo-gguf",
    );

    await user.click(gpuSelect);
    await user.click(
      await screen.findByText(
        /Whisper GPU \(NVIDIA CUDA: Faster-Whisper Large-v3 \/ Turbo\)/i,
      ),
    );
    expect(modelInput).toHaveValue("deepdml/faster-whisper-large-v3-turbo-ct2");

    await user.click(modeSelect);
    await user.click(await screen.findByText(/Built-in Local Whisper/i));
    const localModelSelect = await screen.findByRole("combobox", {
      name: /Whisper Model/i,
    });
    expect(localModelSelect).toHaveValue(
      "large-v3-turbo-q5_0 (~574 MB) - Recommended default: fast, near large-v3 accuracy (99 languages, transcribe only)",
    );

    await user.click(modeSelect);
    await user.click(
      await screen.findByText(/External OpenAI-Compatible Audio API/i),
    );
    const openAiModelInput = await screen.findByLabelText(/^Model$/i, {
      selector: "input",
    });
    expect(openAiModelInput).toHaveValue("whisper-1");

    await user.click(modeSelect);
    await user.click(await screen.findByText(/Built-in Local Whisper/i));
    expect(
      await screen.findByRole("combobox", { name: /Whisper Model/i }),
    ).toHaveValue(
      "large-v3-turbo-q5_0 (~574 MB) - Recommended default: fast, near large-v3 accuracy (99 languages, transcribe only)",
    );
  });

  it("auto-tests on pulling to ready transition, suppresses stale setup error after test success, and avoids spurious test on service switch", async () => {
    let phase: "idle" | "pulling" | "ready" | "error" = "error";
    let statusCalls = 0;
    let testCalls = 0;

    const buildCudaSvc = () => ({
      id: "whisper_gpu_cuda",
      name: "Whisper GPU (NVIDIA CUDA)",
      capability: "whisper_gpu_cuda.v1",
      installed: true,
      enabled: true,
      active: true,
      ready: true,
      image_present: phase === "ready",
      prepare: {
        service_id: "whisper_gpu_cuda",
        phase,
        image_present: phase === "ready",
        downloaded_bytes: phase === "pulling" ? 4000000000 : 0,
        total_bytes: phase === "pulling" ? 8600000000 : 0,
        percent: phase === "pulling" ? 46 : phase === "ready" ? 100 : null,
        layers_done: phase === "pulling" ? 3 : 0,
        layers_total: phase === "pulling" ? 7 : 0,
        message:
          phase === "pulling"
            ? "Pulling CUDA image..."
            : phase === "ready"
              ? "Container is ready."
              : "Previous setup failed.",
        error: phase === "error" ? "Previous pull timed out." : "",
        updated_at: statusCalls,
      },
      version: "0.8.3",
    });

    const readyVulkanSvc = {
      id: "whisper_gpu_vulkan",
      name: "Whisper GPU (AMD / Intel Vulkan)",
      capability: "whisper_gpu_vulkan.v1",
      installed: true,
      enabled: true,
      active: true,
      ready: true,
      image_present: true,
      prepare: {
        service_id: "whisper_gpu_vulkan",
        phase: "ready",
        image_present: true,
        downloaded_bytes: 0,
        total_bytes: 0,
        percent: 100,
        layers_done: 0,
        layers_total: 0,
        message: "Vulkan container ready.",
        error: "",
        updated_at: 1,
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
            gpu_services: [buildCudaSvc(), readyVulkanSvc],
            config: {
              ...BASE_CONFIG,
              api_mode: "managed_gpu",
              gpu_service_id: "whisper_gpu_cuda",
              model: "deepdml/faster-whisper-large-v3-turbo-ct2",
            },
            api_key_configured: false,
            use_whisper_fallback: false,
            use_whisper_fallback_series: false,
          },
        }),
      ),
      http.get("/api/whisper/gpu/status", () => {
        statusCalls += 1;
        if (phase === "pulling" && statusCalls >= 3) {
          phase = "ready";
        }
        return HttpResponse.json({
          data: {
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [buildCudaSvc(), readyVulkanSvc],
          },
        });
      }),
      http.post("/api/whisper/gpu/prepare", () => {
        phase = "pulling";
        return HttpResponse.json({
          data: {
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [buildCudaSvc(), readyVulkanSvc],
            selected: buildCudaSvc(),
          },
        });
      }),
      http.post("/api/whisper/test", () => {
        testCalls += 1;
        return HttpResponse.json({
          data: {
            ok: true,
            pending: false,
            api_mode: "managed_gpu",
            server: "Managed GPU Container (whisper_gpu_cuda)",
            version: "2 models listed",
            latency_ms: 11,
            ffmpeg_available: true,
            ffmpeg_version: "ffmpeg 7.1",
            message: "Connected to CUDA GPU container.",
          },
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    expect(await screen.findByText(/Previous pull timed out\./i)).toBeVisible();

    // Start Pull & Start: transitions error -> pulling -> ready -> auto-runs test
    await user.click(
      screen.getByRole("button", { name: /Pull & Start GPU Container/i }),
    );
    expect(await screen.findByText(/Pulling CUDA image\.\.\./i)).toBeVisible();

    await waitFor(
      () => {
        expect(testCalls).toBe(1);
      },
      { timeout: 4000 },
    );
    expect(
      await screen.findByText(/Connected to CUDA GPU container\./i),
    ).toBeVisible();
    expect(
      screen.queryByText(/GPU Container Setup Failed/i),
    ).not.toBeInTheDocument();

    // Switching to an already-ready Vulkan service must NOT trigger a spurious test
    const gpuSelect = screen.getByRole("combobox", {
      name: /GPU Container Service/i,
    });
    await user.click(gpuSelect);
    await user.click(
      await screen.findByText(
        /Whisper GPU \(AMD \/ Intel Vulkan: Whisper Turbo & Parakeet TDT v3\)/i,
      ),
    );
    expect(await screen.findByText(/Running and Ready/i)).toBeVisible();
    expect(testCalls).toBe(1);
  });

  it("disables Save and non-GPU actions when standalone GPU user switches to non-GPU modes", async () => {
    const cudaSvc = {
      id: "whisper_gpu_cuda",
      name: "Whisper GPU (NVIDIA CUDA)",
      capability: "whisper_gpu_cuda.v1",
      installed: true,
      enabled: true,
      active: true,
      ready: true,
      image_present: true,
      version: "0.8.3",
    };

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
            enabled: false,
            configured: true,
            available: false,
            plugin_id: "whisper_gpu_cuda",
            version: "0.8.3",
            reason: "Disabled",
            managed_containers_available: true,
            managed_containers_reason: "",
            gpu_services: [cudaSvc],
            config: {
              ...BASE_CONFIG,
              api_mode: "managed_gpu",
              gpu_service_id: "whisper_gpu_cuda",
              model: "deepdml/faster-whisper-large-v3-turbo-ct2",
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
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    expect(
      await screen.findByText(
        /Your installed Whisper GPU service plugin is currently switched off/i,
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("link", { name: /Manage in Plugin Hub/i }),
    ).toHaveAttribute("href", "/plugin-hub?tab=installed&type=service");

    const modeSelect = screen.getByRole("combobox", { name: /Engine Mode/i });
    await user.click(modeSelect);
    await user.click(await screen.findByText(/Built-in Local Whisper/i));

    expect(
      await screen.findByText(/WhisperAI Plugin Needed for This Mode/i),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: /^Save$/i })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Test Local Engine/i }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Download Model/i }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Pre-download Silero VAD/i }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Download Custom/i }),
    ).toBeDisabled();

    await user.click(modeSelect);
    await user.click(
      await screen.findByText(/External OpenAI-Compatible Audio API/i),
    );
    await user.type(
      await screen.findByLabelText(/Endpoint URL/i),
      "http://127.0.0.1:8000/v1",
    );
    expect(screen.getByRole("button", { name: /^Save$/i })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Test Connection/i }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Fetch Models/i }),
    ).toBeDisabled();
  });

  it("shows Managed Containers Unavailable alert, Host Unavailable badge, and disables GPU buttons when host containers are unavailable", async () => {
    const cudaSvc = {
      id: "whisper_gpu_cuda",
      name: "Whisper GPU (NVIDIA CUDA)",
      capability: "whisper_gpu_cuda.v1",
      installed: true,
      enabled: true,
      active: true,
      ready: false,
      image_present: null,
      version: "0.8.3",
    };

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
            available: false,
            plugin_id: "whisper_gpu_cuda",
            version: "0.8.3",
            reason: "Managed containers disabled",
            managed_containers_available: false,
            managed_containers_reason:
              "BAZARR_MANAGED_CONTAINERS is not enabled on this host.",
            gpu_services: [cudaSvc],
            config: {
              ...BASE_CONFIG,
              api_mode: "managed_gpu",
              gpu_service_id: "whisper_gpu_cuda",
              model: "deepdml/faster-whisper-large-v3-turbo-ct2",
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
            managed_containers_available: false,
            managed_containers_reason:
              "BAZARR_MANAGED_CONTAINERS is not enabled on this host.",
            gpu_services: [cudaSvc],
          },
        }),
      ),
    );

    customRender(<SettingsWhisperAIView />);

    expect(
      await screen.findByText(/Managed Containers Unavailable/i),
    ).toBeVisible();
    expect(
      screen.getByText(
        /BAZARR_MANAGED_CONTAINERS is not enabled on this host\./i,
      ),
    ).toBeVisible();
    expect(screen.getByText(/^Host Unavailable$/i)).toBeVisible();
    expect(screen.queryByText(/Image Not Pulled/i)).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Test GPU Container/i }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Fetch Models/i }),
    ).toBeDisabled();
    expect(
      screen.getByRole("link", { name: /GPU container setup guide/i }),
    ).toHaveAttribute(
      "href",
      "https://lavx.github.io/bazarr/guides/managed-services.html#whisper-gpu",
    );
  });
});

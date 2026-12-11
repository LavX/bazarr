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
            config: {
              api_mode: "whisper_asr",
              endpoint: "",
              model: "",
              audio_format: "flac",
              vad_filter: false,
              word_timestamps: false,
              temperature: 0,
              initial_prompt: "",
              ffmpeg_path: "ffmpeg",
              response_timeout_seconds: 30,
              transcription_timeout_seconds: 3600,
              pass_video_name: false,
            },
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

  it("loads settings, fetches live models, tests connection, and saves updated configuration", async () => {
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
            version: "1.0.0",
            reason: "",
            config: {
              api_mode: "whisper_asr",
              endpoint: "http://127.0.0.1:9000",
              model: "",
              audio_format: "flac",
              vad_filter: false,
              word_timestamps: false,
              temperature: 0,
              initial_prompt: "",
              ffmpeg_path: "ffmpeg",
              response_timeout_seconds: 30,
              transcription_timeout_seconds: 3600,
              pass_video_name: false,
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
              value: "Systran/faster-whisper-large-v3",
              label: "Systran/faster-whisper-large-v3",
            },
          ],
        }),
      ),
      http.post("/api/whisper/test", () =>
        HttpResponse.json({
          data: {
            ok: true,
            api_mode: "whisper_asr",
            server: "Whisper ASR Webservice",
            version: "1.8.0",
            latency_ms: 19,
            ffmpeg_available: true,
            ffmpeg_version: "ffmpeg 7.1",
            capabilities: ["vad_filter", "initial_prompt"],
            message: "Connected to Whisper ASR Webservice (1.8.0)",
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
            version: "1.0.0",
            reason: "",
            config: {
              api_mode: "whisper_asr",
              endpoint: "http://127.0.0.1:9000",
              model: "large-v3-turbo",
              audio_format: "flac",
              vad_filter: true,
              word_timestamps: false,
              temperature: 0,
              initial_prompt: "",
              ffmpeg_path: "ffmpeg",
              response_timeout_seconds: 30,
              transcription_timeout_seconds: 3600,
              pass_video_name: false,
            },
            api_key_configured: false,
            use_whisper_fallback: true,
            use_whisper_fallback_series: false,
          },
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<SettingsWhisperAIView />);

    const endpointInput = await screen.findByLabelText(/Endpoint URL/i);
    expect(endpointInput).toHaveValue("http://127.0.0.1:9000");

    await user.click(screen.getByRole("button", { name: /Test Connection/i }));
    expect(
      await screen.findByText(
        /Connected to Whisper ASR Webservice \(1\.8\.0\)/i,
      ),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: /Fetch Models/i }));
    const modelInput = screen.getByRole("combobox", { name: /^Model$/i });
    await user.clear(modelInput);
    await user.type(modelInput, "large-v3-turbo");

    await user.click(screen.getByLabelText(/Enable VAD Filter/i));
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
        model: "large-v3-turbo",
        vad_filter: true,
      }),
      use_whisper_fallback: true,
    });
  });
});

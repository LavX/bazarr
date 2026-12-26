/* eslint-disable camelcase -- API fixtures use backend field names */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import { ManualSearchView } from "@/components/modals/ManualSearchModal";
import FieldRenderer from "@/components/plugin-settings/FieldRenderer";
import { SourcesDrawer } from "@/pages/Settings/Providers/hub/SourcesDrawer";
import ModelDetailsCard from "@/pages/Settings/Translator/ModelDetails";
import AnnouncementCard from "@/pages/System/Announcements/Card";
import HarnessAuthSection from "@/pages/Translation/HarnessAuthSection";
import { KeyStart } from "@/pages/Translation/QuickStart";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import type { TranslationEngine } from "@/types/translation";

describe("external URL sink validation and ModelDetails fetch hardening", () => {
  beforeEach(() => {
    queryClient.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("strips unsafe help_url in FieldRenderer and renders clean https URLs", () => {
    const { rerender } = customRender(
      <FieldRenderer
        field={{
          key: "api_key",
          type: "text",
          label: "API Key",
          help: "Enter key.",
          help_url: "javascript:alert(1)",
        }}
        values={{}}
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.queryByRole("link", { name: "Learn more" }),
    ).not.toBeInTheDocument();

    rerender(
      <FieldRenderer
        field={{
          key: "api_key",
          type: "text",
          label: "API Key",
          help: "Enter key.",
          help_url: "https://example.test/docs",
        }}
        values={{}}
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByRole("link", { name: "Learn more" })).toHaveAttribute(
      "href",
      "https://example.test/docs",
    );
  });

  it("strips unsafe help_url in Translation KeyStart", () => {
    const engine: TranslationEngine = {
      id: 1,
      plugin_id: "ai_subtitle_translator",
      name: "AI Subtitle Translator",
      official: true,
      enabled: true,
      revision: 1,
      awaiting_secrets: false,
      configured: false,
      settings_version: 2,
      plugin_version: "1.0.0",
      values: {},
      secrets: {},
      connections: [],
      schema: {
        settings_version: 2,
        fields: [],
        endpoints: [],
        backend_types: {
          openrouter: {
            label: "OpenRouter",
            description: "OpenRouter",
            endpoints: ["https://openrouter.ai:443"],
            fields: [
              {
                key: "api_key",
                type: "secret",
                required: true,
                help_url: "data:text/html,<script>alert(1)</script>",
              },
            ],
          },
        },
      },
      plugin: {
        active: true,
        version: "1.0.0",
        name: "AI Subtitle Translator",
      },
    };

    customRender(
      <KeyStart
        engine={engine}
        onPin={vi.fn()}
        onBusy={vi.fn()}
        locked={false}
        onOpenSetup={vi.fn()}
      />,
    );
    expect(
      screen.queryByRole("link", { name: "Get a key" }),
    ).not.toBeInTheDocument();
  });

  it("renders non-HTTP provider URL as plain text in ManualSearchView", () => {
    customRender(
      <ManualSearchView
        item={
          {
            origin: "source",
            id: 1,
            path: "/media/movie.mkv",
          } as const
        }
        download={vi.fn().mockResolvedValue(undefined)}
        query={() => ({
          data: [
            {
              score: 95,
              language: "en",
              hearing_impaired: "False",
              forced: "False",
              provider: "evil_provider",
              url: "javascript:alert(1)",
              release_info: ["Movie.2025.1080p"],
              uploader: "tester",
              matches: [],
              dont_matches: [],
              subtitle: "sub-1",
            },
            {
              score: 90,
              language: "en",
              hearing_impaired: "False",
              forced: "False",
              provider: "good_provider",
              url: "https://subs.example.test/123",
              release_info: ["Movie.2025.1080p"],
              uploader: "tester",
              matches: [],
              dont_matches: [],
              subtitle: "sub-2",
            },
          ] as unknown as SearchResultType[],
          isFetching: false,
          isError: false,
          error: null,
          refetch: vi.fn().mockResolvedValue(undefined),
        })}
      />,
    );

    expect(
      screen.queryByRole("link", { name: "evil_provider" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("evil_provider")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "good_provider" })).toHaveAttribute(
      "href",
      "https://subs.example.test/123",
    );
  });

  it("omits unsafe announcement links in AnnouncementCard", () => {
    customRender(
      <AnnouncementCard
        announcement={{
          dismissible: true,
          hash: "abc",
          link: "file:///etc/passwd",
          text: "Security notice. Check details.",
          timestamp: "just now",
        }}
      />,
    );
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("renders unsafe catalog source URLs as plain text in SourcesDrawer", () => {
    server.use(
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
    );
    customRender(
      <SourcesDrawer
        opened
        onClose={vi.fn()}
        installedSourceUsage={{}}
        sources={[
          {
            id: "bad",
            name: "Bad Source",
            url: "javascript:alert(1)",
            trusted: false,
            official: false,
          },
          {
            id: "good",
            name: "Good Source",
            url: "https://github.com/LavX/bazarr-provider-catalog",
            trusted: true,
            official: true,
          },
        ]}
      />,
    );

    expect(
      screen.queryByRole("link", { name: "javascript:alert(1)" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("javascript:alert(1)")).toBeInTheDocument();
    expect(
      screen.getByRole("link", {
        name: "https://github.com/LavX/bazarr-provider-catalog",
      }),
    ).toHaveAttribute(
      "href",
      "https://github.com/LavX/bazarr-provider-catalog",
    );
  });

  it("refuses non-HTTP verification URLs in HarnessAuthSection", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/translation/harness/status", () =>
        HttpResponse.json({
          ready: true,
          managed_service_ready: true,
          managed_containers_available: true,
          external_url: "",
          has_external_token: false,
          harnesses: {
            codex: { authenticated: false, method: null },
            claude: { authenticated: false, method: null },
            opencode: { authenticated: false, method: null },
          },
        }),
      ),
      http.post("/api/translation/harness/codex/auth/start", () =>
        HttpResponse.json({
          session_id: "sess-1",
          verification_url: "javascript:alert(1)",
          user_code: "ABCD-1234",
          needs_code: false,
          status: "awaiting_code",
        }),
      ),
    );

    customRender(<HarnessAuthSection harness="codex" />);
    const btn = await screen.findByRole("button", {
      name: "Sign in with ChatGPT",
    });
    await waitFor(() => expect(btn).toBeEnabled());
    await user.click(btn);

    expect(await screen.findByText(/ABCD-1234/)).toBeInTheDocument();
    expect(screen.getByText(/the verification link/)).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("hardens ModelDetails OpenRouter fetch with credentials omit, no-referrer, and response.ok check", async () => {
    const fetcher = vi.fn().mockResolvedValue({
      ok: false,
      status: 503,
      json: async () => ({ data: [] }),
    });
    vi.stubGlobal("fetch", fetcher);

    customRender(<ModelDetailsCard modelId="openai/gpt-4o-mini" />);

    expect(
      await screen.findByText(
        /Model details unavailable for openai\/gpt-4o-mini/,
      ),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(fetcher).toHaveBeenCalledWith(
        "https://openrouter.ai/api/v1/models",
        expect.objectContaining({
          credentials: "omit",
          referrerPolicy: "no-referrer",
        }),
      ),
    );
  });
});

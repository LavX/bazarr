/* eslint-disable camelcase -- transport field names match API contract. */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import type { TranslationHarnessStatus } from "@/types/translation";
import HarnessPanel from "./HarnessPanel";

function makeStatus(
  overrides: Partial<TranslationHarnessStatus> = {},
): TranslationHarnessStatus {
  return {
    external_url: "",
    external_source: "",
    has_external_token: false,
    managed_containers_available: true,
    managed_containers_reason: "",
    managed_service_installed: true,
    managed_service_ready: true,
    ready: true,
    sentinel_url: "http://ai-harness.bazarr.internal:8080/v1",
    harnesses: {
      claude: {
        authenticated: false,
        method: null,
        models: [
          { id: "claude/sonnet", label: "Claude Sonnet (claude -p)" },
          { id: "claude/haiku", label: "Claude Haiku (claude -p)" },
        ],
        connection: null,
      },
      codex: {
        authenticated: false,
        method: null,
        models: [{ id: "codex/gpt-5.4", label: "GPT-5.4 (Codex CLI)" }],
        connection: null,
      },
      opencode: {
        authenticated: false,
        method: null,
        models: [
          { id: "opencode/big-pickle", label: "Big Pickle (OpenCode Free)" },
        ],
        connection: null,
      },
    },
    ...overrides,
  };
}

let state: TranslationHarnessStatus;
let calls: Array<{ method: string; path: string; body: unknown }>;

beforeEach(() => {
  queryClient.clear();
  calls = [];
  state = makeStatus();

  server.use(
    http.get("/api/translation/harness/status", () => HttpResponse.json(state)),
    http.put("/api/translation/harness/config", async ({ request }) => {
      const body = (await request.json()) as {
        external_url: string;
        external_token?: string;
      };
      calls.push({ method: "PUT", path: "/config", body });
      state = {
        ...state,
        external_url: body.external_url,
        external_source: body.external_url ? "settings" : "",
        has_external_token: Boolean(body.external_token),
        ready: Boolean(body.external_url) || state.managed_service_ready,
      };
      return HttpResponse.json({
        external_url: state.external_url,
        has_token: state.has_external_token,
      });
    }),
    http.post(
      "/api/translation/harness/:harness/auth/token",
      async ({ params, request }) => {
        const harness = params.harness as "claude" | "codex" | "opencode";
        const body = (await request.json()) as Record<string, string>;
        calls.push({ method: "POST", path: `/${harness}/auth/token`, body });
        const method = harness === "opencode" ? body.mode || "zen" : "oauth";
        state = {
          ...state,
          harnesses: {
            ...state.harnesses,
            [harness]: {
              ...state.harnesses[harness],
              authenticated: true,
              method,
            },
          },
        };
        return HttpResponse.json({
          harness,
          authenticated: true,
          method,
        });
      },
    ),
    http.post(
      "/api/translation/harness/:harness/connect",
      async ({ params, request }) => {
        const harness = params.harness as "claude" | "codex" | "opencode";
        const body = (await request.json()) as { model: string };
        calls.push({ method: "POST", path: `/${harness}/connect`, body });
        state = {
          ...state,
          harnesses: {
            ...state.harnesses,
            [harness]: {
              ...state.harnesses[harness],
              connection: {
                id: 1,
                model: body.model,
                enabled: true,
              },
            },
          },
        };
        return HttpResponse.json({
          connection: {
            id: 1,
            model: body.model,
            enabled: true,
          },
        });
      },
    ),
    http.delete("/api/translation/harness/:harness/auth", ({ params }) => {
      const harness = params.harness as "claude" | "codex" | "opencode";
      calls.push({ method: "DELETE", path: `/${harness}/auth`, body: null });
      state = {
        ...state,
        harnesses: {
          ...state.harnesses,
          [harness]: {
            ...state.harnesses[harness],
            authenticated: false,
            method: null,
          },
        },
      };
      return HttpResponse.json({ cleared: harness });
    }),
  );
});

describe("HarnessPanel", () => {
  it("shows managed-ready state, saves Claude token, connects back end, and clears auth", async () => {
    const user = userEvent.setup();
    customRender(<HarnessPanel />);

    expect(
      await screen.findByText("Managed AI Harness ready"),
    ).toBeInTheDocument();

    const claudeInput = screen.getByLabelText(
      "Claude setup-token or Anthropic API key",
    );
    await user.type(claudeInput, "sk-ant-oat01-frontend-test-token");
    await user.click(screen.getAllByRole("button", { name: "Save key" })[0]);

    expect(
      await screen.findByText(
        "Saved encrypted Claude Code (claude -p) credentials.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Signed in (oauth)")).toBeInTheDocument();

    const addButtons = screen.getAllByRole("button", {
      name: "Add to back ends",
    });
    expect(addButtons[0]).toBeEnabled();
    await user.click(addButtons[0]);

    expect(
      await screen.findByText(
        "Added claude/sonnet to AI Subtitle Translator back ends.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Connected: claude/sonnet")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Clear" }));
    expect(
      await screen.findByText(
        "Cleared saved Claude Code (claude -p) credentials.",
      ),
    ).toBeInTheDocument();
    expect(calls.map((c) => `${c.method} ${c.path}`)).toEqual([
      "POST /claude/auth/token",
      "POST /claude/connect",
      "DELETE /claude/auth",
    ]);
  });

  it("shows install prompt and lets user save an External AI Harness URL", async () => {
    state = makeStatus({
      managed_containers_available: true,
      managed_service_installed: false,
      managed_service_ready: false,
      ready: false,
    });
    const user = userEvent.setup();
    customRender(<HarnessPanel />);

    expect(
      await screen.findByText("Managed service not installed"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Open Plugin Hub" }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "External URL" }));
    await user.type(
      screen.getByLabelText("External AI Harness URL"),
      "http://ai-harness.lan:8195",
    );
    await user.click(screen.getByRole("button", { name: "Save URL" }));

    expect(
      await screen.findByText("External harness configured"),
    ).toBeInTheDocument();

    state = { ...state, has_external_token: true };
    await user.type(
      screen.getByLabelText("Bearer token (optional)"),
      "tok-secret-1234",
    );
    await user.click(screen.getByRole("button", { name: "Save URL" }));
    expect(
      await screen.findByRole("button", { name: "Clear token" }),
    ).toBeInTheDocument();
  });

  it("explains when managed containers are unavailable", async () => {
    state = makeStatus({
      managed_containers_available: false,
      managed_containers_reason: "Docker socket disabled",
      managed_service_installed: false,
      managed_service_ready: false,
      ready: false,
    });
    customRender(<HarnessPanel />);

    expect(
      await screen.findByText("Managed containers unavailable"),
    ).toBeInTheDocument();
    expect(screen.getByText(/Docker socket disabled/)).toBeInTheDocument();
  });

  it("supports OpenCode key save and Codex device-code sign-in polling", async () => {
    let pollCount = 0;
    server.use(
      http.post("/api/translation/harness/codex/auth/start", () =>
        HttpResponse.json({
          session_id: "sess-12345678",
          status: "pending",
          verification_url: "https://auth.openai.com/codex/device",
          user_code: "WXYZ-5678",
        }),
      ),
      http.get("/api/translation/harness/codex/auth/poll/sess-12345678", () => {
        pollCount += 1;
        state = {
          ...state,
          harnesses: {
            ...state.harnesses,
            codex: {
              ...state.harnesses.codex,
              authenticated: true,
              method: "device_auth",
            },
          },
        };
        return HttpResponse.json({
          session_id: "sess-12345678",
          status: "complete",
          verification_url: "https://auth.openai.com/codex/device",
          user_code: "WXYZ-5678",
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<HarnessPanel />);

    await screen.findByText("OpenCode (opencode run)");
    await user.type(screen.getByLabelText("API key"), "oc-zen-test");
    await user.click(screen.getAllByRole("button", { name: "Save key" })[1]);
    expect(
      await screen.findByText(
        "Saved encrypted OpenCode (opencode run) credentials.",
      ),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Sign in with ChatGPT" }),
    );
    expect(await screen.findByText("WXYZ-5678")).toBeInTheDocument();

    await waitFor(
      () => {
        expect(pollCount).toBeGreaterThanOrEqual(1);
        expect(
          screen.getByText(
            "Codex CLI sign-in completed and saved encrypted on Bazarr+.",
          ),
        ).toBeInTheDocument();
      },
      { timeout: 5000 },
    );
    expect(screen.getByText("Signed in (device_auth)")).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Paste auth.json / API key instead" }),
    );
    expect(screen.getAllByRole("button", { name: "Clear" })).toHaveLength(2);
  });
});

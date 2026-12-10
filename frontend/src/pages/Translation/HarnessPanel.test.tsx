/* eslint-disable camelcase -- transport field names match API contract. */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import type {
  HarnessName,
  TranslationBackendType,
  TranslationEngine,
  TranslationHarnessStatus,
} from "@/types/translation";
import BackendList from "./BackendList";
import { engine as makeEngine } from "./fixtures";
import { MANAGED_HARNESS_URL } from "./model";

function makeStatus(
  overrides: Partial<TranslationHarnessStatus> = {},
): TranslationHarnessStatus {
  return {
    external_url: "http://ai-harness:8195",
    external_source: "env",
    has_external_token: true,
    managed_containers_available: true,
    managed_containers_reason: "",
    managed_service_installed: false,
    managed_service_ready: false,
    ready: true,
    sentinel_url: MANAGED_HARNESS_URL,
    harnesses: {
      claude: { authenticated: false, method: null },
      codex: { authenticated: false, method: null },
      opencode: { authenticated: false, method: null },
    },
    ...overrides,
  };
}

function harnessSchema(
  label: string,
  defaultModel: string,
  description: string,
): TranslationBackendType {
  return {
    label,
    description,
    endpoints: ["https://models.dev:443"],
    fields: [
      {
        key: "model",
        type: "options",
        label: "Model",
        default: defaultModel,
        required: true,
      },
      {
        key: "base_url",
        type: "text",
        label: "AI Harness address",
        default: MANAGED_HARNESS_URL,
        destination: true,
        required: true,
        group: "Harness server",
      },
      {
        key: "api_key",
        type: "secret",
        label: "Harness bearer token",
        group: "Harness server",
      },
      {
        key: "temperature",
        type: "number",
        label: "Temperature",
        default: 0.3,
        min: 0,
        max: 2,
        group: "Tuning",
      },
      {
        key: "batch_size",
        type: "integer",
        label: "Lines per request",
        default: 80,
        min: 10,
        max: 300,
        group: "Tuning",
      },
      {
        key: "parallel_batches",
        type: "integer",
        label: "Requests in parallel",
        default: 1,
        min: 1,
        max: 4,
        group: "Tuning",
      },
    ],
  };
}

const OPTIONS_BY_TYPE: Record<
  string,
  Array<{ id: string; name: string; context_length?: number }>
> = {
  claude_code: [
    { id: "claude/sonnet", name: "Claude Sonnet (alias)" },
    {
      id: "claude/claude-sonnet-5",
      name: "Claude Sonnet 5 (claude-sonnet-5)",
      context_length: 200000,
    },
  ],
  codex_cli: [
    { id: "codex/gpt-5.4", name: "GPT-5.4 (gpt-5.4)", context_length: 400000 },
    {
      id: "codex/gpt-5.3-codex",
      name: "GPT-5.3 Codex (gpt-5.3-codex)",
      context_length: 400000,
    },
  ],
  opencode: [
    {
      id: "opencode/big-pickle",
      name: "Big Pickle [Free] (big-pickle)",
      context_length: 200000,
    },
    {
      id: "opencode/opencode-go/minimax-m2.7",
      name: "MiniMax M2.7 [OpenCode Go] (minimax-m2.7)",
      context_length: 204800,
    },
  ],
};

let statusState: TranslationHarnessStatus;
let createdPayloads: unknown[];
let optionRequests: Array<{ backend_type: string; values: unknown }>;
let engineFixture: TranslationEngine;

beforeEach(() => {
  queryClient.clear();
  createdPayloads = [];
  optionRequests = [];
  statusState = makeStatus();
  const baseEngine = makeEngine({
    id: 1,
    plugin_id: "ai_translator",
    connections: [],
  });
  engineFixture = {
    ...baseEngine,
    schema: {
      ...baseEngine.schema!,
      backend_types: {
        ...baseEngine.schema!.backend_types,
        claude_code: harnessSchema(
          "Claude Code",
          "claude/sonnet",
          "Runs Claude Code (claude -p) inside the isolated AI Harness container.",
        ),
        codex_cli: harnessSchema(
          "Codex CLI",
          "codex/gpt-5.4",
          "Runs OpenAI Codex CLI (codex exec) inside the isolated AI Harness container.",
        ),
        opencode: harnessSchema(
          "OpenCode",
          "opencode/big-pickle",
          "Runs OpenCode (opencode run) inside the isolated AI Harness container.",
        ),
      },
    },
  };

  server.use(
    http.get("/api/translation/harness/status", () =>
      HttpResponse.json(statusState),
    ),
    http.post("/api/translation/engines/:id/options", async ({ request }) => {
      const body = (await request.json()) as {
        backend_type: string;
        field: string;
        values: unknown;
      };
      optionRequests.push({
        backend_type: body.backend_type,
        values: body.values,
      });
      const items = OPTIONS_BY_TYPE[body.backend_type] ?? [];
      return HttpResponse.json({
        available: true,
        items,
        reason: "",
      });
    }),
    http.post(
      "/api/translation/engines/:id/connections",
      async ({ request }) => {
        const body = (await request.json()) as {
          backend_type: string;
          values: Record<string, unknown>;
        };
        createdPayloads.push(body);
        return HttpResponse.json({
          connection: {
            id: 99,
            instance_id: 1,
            position: 0,
            backend_type: body.backend_type,
            plugin_id: "",
            enabled: true,
            usable: true,
            awaiting_secrets: false,
            revision: 1,
            settings_version: 2,
            model: String(body.values.model ?? "codex/gpt-5.4"),
            values: {
              base_url: MANAGED_HARNESS_URL,
              ...body.values,
            },
            secrets: {},
          },
        });
      },
    ),
    http.post(
      "/api/translation/harness/:harness/auth/token",
      async ({ params, request }) => {
        const harness = params.harness as HarnessName;
        const body = (await request.json()) as Record<string, string>;
        const method = body.mode || "oauth";
        statusState = {
          ...statusState,
          harnesses: {
            ...statusState.harnesses,
            [harness]: {
              authenticated: true,
              method,
            },
          },
        };
        return HttpResponse.json({ harness, authenticated: true, method });
      },
    ),
    http.delete("/api/translation/harness/:harness/auth", ({ params }) => {
      const harness = params.harness as HarnessName;
      statusState = {
        ...statusState,
        harnesses: {
          ...statusState.harnesses,
          [harness]: {
            authenticated: false,
            method: null,
          },
        },
      };
      return HttpResponse.json({ cleared: harness });
    }),
  );
});

describe("CLI AI harness back ends in BackendList", () => {
  it("lists schema-driven Claude Code, Codex CLI, and OpenCode, omits unknown prices, and saves Codex CLI with device login", async () => {
    server.use(
      http.post("/api/translation/harness/codex/auth/start", () =>
        HttpResponse.json({
          session_id: "codex-sess-1234",
          harness: "codex",
          status: "pending",
          verification_url: "https://auth.openai.com/codex/device",
          user_code: "ABCD-5678",
          needs_code: false,
        }),
      ),
      http.get(
        "/api/translation/harness/codex/auth/poll/codex-sess-1234",
        () => {
          statusState = {
            ...statusState,
            harnesses: {
              ...statusState.harnesses,
              codex: {
                authenticated: true,
                method: "device_auth",
              },
            },
          };
          return HttpResponse.json({
            session_id: "codex-sess-1234",
            harness: "codex",
            status: "complete",
            verification_url: "https://auth.openai.com/codex/device",
            user_code: "ABCD-5678",
            needs_code: false,
          });
        },
      ),
    );

    const user = userEvent.setup();
    customRender(<BackendList engine={engineFixture} canTest />);

    await user.click(screen.getByRole("button", { name: "Add a back end" }));
    expect(
      await screen.findByRole("menuitem", {
        name: "Claude Code",
        hidden: true,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Codex CLI", hidden: true }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "OpenCode", hidden: true }),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("menuitem", { name: "Codex CLI", hidden: true }),
    );
    expect(
      await screen.findByRole("heading", { name: "New back end: Codex CLI" }),
    ).toBeInTheDocument();

    // Managed harness editor hides redundant Harness server address/bearer token fields while keeping Tuning fields.
    expect(
      screen.queryByLabelText(/AI Harness address/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByLabelText(/Harness bearer token/i),
    ).not.toBeInTheDocument();
    expect(screen.getByLabelText("Lines per request")).toBeInTheDocument();

    // Wait for schema-driven ModelPicker options and confirm unpriced harness models never render "price unknown".
    const modelInput = await screen.findByPlaceholderText("Pick a model");
    await user.click(modelInput);
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getAllByText("400k context").length).toBeGreaterThan(
      0,
    );
    expect(
      within(listbox).queryByText(/price unknown/i),
    ).not.toBeInTheDocument();
    await user.click(
      within(listbox).getByText("GPT-5.3 Codex (gpt-5.3-codex)"),
    );

    await user.click(
      screen.getByRole("button", { name: "Sign in with ChatGPT" }),
    );
    expect(await screen.findByText("ABCD-5678")).toBeInTheDocument();
    await waitFor(
      () => {
        expect(
          screen.getByText(
            "Codex CLI sign-in completed and saved encrypted on Bazarr+.",
          ),
        ).toBeInTheDocument();
      },
      { timeout: 5000 },
    );

    await user.click(screen.getByRole("button", { name: "Add back end" }));
    await waitFor(() => expect(createdPayloads).toHaveLength(1));
    expect(createdPayloads[0]).toMatchObject({
      backend_type: "codex_cli",
      accept_destinations: [MANAGED_HARNESS_URL],
      values: {
        model: "codex/gpt-5.3-codex",
      },
    });
  });

  it("supports Claude Code browser OAuth code paste and refetches OpenCode options on Use free models", async () => {
    server.use(
      http.post("/api/translation/harness/claude/auth/start", () =>
        HttpResponse.json({
          session_id: "claude-sess-1234",
          harness: "claude",
          status: "awaiting_code",
          verification_url: "https://claude.ai/oauth/authorize?state=abc",
          user_code: null,
          needs_code: true,
        }),
      ),
      http.post(
        "/api/translation/harness/claude/auth/code/claude-sess-1234",
        () => {
          statusState = {
            ...statusState,
            harnesses: {
              ...statusState.harnesses,
              claude: {
                authenticated: true,
                method: "claude_oauth",
              },
            },
          };
          return HttpResponse.json({
            session_id: "claude-sess-1234",
            harness: "claude",
            status: "complete",
            verification_url: "https://claude.ai/oauth/authorize?state=abc",
            user_code: null,
            needs_code: true,
          });
        },
      ),
    );

    const user = userEvent.setup();
    customRender(<BackendList engine={engineFixture} canTest />);

    await user.click(screen.getByRole("button", { name: "Add a back end" }));
    await user.click(
      await screen.findByRole("menuitem", {
        name: "Claude Code",
        hidden: true,
      }),
    );
    await user.click(
      screen.getByRole("button", { name: "Sign in with Claude" }),
    );
    expect(
      await screen.findByRole("link", { name: "Claude sign-in page" }),
    ).toBeInTheDocument();

    await user.type(
      screen.getByLabelText("2. Paste the authorization code from Claude"),
      "oauth-code#state123",
    );
    await user.click(screen.getByRole("button", { name: "Complete sign-in" }));
    expect(
      await screen.findByText(
        "Claude Code sign-in completed and saved encrypted on Bazarr+.",
      ),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.click(screen.getByRole("button", { name: "Add a back end" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "OpenCode", hidden: true }),
    );

    await waitFor(() =>
      expect(
        optionRequests.filter((req) => req.backend_type === "opencode").length,
      ).toBeGreaterThanOrEqual(1),
    );
    const beforeFreeCount = optionRequests.filter(
      (req) => req.backend_type === "opencode",
    ).length;

    await user.click(screen.getByRole("button", { name: "Use free models" }));
    expect(
      await screen.findByText(
        "OpenCode free models enabled (no sign-in required).",
      ),
    ).toBeInTheDocument();

    await waitFor(() =>
      expect(
        optionRequests.filter((req) => req.backend_type === "opencode").length,
      ).toBeGreaterThan(beforeFreeCount),
    );
  });

  it("continues polling Claude authentication after code submission returns pending with needs_code", async () => {
    let pollCalls = 0;
    server.use(
      http.post("/api/translation/harness/claude/auth/start", () =>
        HttpResponse.json({
          session_id: "claude-sess-delayed",
          harness: "claude",
          status: "awaiting_code",
          verification_url: "https://claude.ai/oauth/authorize?state=delayed",
          user_code: null,
          needs_code: true,
        }),
      ),
      http.post(
        "/api/translation/harness/claude/auth/code/claude-sess-delayed",
        () =>
          HttpResponse.json({
            session_id: "claude-sess-delayed",
            harness: "claude",
            status: "pending",
            verification_url: "https://claude.ai/oauth/authorize?state=delayed",
            user_code: null,
            needs_code: true,
          }),
      ),
      http.get(
        "/api/translation/harness/claude/auth/poll/claude-sess-delayed",
        () => {
          pollCalls += 1;
          statusState = {
            ...statusState,
            harnesses: {
              ...statusState.harnesses,
              claude: {
                authenticated: true,
                method: "claude_oauth",
              },
            },
          };
          return HttpResponse.json({
            session_id: "claude-sess-delayed",
            harness: "claude",
            status: "complete",
            verification_url: null,
            user_code: null,
            needs_code: true,
          });
        },
      ),
    );

    const user = userEvent.setup();
    customRender(<BackendList engine={engineFixture} canTest />);

    await user.click(screen.getByRole("button", { name: "Add a back end" }));
    await user.click(
      await screen.findByRole("menuitem", {
        name: "Claude Code",
        hidden: true,
      }),
    );
    await user.click(
      screen.getByRole("button", { name: "Sign in with Claude" }),
    );
    expect(
      await screen.findByRole("link", { name: "Claude sign-in page" }),
    ).toBeInTheDocument();

    await user.type(
      screen.getByLabelText("2. Paste the authorization code from Claude"),
      "delayed-code#state",
    );
    await user.click(screen.getByRole("button", { name: "Complete sign-in" }));
    expect(
      await screen.findByText(
        "Authorization code submitted. Waiting for Claude Code to finish signing in...",
      ),
    ).toBeInTheDocument();

    await waitFor(
      () => {
        expect(pollCalls).toBeGreaterThanOrEqual(1);
        expect(
          screen.getByText(
            "Claude Code sign-in completed and saved encrypted on Bazarr+.",
          ),
        ).toBeInTheDocument();
      },
      { timeout: 5000 },
    );
  });

  it("bounds and scrolls the Add a back end dropdown so bottom entries remain reachable", async () => {
    const user = userEvent.setup();
    customRender(<BackendList engine={engineFixture} canTest />);

    await user.click(screen.getByRole("button", { name: "Add a back end" }));

    const customItem = await screen.findByRole("menuitem", {
      name: "Custom",
      hidden: true,
    });
    const dropdown = screen.getByRole("menu", { hidden: true });
    expect(dropdown).toHaveStyle({
      overflowY: "auto",
      maxHeight: "min(60vh, 420px)",
    });

    await user.click(customItem);
    expect(screen.getByText("New back end: Custom")).toBeInTheDocument();
  });
});

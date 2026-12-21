/* eslint-disable camelcase -- transport names. */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import DefaultsPanel from "./DefaultsPanel";

function setupServer({
  installations,
  translatorSettings = {},
  onPostSettings,
}: {
  installations: Array<Record<string, unknown>>;
  translatorSettings?: Record<string, unknown>;
  onPostSettings?: (body: Record<string, string>) => void;
}) {
  server.use(
    http.get("/api/plugins/installations", () =>
      HttpResponse.json({ data: installations }),
    ),
    http.get("/api/system/settings", () =>
      HttpResponse.json({
        general: {},
        translator: {
          default_score: 50,
          min_source_score: 90,
          min_source_wait_minutes: 0,
          translator_info: false,
          openrouter_max_concurrent: 2,
          ...translatorSettings,
        },
      }),
    ),
    http.post("/api/system/settings", async ({ request }) => {
      const form = Object.fromEntries(
        Array.from((await request.formData()).entries()).map(([k, v]) => [
          k,
          String(v),
        ]),
      );
      onPostSettings?.(form);
      return new HttpResponse(null, { status: 204 });
    }),
  );
}

describe("Translation DefaultsPanel Context Memory toggle", () => {
  it("hides the Context section when no context_memory.v1 plugin is installed", async () => {
    setupServer({
      installations: [
        {
          provider_id: "other_plugin",
          state: "active",
          enabled: true,
          manifest: { provides: ["subtitle_tool.v1"] },
        },
      ],
    });

    customRender(<DefaultsPanel />);

    expect(
      await screen.findByRole("switch", { name: /Add a credit line/ }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("switch", {
        name: /Use Context Memory for AI translations/,
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "Context" }),
    ).not.toBeInTheDocument();
  });

  it("hides the Context section when a context_memory.v1 plugin is disabled", async () => {
    setupServer({
      installations: [
        {
          provider_id: "context_memory",
          state: "active",
          enabled: false,
          manifest: { provides: ["context_memory.v1"] },
        },
      ],
    });

    customRender(<DefaultsPanel />);

    expect(
      await screen.findByRole("switch", { name: /Add a credit line/ }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("switch", {
        name: /Use Context Memory for AI translations/,
      }),
    ).not.toBeInTheDocument();
  });

  it("shows the switch checked by default when an enabled context_memory.v1 plugin is installed and saves false when toggled off", async () => {
    const user = userEvent.setup();
    const posted: Array<Record<string, string>> = [];
    setupServer({
      installations: [
        {
          provider_id: "context_memory",
          state: "active",
          enabled: true,
          manifest: { provides: ["context_memory.v1"] },
        },
      ],
      onPostSettings: (body) => posted.push(body),
    });

    customRender(<DefaultsPanel />);

    const toggle = await screen.findByRole("switch", {
      name: /Use Context Memory for AI translations/,
    });
    expect(toggle).toBeChecked();

    await user.click(toggle);
    expect(toggle).not.toBeChecked();

    await user.click(screen.getByRole("button", { name: "Save defaults" }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toEqual({
      "settings-translator-use_context_memory": "false",
    });
  });
});

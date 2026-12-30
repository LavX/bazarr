/* eslint-disable camelcase -- transport names. */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { plainSummary } from "@/components/plugin-consent/fixtures";
import { act, customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import type {
  TranslationConnection,
  TranslationEngine,
  TranslationState,
} from "@/types/translation";
import {
  connection,
  engine,
  engineInstallations,
  inputsHolding,
  job,
  lingarr,
  second,
  SECRET,
} from "./fixtures";
import TranslationView from ".";

let state: TranslationState;
let calls: Array<{ method: string; path: string; body: unknown }>;
/** The back-end types a model list was asked for. */
let optionsAsked: string[];

function record(method: string, path: string, body: unknown) {
  calls.push({ method, path, body });
}

beforeEach(() => {
  calls = [];
  optionsAsked = [];
  window.history.replaceState({}, "", "/");
  state = {
    enabled: true,
    engine: 1,
    fallback_engine: 2,
    instances: [second, engine()],
  };
  server.use(
    http.get("/api/translation/state", () => HttpResponse.json(state)),
    http.get("/api/plugins/installations", () =>
      HttpResponse.json({ data: engineInstallations(state.instances) }),
    ),
    // The state lists no capabilities, so the page must not ask for any of these.
    http.get("/api/translation/summary", () => {
      record("get", "summary", null);
      return new HttpResponse(null, { status: 404 });
    }),
    http.get("/api/translation/queue", () => {
      record("get", "queue", null);
      return new HttpResponse(null, { status: 404 });
    }),
    http.get("/api/translation/history", () =>
      HttpResponse.json({ data: [], total: 0 }),
    ),
    http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
    http.get("/api/system/settings", () =>
      HttpResponse.json({
        general: {},
        translator: {
          default_score: 50,
          min_source_score: 90,
          translator_info: true,
          openrouter_max_concurrent: 2,
        },
      }),
    ),
    // As the server answers: a model list only for a back-end type the engine has, a refusal for any other.
    http.post(
      "/api/translation/engines/:id/options",
      async ({ request, params }) => {
        const { backend_type } = (await request.json()) as {
          backend_type: string;
        };
        optionsAsked.push(backend_type);
        const owner = state.instances.find(
          (item) => item.id === Number(params.id),
        );
        if (!owner?.schema?.backend_types[backend_type]) {
          return HttpResponse.json(
            {
              error: "bad_request",
              message: `${owner?.name ?? "The engine"} has no back end of type ${backend_type}`,
            },
            { status: 400 },
          );
        }
        return HttpResponse.json({
          available: false,
          items: [],
          reason: "none",
        });
      },
    ),
  );
});

// The add menu's items are asked for with `hidden`: the menu hides itself when its button has no
// place on screen, and in these tests nothing has a size.
async function showPage() {
  window.history.replaceState({}, "", "/?tab=engine");
  customRender(<TranslationView />);
  return screen.findByRole("radiogroup", { name: "Engine" });
}

afterEach(() => {
  window.history.replaceState({}, "", "/");
});

const row = (name: string) =>
  screen
    .getAllByRole("listitem")
    .find((item) =>
      within(item).queryByRole("button", { name: `Edit ${name}` }),
    )!;

async function openEditor(name: string) {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: `Edit ${name}` }));
  return row(name);
}

describe("Translation page", () => {
  it("lists the official engine first, then installed engines, then None, with back ends in order", async () => {
    const group = await showPage();
    const radios = within(group).getAllByRole("radio");
    expect(
      radios.map((item) => item.getAttribute("aria-describedby")),
    ).toHaveLength(3);
    expect(radios[0]).toHaveAccessibleName(/AI Subtitle Translator/);
    expect(radios[0]).toHaveAccessibleName(/Official/);
    expect(radios[0]).toBeChecked();
    expect(radios[1]).toHaveAccessibleName("Google Translate");
    expect(radios[2]).toHaveAccessibleName("None");
    const names = screen
      .getAllByRole("button", { name: /^Edit / })
      .map((item) => item.getAttribute("aria-label"));
    expect(names).toEqual([
      "Edit OpenAI compatible, model-1",
      "Edit OpenAI compatible, model-2",
    ]);
  });

  it("picks an engine through the pointers route and shows the notice", async () => {
    server.use(
      http.put("/api/translation/pointers", async ({ request }) => {
        record("put", "pointers", await request.json());
        return HttpResponse.json({
          engine: 2,
          fallback_engine: null,
          notices: [
            {
              code: "fallback_reset",
              message: "The fallback engine was reset.",
              instance_id: 2,
            },
          ],
        });
      }),
    );
    const user = userEvent.setup();
    const group = await showPage();
    await user.click(
      within(group).getByRole("radio", { name: "Google Translate" }),
    );
    await waitFor(() =>
      expect(calls).toEqual([
        { method: "put", path: "pointers", body: { engine: 2 } },
      ]),
    );
    expect(
      await screen.findByText("The fallback engine was reset."),
    ).toBeVisible();
  });

  it("turns translation off with None", async () => {
    server.use(
      http.put("/api/translation/pointers", async ({ request }) => {
        record("put", "pointers", await request.json());
        return HttpResponse.json({
          engine: null,
          fallback_engine: null,
          notices: [],
        });
      }),
    );
    const user = userEvent.setup();
    const group = await showPage();
    await user.click(within(group).getByRole("radio", { name: "None" }));
    await waitFor(() =>
      expect(calls).toEqual([
        { method: "put", path: "pointers", body: { engine: null } },
      ]),
    );
  });

  it("shows only an update chip for a plugin update, linked to the hub", async () => {
    state = {
      ...state,
      instances: [
        second,
        engine({
          plugin: {
            name: "AI Subtitle Translator",
            version: "2.2.0",
            active: true,
            update_version: "2.3.0",
          },
        }),
      ],
    };
    await showPage();
    const chip = screen.getByRole("link", { name: "Update available" });
    expect(chip).toHaveAttribute("href", "/plugin-hub?tab=updates");
    expect(
      screen.queryByRole("button", { name: /^Update/ }),
    ).not.toBeInTheDocument();
  });

  it("saves engine settings by typing, keeps the secret out of the screen, and sends the revision", async () => {
    server.use(
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        record("patch", "engine", await request.json());
        return HttpResponse.json({
          engine: engine({ revision: 4 }),
          notices: [],
        });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    const credit = screen.getByLabelText("Credit line");
    await user.clear(credit);
    await user.type(credit, "Made with care");
    await user.type(
      screen.getByPlaceholderText(
        "Saved, ending WXYZ. Leave empty to keep it.",
      ),
      SECRET,
    );
    await user.click(
      screen.getByRole("button", { name: "Save engine settings" }),
    );
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({
      expected_revision: 3,
      values: { credit_line: "Made with care", service_token: SECRET },
      clear_secrets: [],
      accept_destinations: [],
    });
    // Once saved, the secret is nowhere on the page: not in the text, and not left in its input.
    await waitFor(() => expect(inputsHolding(SECRET)).toHaveLength(0));
    expect(document.body.textContent).not.toContain(SECRET);
    expect(
      screen.getByPlaceholderText(
        "Saved, ending WXYZ. Leave empty to keep it.",
      ),
    ).toHaveValue("");
  });

  // An engine that a plugin update turned off: off, and flagged for a look.
  const heldBack = () =>
    engine({ enabled: false, awaiting_secrets: true, configured: false });
  // An engine whose plugin declares nothing to set.
  const bare = (patch: Partial<TranslationEngine> = {}) =>
    engine({
      values: {},
      secrets: {},
      connections: [],
      schema: {
        settings_version: 1,
        endpoints: [],
        fields: [],
        backend_types: {},
      },
      ...patch,
    });
  const powerSwitch = (name = "AI Subtitle Translator") =>
    screen.getByRole("switch", { name: `Turn ${name} on or off` });

  it("says under its name why an engine an update turned off is off, and what to do", async () => {
    state = { ...state, engine: null, instances: [second, heldBack()] };
    const group = await showPage();
    expect(powerSwitch()).not.toBeChecked();
    expect(
      screen.getByText("Turned off until its settings are checked"),
    ).toBeVisible();
    expect(
      screen.getByText(/usually because a plugin update changed/),
    ).toHaveTextContent(
      "Check the engine settings below and save them, then turn it on with the switch beside its name.",
    );
    // The flag it carries is the one a changed address sets, and nothing here blames an address.
    expect(screen.queryByText(/address changed/)).toBeNull();
    expect(screen.queryByText("Enter the keys again")).toBeNull();
    // Its card in the list says the same, in short.
    expect(within(group).getByText("Needs a review")).toBeVisible();
    // No engine is picked any more, and the line at the top of the page names the one to look at.
    expect(
      within(
        screen.getByRole("group", { name: "Translation status" }),
      ).getByText(
        "AI Subtitle Translator was turned off and needs a look. Open its set-up to turn it on again.",
      ),
    ).toBeVisible();
  });

  it("turns an engine that an update switched off back on, and the form saves on top of that", async () => {
    state = { ...state, instances: [second, heldBack()] };
    server.use(
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        const body = (await request.json()) as { enabled?: boolean };
        record("patch", "engine", body);
        if (body.enabled) {
          state = { ...state, instances: [second, engine({ revision: 4 })] };
        }
        return HttpResponse.json({
          engine: engine({ revision: 4 }),
          notices: [],
        });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    expect(powerSwitch()).not.toBeChecked();
    await user.click(powerSwitch());
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ enabled: true, expected_revision: 3 });
    await waitFor(() => expect(powerSwitch()).toBeChecked());
    await waitFor(() =>
      expect(
        screen.queryByText("Turned off until its settings are checked"),
      ).toBeNull(),
    );
    // The switch moved the revision on; the form it left alone is still current for the next save.
    await user.click(
      screen.getByRole("button", { name: "Save engine settings" }),
    );
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1].body).toMatchObject({ expected_revision: 4 });
  });

  it("keeps the switch beside the name of an engine with nothing to set up, on or off", async () => {
    // The only engine on the page, so every line found is its own.
    state = { ...state, fallback_engine: null, instances: [bare()] };
    server.use(
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        const body = (await request.json()) as { enabled: boolean };
        record("patch", "engine", body);
        const saved = bare({ enabled: body.enabled, revision: 4 });
        state = { ...state, engine: null, instances: [saved] };
        return HttpResponse.json({ engine: saved, notices: [] });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    // On: the switch is there, with nothing else to do.
    expect(powerSwitch()).toBeChecked();
    expect(screen.getByText("Nothing to set up")).toBeVisible();
    expect(screen.getByText("This engine works as it is.")).toBeVisible();
    expect(
      screen.queryByRole("heading", { name: "Engine settings" }),
    ).toBeNull();
    await user.click(powerSwitch());
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ enabled: false, expected_revision: 3 });
    // Off: the same switch, and the line under the name says how to bring it back.
    await waitFor(() => expect(powerSwitch()).not.toBeChecked());
    expect(
      await screen.findAllByText(
        "This engine is off. Turn it on to translate with it.",
      ),
    ).not.toHaveLength(0);
    expect(
      screen.getByText(
        "This engine has no settings. Once it is on, it works as it is.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Save engine settings" }),
    ).toBeNull();
  });

  it("can turn on an engine with no settings that an update turned off", async () => {
    const held = bare({ enabled: false, awaiting_secrets: true });
    state = { ...state, instances: [second, held] };
    server.use(
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        record("patch", "engine", await request.json());
        return HttpResponse.json({
          engine: { ...held, enabled: true, revision: 4 },
          notices: [],
        });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    expect(screen.getByText("This engine was turned off")).toBeVisible();
    expect(
      screen.getByText(
        "A plugin update usually does this. Turn it on with the switch beside its name.",
      ),
    ).toBeVisible();
    await user.click(powerSwitch());
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toEqual({ enabled: true, expected_revision: 3 });
  });

  it("marks the settings that keep an engine from being turned on, and puts the switch back", async () => {
    state = { ...state, instances: [second, heldBack()] };
    server.use(
      // What the server answers while the saved settings do not fit the plugin: the fields, and a
      // sentence that names none of them.
      http.patch("/api/translation/engines/:id", () =>
        HttpResponse.json(
          {
            error: "invalid",
            message: "The values are not valid.",
            field_errors: { credit_line: "is required" },
          },
          { status: 400 },
        ),
      ),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(powerSwitch());
    expect(
      await screen.findByText(
        "It cannot be turned on yet: a setting below needs fixing. Save the settings, then turn it on.",
      ),
    ).toBeVisible();
    expect(screen.getByText("is required")).toBeVisible();
    expect(screen.queryByText("The values are not valid.")).toBeNull();
    await waitFor(() => expect(powerSwitch()).not.toBeChecked());
  });

  it("says in the server's words why a switch was refused, or in its own when there are none", async () => {
    state = { ...state, instances: [second, heldBack()] };
    let answer: () => Response = () =>
      HttpResponse.json(
        {
          error: "plugin_unavailable",
          message: "The plugin could not check these settings.",
        },
        { status: 409 },
      );
    server.use(http.patch("/api/translation/engines/:id", () => answer()));
    const user = userEvent.setup();
    await showPage();
    await user.click(powerSwitch());
    expect(
      await screen.findByText("The plugin could not check these settings."),
    ).toBeVisible();
    await waitFor(() => expect(powerSwitch()).not.toBeChecked());
    answer = () => new HttpResponse(null, { status: 500 });
    await user.click(powerSwitch());
    expect(
      await screen.findByText("The engine could not be turned on. Try again."),
    ).toBeVisible();
    expect(
      screen.queryByText("The plugin could not check these settings."),
    ).toBeNull();
  });

  it("says that no engine is picked after the one that translates is turned off", async () => {
    server.use(
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        record("patch", "engine", await request.json());
        const saved = engine({
          enabled: false,
          configured: false,
          revision: 4,
        });
        state = { ...state, engine: null, instances: [second, saved] };
        return HttpResponse.json({
          engine: saved,
          notices: [
            {
              code: "engine_reset",
              message:
                "The selected translation engine was turned off, so no engine is selected.",
              instance_id: 1,
            },
          ],
        });
      }),
    );
    const user = userEvent.setup();
    const group = await showPage();
    await user.click(powerSwitch());
    expect(
      await screen.findByText(
        "The selected translation engine was turned off, so no engine is selected.",
      ),
    ).toBeVisible();
    expect(calls[0].body).toEqual({ enabled: false, expected_revision: 3 });
    // Turned off by hand: it is plainly off, with nothing to review.
    await waitFor(() => expect(within(group).getByText("Off")).toBeVisible());
    expect(
      screen.queryByText("Turned off until its settings are checked"),
    ).toBeNull();
  });

  it("holds the settings form while the switch is written, and the switch while the form saves", async () => {
    let release: () => void = () => undefined;
    server.use(
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        record("patch", "engine", await request.json());
        await new Promise<void>((resolve) => {
          release = resolve;
        });
        return HttpResponse.json({
          engine: engine({ revision: 4 }),
          notices: [],
        });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    const save = () =>
      screen.getByRole("button", { name: "Save engine settings" });
    await user.click(powerSwitch());
    await waitFor(() => expect(calls).toHaveLength(1));
    // The switch shows where it was put while the write is on its way, and a second press adds no request.
    expect(powerSwitch()).not.toBeChecked();
    expect(powerSwitch()).toHaveAttribute("aria-busy", "true");
    expect(save()).toBeDisabled();
    await user.click(powerSwitch());
    expect(calls).toHaveLength(1);
    release();
    await waitFor(() => expect(save()).toBeEnabled());
    await user.click(save());
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(powerSwitch()).toBeDisabled();
    release();
    await waitFor(() => expect(powerSwitch()).toBeEnabled());
  });

  it("shows a field error beside its field", async () => {
    server.use(
      http.patch("/api/translation/engines/:id", () =>
        HttpResponse.json(
          {
            error: "invalid",
            message: "The values are not valid.",
            field_errors: { credit_line: "must be at most 5 characters" },
          },
          { status: 400 },
        ),
      ),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(
      screen.getByRole("button", { name: "Save engine settings" }),
    );
    expect(
      await screen.findByText("must be at most 5 characters"),
    ).toBeVisible();
  });

  it("moves a back end with its button, sends every id in the new order and says where it went", async () => {
    server.use(
      http.put(
        "/api/translation/engines/:id/connections/order",
        async ({ request }) => {
          record("put", "order", await request.json());
          return HttpResponse.json({ connections: [] });
        },
      ),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(
      screen.getByRole("button", {
        name: "Move OpenAI compatible, model-1 down",
      }),
    );
    await waitFor(() =>
      expect(calls).toEqual([
        { method: "put", path: "order", body: { order: [2, 1] } },
      ]),
    );
    expect(
      await screen.findByText(
        "OpenAI compatible, model-1 moved to position 2 of 2.",
      ),
    ).toBeInTheDocument();
  });

  it("puts the list back and says why when the new order is refused", async () => {
    server.use(
      http.put("/api/translation/engines/:id/connections/order", () =>
        HttpResponse.json(
          {
            error: "bad_request",
            message: "The order must list every back end once.",
          },
          { status: 400 },
        ),
      ),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(
      screen.getByRole("button", {
        name: "Move OpenAI compatible, model-2 up",
      }),
    );
    expect(
      await screen.findByText("The order must list every back end once."),
    ).toBeVisible();
    await waitFor(() =>
      expect(
        screen
          .getAllByRole("button", { name: /^Edit / })
          .map((item) => item.getAttribute("aria-label")),
      ).toEqual([
        "Edit OpenAI compatible, model-1",
        "Edit OpenAI compatible, model-2",
      ]),
    );
  });

  it("switches a back end off, and removes one only after the question is answered", async () => {
    server.use(
      http.patch(
        "/api/translation/connections/:id",
        async ({ request, params }) => {
          record(
            "patch",
            `connection ${String(params.id)}`,
            await request.json(),
          );
          return HttpResponse.json({
            connection: connection(Number(params.id)),
          });
        },
      ),
      http.delete("/api/translation/connections/:id", ({ params, request }) => {
        // The removal carries the revision the list was loaded with.
        record(
          "delete",
          `connection ${String(params.id)}`,
          new URL(request.url).searchParams.get("expected_revision"),
        );
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByLabelText("Use OpenAI compatible, model-1"));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toEqual({
      method: "patch",
      path: "connection 1",
      body: { enabled: false, expected_revision: 1 },
    });
    const editor = await openEditor("OpenAI compatible, model-2");
    await user.click(
      within(editor).getByRole("button", { name: "Remove back end" }),
    );
    expect(calls).toHaveLength(1); // asking removes nothing
    expect(
      within(editor).getByText("Remove OpenAI compatible and delete its key?"),
    ).toBeVisible();
    await user.click(within(editor).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1].method).toBe("delete");
    expect(calls[1].body).toBe("1");
  });

  it("reloads the state when a removal is refused because the back end changed", async () => {
    let loads = 0;
    server.use(
      http.get("/api/translation/state", () => {
        loads += 1;
        return HttpResponse.json(state);
      }),
      http.delete("/api/translation/connections/:id", () =>
        HttpResponse.json(
          {
            error: "stale_revision",
            message: "The back end changed since it was loaded.",
            revision: 4,
          },
          { status: 409 },
        ),
      ),
    );
    const user = userEvent.setup();
    await showPage();
    const before = loads;
    const editor = await openEditor("OpenAI compatible, model-2");
    await user.click(
      within(editor).getByRole("button", { name: "Remove back end" }),
    );
    await user.click(within(editor).getByRole("button", { name: "Remove" }));
    expect(
      await screen.findByText("The back end changed since it was loaded."),
    ).toBeVisible();
    await waitFor(() => expect(loads).toBeGreaterThan(before));
  });

  it("offers every back-end type and every preset, and a preset fills the address", async () => {
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("button", { name: "Add a back end" }));
    const items = await screen.findAllByRole("menuitem", { hidden: true });
    expect(items.map((item) => item.textContent)).toEqual([
      "OpenRouter",
      "LM Studio",
      "Custom",
    ]);
    await user.click(items[1]);
    expect(
      await screen.findByRole("heading", { name: "New back end: LM Studio" }),
    ).toBeVisible();
    expect(screen.getByLabelText("Base URL")).toHaveValue(
      "http://host.docker.internal:1234/v1",
    );
  });

  it("asks before sending data to a new address, and sends the answer with the retry", async () => {
    let attempt = 0;
    server.use(
      http.post(
        "/api/translation/engines/:id/connections",
        async ({ request }) => {
          const body = await request.json();
          record("post", "connection", body);
          attempt += 1;
          return attempt === 1
            ? HttpResponse.json(
                {
                  error: "consent_required",
                  message: "These addresses are new.",
                  destinations: ["http://192.0.2.10:1234/v1"],
                },
                { status: 409 },
              )
            : HttpResponse.json({ connection: connection(3) }, { status: 201 });
        },
      ),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("button", { name: "Add a back end" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Custom", hidden: true }),
    );
    await user.type(
      await screen.findByLabelText("Base URL"),
      "http://192.0.2.10:1234/v1",
    );
    await user.type(screen.getByLabelText("API key"), SECRET);
    await user.click(screen.getByRole("button", { name: "Add back end" }));
    const ask = await screen.findByRole("dialog", {
      name: "Send subtitles to a new address?",
    });
    // The question fades in: visible once it has.
    await waitFor(() =>
      expect(within(ask).getByText("http://192.0.2.10:1234/v1")).toBeVisible(),
    );
    expect(
      within(ask).getByText(/never sent to a changed address/),
    ).toBeVisible();
    expect(calls).toHaveLength(1);
    expect(calls[0].body).toMatchObject({ accept_destinations: [] });
    await user.click(
      within(ask).getByRole("button", { name: "Send to this address" }),
    );
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1].body).toEqual({
      backend_type: "openai_compatible",
      values: {
        preset: "custom",
        base_url: "http://192.0.2.10:1234/v1",
        api_key: SECRET,
      },
      accept_destinations: ["http://192.0.2.10:1234/v1"],
    });
    await waitFor(() =>
      expect(
        screen.queryByRole("heading", { name: /^New back end/ }),
      ).not.toBeInTheDocument(),
    );
    expect(inputsHolding(SECRET)).toHaveLength(0);
    expect(document.body.textContent).not.toContain(SECRET);
  });

  it("declining the question sends nothing more", async () => {
    server.use(
      http.post(
        "/api/translation/engines/:id/connections",
        async ({ request }) => {
          record("post", "connection", await request.json());
          return HttpResponse.json(
            {
              error: "consent_required",
              message: "new",
              destinations: ["http://x:1/v1"],
            },
            { status: 409 },
          );
        },
      ),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("button", { name: "Add a back end" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Custom", hidden: true }),
    );
    await user.type(await screen.findByLabelText("Base URL"), "http://x:1/v1");
    await user.click(screen.getByRole("button", { name: "Add back end" }));
    const ask = await screen.findByRole("dialog", {
      name: "Send subtitles to a new address?",
    });
    await user.click(within(ask).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", {
          name: "Send subtitles to a new address?",
        }),
      ).not.toBeInTheDocument(),
    );
    expect(calls).toHaveLength(1);
    // The form is still open with what was typed.
    expect(screen.getByLabelText("Base URL")).toHaveValue("http://x:1/v1");
  });

  it("says a back end needs its key again after its address changed", async () => {
    state = {
      ...state,
      instances: [
        second,
        engine({
          connections: [
            connection(1, {
              awaiting_secrets: true,
              usable: false,
              secrets: { api_key: { configured: true, stale: true } },
            }),
            connection(2),
          ],
        }),
      ],
    };
    await showPage();
    const item = row("OpenAI compatible, model-1");
    expect(within(item).getByText("Needs its key again")).toBeVisible();
    const editor = await openEditor("OpenAI compatible, model-1");
    expect(
      within(editor).getByText(/was not sent to the new address/),
    ).toBeVisible();
  });

  // A back end that a plugin update turned off: off and flagged, with its key as it was.
  const heldBackEnd = (
    id: number,
    patch: Partial<TranslationConnection> = {},
  ) =>
    connection(id, {
      enabled: false,
      awaiting_secrets: true,
      usable: false,
      secrets: { api_key: { configured: true, last4: "WXYZ" } },
      ...patch,
    });
  const withBackEnds = (...connections: TranslationConnection[]) => {
    state = { ...state, instances: [second, engine({ connections })] };
  };

  it("asks for a missing key without claiming the back end changed address", async () => {
    withBackEnds(connection(1, { awaiting_secrets: true, usable: false }));
    await showPage();
    expect(
      within(row("OpenAI compatible, model-1")).getByText("Needs a key"),
    ).toBeVisible();
    const editor = await openEditor("OpenAI compatible, model-1");
    expect(within(editor).getByText("Enter a key")).toBeVisible();
    expect(screen.queryByText(/address changed/)).toBeNull();
  });

  it("marks a back end an update turned off, and says above the list what to do", async () => {
    withBackEnds(connection(1), heldBackEnd(2));
    await showPage();
    const item = row("OpenAI compatible, model-2");
    expect(within(item).getByText("Needs a review")).toBeVisible();
    expect(within(item).getByText("Off")).toBeVisible();
    // The flag is the one a changed address sets, and nothing here blames an address or a key.
    expect(within(item).queryByText("Needs its key again")).toBeNull();
    expect(within(item).getByText("Key ending WXYZ")).toBeVisible();
    expect(
      screen.getByText(
        "A back end was turned off until its settings are checked",
      ),
    ).toBeVisible();
    expect(
      screen.getByText(/usually because a plugin update changed/),
    ).toHaveTextContent(
      "Open OpenAI compatible, model-2 with Edit, check its settings and save them, then turn it on with its switch.",
    );
    // Its form says the same at its top, so the line above the list steps aside while it is open.
    const editor = await openEditor("OpenAI compatible, model-2");
    expect(
      within(editor).getByText("Turned off until its settings are checked"),
    ).toBeVisible();
    expect(
      within(editor).getByText(/usually because a plugin update changed/),
    ).toHaveTextContent(
      "Check the settings below and save them, then turn it on with the switch on its row.",
    );
    expect(within(editor).queryByText("Enter the key again")).toBeNull();
    expect(
      screen.queryByText(
        "A back end was turned off until its settings are checked",
      ),
    ).toBeNull();
  });

  it("counts the back ends an update turned off, and says so for the engine when none is left on", async () => {
    withBackEnds(heldBackEnd(1), heldBackEnd(2));
    const group = await showPage();
    expect(
      screen.getByText(
        "2 back ends were turned off until their settings are checked",
      ),
    ).toBeVisible();
    expect(
      screen.getByText(/Open each one marked Needs a review with Edit/),
    ).toBeVisible();
    // The engine cannot take a job, and its card and the line at the top say why, not "turn one on".
    const why =
      "No back end is on. 2 were turned off until their settings are checked, usually after a plugin update. Open them under Back ends.";
    expect(within(group).getByText(why)).toBeVisible();
    expect(
      within(
        screen.getByRole("group", { name: "Translation status" }),
      ).getByText(why),
    ).toBeVisible();
    expect(screen.queryByText("No back end is on")).toBeNull();
  });

  it("keeps the key hint for a back end that is off and whose address changed", async () => {
    withBackEnds(
      connection(1),
      // The server marks the saved key as stale: the reason is the key, whatever the switch says.
      heldBackEnd(2, {
        secrets: { api_key: { configured: true, last4: "WXYZ", stale: true } },
      }),
    );
    await showPage();
    const item = row("OpenAI compatible, model-2");
    expect(within(item).getByText("Needs its key again")).toBeVisible();
    expect(within(item).getByText("Off")).toBeVisible();
    expect(within(item).getByText("Key needed again")).toBeVisible();
    expect(within(item).queryByText("Needs a review")).toBeNull();
    expect(screen.queryByText(/turned off until/)).toBeNull();
    const editor = await openEditor("OpenAI compatible, model-2");
    expect(within(editor).getByText("Enter the key again")).toBeVisible();
    expect(within(editor).queryByText(/Turned off until/)).toBeNull();
  });

  it("says where to go when a back end cannot be turned on yet, and marks the setting in its form", async () => {
    withBackEnds(connection(1), heldBackEnd(2));
    server.use(
      // What the server answers while the saved settings do not fit the back end's type.
      http.patch("/api/translation/connections/:id", async ({ request }) => {
        record("patch", "connection", await request.json());
        return HttpResponse.json(
          {
            error: "invalid",
            message: "The values are not valid.",
            field_errors: { base_url: "is required" },
          },
          { status: 400 },
        );
      }),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(
      screen.getByRole("switch", { name: "Use OpenAI compatible, model-2" }),
    );
    expect(
      await screen.findByText(
        "OpenAI compatible, model-2 cannot be turned on yet: a setting needs fixing. Open it with Edit and save its settings, then turn it on.",
      ),
    ).toBeVisible();
    expect(calls[0].body).toEqual({ enabled: true, expected_revision: 1 });
    expect(screen.queryByText("The values are not valid.")).toBeNull();
    await waitFor(() =>
      expect(
        screen.getByRole("switch", { name: "Use OpenAI compatible, model-2" }),
      ).not.toBeChecked(),
    );
    const editor = await openEditor("OpenAI compatible, model-2");
    expect(within(editor).getByText("is required")).toBeVisible();
  });

  it("offers no test of a back end an update turned off, and says why", async () => {
    state = { ...state, capabilities: ["test"] };
    withBackEnds(connection(1), heldBackEnd(2));
    server.use(
      http.post("/api/translation/connections/:id/test", () => {
        record("post", "test", null);
        return HttpResponse.json({ ok: true, message: "", latency_ms: 1 });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    // A test uses what is saved, and the server would answer it with a changed address.
    const held = screen.getByRole("button", {
      name: "Test OpenAI compatible, model-2",
    });
    expect(held).toBeDisabled();
    expect(held).toHaveAccessibleDescription(
      "A test uses what is saved. Check and save this back end's settings first.",
    );
    const other = screen.getByRole("button", {
      name: "Test OpenAI compatible, model-1",
    });
    expect(other).toBeEnabled();
    await user.click(other);
    expect(
      await screen.findByText("It works. Answered in 1 ms."),
    ).toBeVisible();
    expect(calls).toHaveLength(1);
  });

  it("says to check and save an engine that is not set up while its address already shows a value", async () => {
    state = {
      ...state,
      engine: 5,
      fallback_engine: null,
      instances: [lingarr({ configured: false })],
    };
    const group = await showPage();
    expect(within(group).getByText("Not set up")).toBeVisible();
    expect(screen.getByLabelText(/Lingarr URL/)).toHaveValue(
      "http://lingarr:9876",
    );
    expect(
      screen.getAllByText("Check its settings and save them.", {
        exact: false,
      }).length,
    ).toBeGreaterThan(0);
  });

  it("says a held-back back end of a type the plugin dropped can only be removed", async () => {
    withBackEnds(connection(1), heldBackEnd(2, { backend_type: "retired" }));
    await showPage();
    const item = row("retired, model-2");
    expect(within(item).getByText("No longer offered")).toBeVisible();
    // Nothing to check, so it is not counted among the ones to review.
    expect(screen.queryByText(/turned off until/)).toBeNull();
    const editor = await openEditor("retired, model-2");
    expect(
      within(editor).getByText("This kind of back end is no longer offered"),
    ).toBeVisible();
    expect(
      within(editor).getByText(
        /Remove this back end and add another in its place/,
      ),
    ).toBeVisible();
    expect(
      within(editor).queryByRole("button", { name: "Save back end" }),
    ).toBeNull();
    expect(
      within(editor).getByRole("button", { name: "Remove back end" }),
    ).toBeVisible();
    // The engine has no such type any more, so no model list is asked for: the server would refuse,
    // and the refusal would come up as an error on a form that is only here to remove the back end.
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(optionsAsked).toEqual([]);
    expect(screen.queryByText(/has no back end of type/)).toBeNull();
  });

  it("asks for a model list only for a back end whose model is picked from one", async () => {
    const typed = engine();
    // This type takes its model as plain text.
    typed.schema!.backend_types.openai_compatible.fields = [
      { key: "model", type: "text", label: "Model" },
      { key: "base_url", type: "text", label: "Base URL", destination: true },
    ];
    state = { ...state, instances: [second, typed] };
    await showPage();
    const editor = await openEditor("OpenAI compatible, model-1");
    expect(within(editor).getByLabelText("Model")).toHaveValue("model-1");
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(optionsAsked).toEqual([]);
  });

  it("falls back to a free text model field when the list cannot be fetched", async () => {
    const user = userEvent.setup();
    await showPage();
    const editor = await openEditor("OpenAI compatible, model-1");
    const model = within(editor).getByLabelText("Model");
    expect(model).toHaveValue("model-1");
    await user.clear(model);
    await user.type(model, "my/other-model");
    expect(model).toHaveValue("my/other-model");
  });

  it("says so when the page cannot load, and loads on Try again", async () => {
    let fail = true;
    server.use(
      http.get("/api/translation/state", () =>
        fail
          ? new HttpResponse(null, { status: 500 })
          : HttpResponse.json(state),
      ),
    );
    const user = userEvent.setup();
    customRender(<TranslationView />);
    expect(
      await screen.findByText("Translation could not be loaded"),
    ).toBeVisible();
    fail = false;
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(
      await screen.findByText("Nothing has been translated yet"),
    ).toBeVisible();
  });

  it("keeps what was typed after a conflict, and Save my version sends the new revision", async () => {
    let revision = 3;
    const sent: Array<{ expected_revision?: number }> = [];
    server.use(
      http.get("/api/translation/state", () =>
        HttpResponse.json({
          ...state,
          instances: [second, engine({ revision })],
        }),
      ),
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        const body = (await request.json()) as { expected_revision?: number };
        sent.push(body);
        if (body.expected_revision !== revision) {
          return HttpResponse.json(
            {
              error: "stale_revision",
              message: "The engine settings changed since they were loaded.",
              revision,
            },
            { status: 409 },
          );
        }
        revision += 1;
        return HttpResponse.json({
          engine: engine({ revision }),
          notices: [],
        });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    revision = 7; // someone else saved
    const credit = screen.getByLabelText("Credit line");
    await user.clear(credit);
    await user.type(credit, "Mine");
    await user.click(
      screen.getByRole("button", { name: "Save engine settings" }),
    );
    expect(
      await screen.findByText(
        "These settings changed somewhere else since you opened this form",
      ),
    ).toBeVisible();
    expect(screen.getByLabelText("Credit line")).toHaveValue("Mine");
    // Overwriting is never a second click on Save: that button is gone until the choice is made.
    expect(
      screen.queryByRole("button", { name: "Save engine settings" }),
    ).not.toBeInTheDocument();
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    // The state was loaded again, so the form now knows revision 7.
    await user.click(screen.getByRole("button", { name: "Save my version" }));
    await waitFor(() => expect(sent.at(-1)?.expected_revision).toBe(7));
    await waitFor(() =>
      expect(
        screen.queryByText(/changed somewhere else/),
      ).not.toBeInTheDocument(),
    );
  });

  it("Discard and reload replaces the draft with what is saved now", async () => {
    let saved = "Translated by Bazarr+";
    server.use(
      http.get("/api/translation/state", () =>
        HttpResponse.json({
          ...state,
          instances: [
            second,
            engine({ revision: 9, values: { credit_line: saved } }),
          ],
        }),
      ),
      http.patch("/api/translation/engines/:id", () =>
        HttpResponse.json(
          {
            error: "stale_revision",
            message: "The engine settings changed since they were loaded.",
            revision: 9,
          },
          { status: 409 },
        ),
      ),
    );
    const user = userEvent.setup();
    await showPage();
    saved = "Theirs";
    const credit = screen.getByLabelText("Credit line");
    await user.clear(credit);
    await user.type(credit, "Mine");
    await user.click(
      screen.getByRole("button", { name: "Save engine settings" }),
    );
    await screen.findByText(/changed somewhere else/);
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    await user.click(
      screen.getByRole("button", { name: "Discard and reload" }),
    );
    await waitFor(() =>
      expect(screen.getByLabelText("Credit line")).toHaveValue("Theirs"),
    );
    expect(
      screen.getByRole("button", { name: "Save engine settings" }),
    ).toBeVisible();
  });

  it("sends the revision the draft was loaded from, even after the list refreshed", async () => {
    let revision = 3;
    let loads = 0;
    const sent: Array<{ expected_revision?: number }> = [];
    server.use(
      http.get("/api/translation/state", () => {
        loads += 1;
        return HttpResponse.json({
          ...state,
          instances: [second, engine({ revision })],
        });
      }),
      http.patch("/api/translation/connections/:id", ({ params }) =>
        HttpResponse.json({ connection: connection(Number(params.id)) }),
      ),
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        const body = (await request.json()) as { expected_revision?: number };
        sent.push(body);
        if (body.expected_revision !== revision) {
          return HttpResponse.json(
            {
              error: "stale_revision",
              message: "The engine settings changed since they were loaded.",
              revision,
            },
            { status: 409 },
          );
        }
        revision += 1;
        return HttpResponse.json({ engine: engine({ revision }), notices: [] });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    const credit = screen.getByLabelText("Credit line");
    await user.clear(credit);
    await user.type(credit, "Mine");
    // Another tab saves, then something on this page refreshes the list: the engine prop now says 4.
    revision = 4;
    await user.click(screen.getByLabelText("Use OpenAI compatible, model-1"));
    await waitFor(() => expect(loads).toBe(2));
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    await user.click(
      screen.getByRole("button", { name: "Save engine settings" }),
    );
    // The draft still belongs to revision 3, so the save is refused instead of overwriting revision 4.
    expect(await screen.findByText(/changed somewhere else/)).toBeVisible();
    expect(sent.map((body) => body.expected_revision)).toEqual([3]);
    expect(screen.getByLabelText("Credit line")).toHaveValue("Mine");
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    await user.click(screen.getByRole("button", { name: "Save my version" }));
    await waitFor(() => expect(sent.at(-1)?.expected_revision).toBe(4));
    // A saved draft is at the saved revision, so the next edit saves without a conflict.
    await user.type(await screen.findByLabelText("Credit line"), "!");
    await user.click(
      await screen.findByRole("button", { name: "Save engine settings" }),
    );
    await waitFor(() => expect(sent.at(-1)?.expected_revision).toBe(5));
  });

  it("keeps a back end draft at the revision it opened with when the list refreshes", async () => {
    const sent: Array<{ expected_revision?: number }> = [];
    server.use(
      http.patch("/api/translation/connections/:id", async ({ request }) => {
        const body = (await request.json()) as { expected_revision?: number };
        sent.push(body);
        return HttpResponse.json(
          {
            error: "stale_revision",
            message: "The back end changed since it was loaded.",
            revision: 2,
          },
          { status: 409 },
        );
      }),
    );
    const user = userEvent.setup();
    await showPage();
    const editor = await openEditor("OpenAI compatible, model-1");
    const url = within(editor).getByLabelText("Base URL");
    await user.clear(url);
    await user.type(url, "http://other:9/v1");
    // Another tab saved this back end and the list refreshed under the open editor.
    state = {
      ...state,
      instances: [
        second,
        engine({
          connections: [connection(1, { revision: 2 }), connection(2)],
        }),
      ],
    };
    await act(async () => {
      await queryClient.invalidateQueries();
    });
    await user.click(
      within(editor).getByRole("button", { name: "Save back end" }),
    );
    expect(
      await within(editor).findByText(
        "This back end changed somewhere else since you opened this form",
      ),
    ).toBeVisible();
    expect(within(editor).getByLabelText("Base URL")).toHaveValue(
      "http://other:9/v1",
    );
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    await user.click(
      within(editor).getByRole("button", { name: "Save my version" }),
    );
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent.map((body) => body.expected_revision)).toEqual([1, 2]);
  });

  it("saves the order a reorderable setting shows even when it was never touched", async () => {
    const withOrder = engine();
    withOrder.schema!.fields.push({
      key: "order",
      type: "orderable_list",
      label: "Order",
      items: [
        { value: "a", label: "Alpha" },
        { value: "b", label: "Beta" },
      ],
    });
    state = { ...state, instances: [second, withOrder] };
    server.use(
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        record("patch", "engine", await request.json());
        return HttpResponse.json({ engine: withOrder, notices: [] });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    expect(screen.getByText("Alpha")).toBeVisible();
    await user.type(screen.getByLabelText("Credit line"), "!");
    await user.click(
      screen.getByRole("button", { name: "Save engine settings" }),
    );
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toMatchObject({ values: { order: ["a", "b"] } });
  });

  it("keeps the forms and what was typed when a refresh fails, and says so", async () => {
    const user = userEvent.setup();
    await showPage();
    const credit = screen.getByLabelText("Credit line");
    await user.clear(credit);
    await user.type(credit, "Half written");
    server.use(
      http.get(
        "/api/translation/state",
        () => new HttpResponse(null, { status: 500 }),
      ),
    );
    await act(async () => {
      await queryClient.invalidateQueries();
    });
    expect(await screen.findByText(/could not be refreshed/)).toBeVisible();
    // The page was not replaced: the same form is still there with the same text in it.
    expect(screen.getByLabelText("Credit line")).toHaveValue("Half written");
    expect(
      screen.queryByText("Translation could not be loaded"),
    ).not.toBeInTheDocument();
  });

  it("clears a single stored secret on request and says it is pending", async () => {
    server.use(
      http.patch("/api/translation/engines/:id", async ({ request }) => {
        record("patch", "engine", await request.json());
        return HttpResponse.json({
          engine: engine({ revision: 4 }),
          notices: [],
        });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(
      screen.getByRole("button", { name: "Clear saved Service token" }),
    );
    expect(
      screen.getByPlaceholderText(
        "The saved value will be removed when you save",
      ),
    ).toBeVisible();
    await user.click(
      screen.getByRole("button", { name: "Save engine settings" }),
    );
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body).toMatchObject({ clear_secrets: ["service_token"] });
  });

  it("asks for the model list again when the address changes, and never with the key", async () => {
    const asked: Array<{ values: Record<string, unknown> }> = [];
    server.use(
      http.post("/api/translation/engines/:id/options", async ({ request }) => {
        asked.push(
          (await request.json()) as { values: Record<string, unknown> },
        );
        return HttpResponse.json({
          available: false,
          items: [],
          reason: "none",
        });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    const editor = await openEditor("OpenAI compatible, model-1");
    await waitFor(() => expect(asked).toHaveLength(1));
    // A key is typed first, so there is something that could leak into a request.
    const typedKey = "sk-typed-0123456789-abcdef"; // pragma: allowlist secret
    await user.type(within(editor).getByLabelText("API key"), typedKey);
    const url = within(editor).getByLabelText("Base URL");
    await user.clear(url);
    await user.type(url, "http://other:9/v1");
    await waitFor(() => expect(asked.length).toBeGreaterThan(1));
    expect(asked.at(-1)?.values).toMatchObject({
      base_url: "http://other:9/v1",
    });
    // The field is still holding the key, and no request named the field or carried the key.
    expect(within(editor).getByLabelText("API key")).toHaveValue(typedKey);
    const everything = JSON.stringify(asked);
    expect(everything).not.toContain("api_key");
    expect(everything).not.toContain(typedKey);
    expect(everything).not.toContain("sk-typed");
  });

  it("tests a back end and shows the answer under its row", async () => {
    state = { ...state, capabilities: ["test"] };
    server.use(
      http.post("/api/translation/connections/:id/test", ({ params }) => {
        record("post", `test ${String(params.id)}`, null);
        return HttpResponse.json({ ok: true, message: "ok", latency_ms: 820 });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(
      screen.getByRole("button", { name: "Test OpenAI compatible, model-2" }),
    );
    expect(
      await within(row("OpenAI compatible, model-2")).findByText(
        "It works. Answered in 820 ms.",
      ),
    ).toBeVisible();
    expect(calls).toEqual([{ method: "post", path: "test 2", body: null }]);
  });

  it("shows the reason when a test fails", async () => {
    state = { ...state, capabilities: ["test"] };
    server.use(
      http.post("/api/translation/connections/:id/test", () =>
        HttpResponse.json({
          ok: false,
          message: "No answer from http://lms:1234. Check that it is running.",
        }),
      ),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(
      screen.getByRole("button", { name: "Test OpenAI compatible, model-1" }),
    );
    expect(
      await screen.findByText(
        "No answer from http://lms:1234. Check that it is running.",
      ),
    ).toBeVisible();
  });

  it("shows the sentence for a test the server refused before sending anything", async () => {
    state = { ...state, capabilities: ["test"] };
    server.use(
      http.post("/api/translation/connections/:id/test", () =>
        HttpResponse.json({
          ok: false,
          message:
            "A test of this back end is already running. Wait for it to finish.",
          latency_ms: null,
        }),
      ),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(
      screen.getByRole("button", { name: "Test OpenAI compatible, model-1" }),
    );
    const tested = row("OpenAI compatible, model-1");
    expect(
      await within(tested).findByText(
        "A test of this back end is already running. Wait for it to finish.",
      ),
    ).toBeVisible();
    // This answer names no outcome, as a server that does not send one: it reads as a failed test.
    expect(within(tested).getByTestId("test-result")).toHaveAttribute(
      "data-tone",
      "danger",
    );
    expect(screen.queryByText(/It works/)).not.toBeInTheDocument();
  });

  it("shows a test the engine could not take as not tested yet, and keeps the failure style for a back end that failed", async () => {
    state = { ...state, capabilities: ["test"] };
    // What the server answers, in turn: the engine is busy, the engine has not started, an answer with
    // no sentence, the back end did not answer, and a saved key that may not be sent.
    const answers = [
      {
        ok: false,
        message:
          "The translation engine is busy translating. Try the test again in a moment.",
        latency_ms: null,
        outcome: "not_ready",
      },
      {
        ok: false,
        message:
          "The translation engine could not take the test. Try again in a moment.",
        latency_ms: null,
        outcome: "not_ready",
      },
      { ok: false, message: "", latency_ms: null, outcome: "not_ready" },
      {
        ok: false,
        message: "No answer from http://lms:1234. Check that it is running.",
        latency_ms: null,
        outcome: "failed",
      },
      {
        ok: false,
        message:
          "The address changed after the key was saved, so the saved key is not sent to the new one. Enter the key again and save.",
        latency_ms: null,
        outcome: "refused",
      },
    ];
    let asked = 0;
    server.use(
      http.post("/api/translation/connections/:id/test", () =>
        HttpResponse.json(answers[asked++]),
      ),
    );
    const user = userEvent.setup();
    await showPage();
    const name = "OpenAI compatible, model-1";
    const test = () =>
      user.click(screen.getByRole("button", { name: `Test ${name}` }));
    // The answer under the row once it reads `text`: the element that carries its tone.
    const shown = async (text: string) => {
      await within(row(name)).findByText(text);
      return within(row(name)).getByTestId("test-result");
    };

    await test();
    const busy =
      "Not tested yet. The translation engine is busy translating. Try the test again in a moment.";
    expect(await shown(busy)).toHaveAttribute("data-tone", "waiting");
    // It is said aloud the same way, with the back end's name.
    expect(screen.getByText(`${name}: ${busy}`)).toBeInTheDocument();

    await test();
    expect(
      await shown(
        "Not tested yet. The translation engine could not take the test. Try again in a moment.",
      ),
    ).toHaveAttribute("data-tone", "waiting");

    await test();
    expect(
      await shown(
        "Not tested yet. The engine could not take the test just now. Try again in a moment.",
      ),
    ).toHaveAttribute("data-tone", "waiting");

    await test();
    expect(
      await shown("No answer from http://lms:1234. Check that it is running."),
    ).toHaveAttribute("data-tone", "danger");
    expect(screen.queryByText(/Not tested yet/)).toBeNull();

    // Nothing was sent here either, but something has to be changed first: that is not "try again".
    await test();
    expect(
      await shown(
        "The address changed after the key was saved, so the saved key is not sent to the new one. Enter the key again and save.",
      ),
    ).toHaveAttribute("data-tone", "danger");
    expect(asked).toBe(5);
  });

  it("shows a test refused because the engine's plugin is not running as not tested yet, and stops offering one", async () => {
    state = { ...state, capabilities: ["test"] };
    server.use(
      // The page was loaded while the engine ran, and it has stopped since: the route refuses, and
      // the server no longer lists the test.
      http.post("/api/translation/connections/:id/test", () => {
        state = { ...state, capabilities: [] };
        return HttpResponse.json(
          {
            error: "plugin_unavailable",
            message:
              "The translation engine is not running, so this back end cannot be tested yet.",
          },
          { status: 409 },
        );
      }),
    );
    const user = userEvent.setup();
    await showPage();
    const name = "OpenAI compatible, model-1";
    expect(screen.getAllByRole("button", { name: /^Test / })).toHaveLength(2);
    await user.click(screen.getByRole("button", { name: `Test ${name}` }));
    expect(
      await within(row(name)).findByText(
        "Not tested yet. The translation engine is not running, so this back end cannot be tested yet.",
      ),
    ).toBeVisible();
    expect(within(row(name)).getByTestId("test-result")).toHaveAttribute(
      "data-tone",
      "waiting",
    );
    // The page asks what the server can do now, and offers no test it would only refuse again.
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: /^Test / })).toBeNull(),
    );
    // Why it was not tested stays under the row.
    expect(
      within(row(name)).getByText(/Not tested yet\. The translation engine/),
    ).toBeVisible();
  });

  it("keeps the failure style for a test the server could not run for another reason", async () => {
    state = { ...state, capabilities: ["test"] };
    server.use(
      http.post("/api/translation/connections/:id/test", () =>
        HttpResponse.json(
          { error: "not_found", message: "No such back end." },
          { status: 404 },
        ),
      ),
    );
    const user = userEvent.setup();
    await showPage();
    const name = "OpenAI compatible, model-1";
    await user.click(screen.getByRole("button", { name: `Test ${name}` }));
    expect(
      await within(row(name)).findByText("No such back end."),
    ).toBeVisible();
    expect(within(row(name)).getByTestId("test-result")).toHaveAttribute(
      "data-tone",
      "danger",
    );
  });

  it("shows no Test, spend, queue or caps, and asks for none of them, on a server that lists no capabilities", async () => {
    const user = userEvent.setup();
    await showPage();
    const band = screen.getByRole("group", { name: "Translation status" });
    expect(within(band).getByText("AI Subtitle Translator")).toBeVisible();
    expect(within(band).queryByText("This month")).not.toBeInTheDocument();
    expect(within(band).queryByText("Queue")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^Test / }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: "Defaults" }));
    await screen.findByLabelText("Score of a translated subtitle");
    expect(
      screen.queryByLabelText("Cost cap per month"),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: "Activity" }));
    await screen.findByText("Nothing has been translated yet");
    expect(screen.queryByText("Waiting")).not.toBeInTheDocument();
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    // Not one request went to a route the server did not list.
    expect(calls).toEqual([]);
  });

  it("shows the queue and the month's spend against its cap", async () => {
    state = { ...state, capabilities: ["summary"] };
    server.use(
      http.get("/api/translation/summary", () =>
        HttpResponse.json({
          month: { key: "2026-11", spent: 3.21, cap: 20 },
          job_cap: 1,
          queue: { running: 1, pending: 2, limit: 2 },
        }),
      ),
    );
    await showPage();
    const band = screen.getByRole("group", { name: "Translation status" });
    expect(await within(band).findByText("$3.21")).toBeVisible();
    expect(within(band).getByText("of $20.00")).toBeVisible();
    expect(within(band).getByText("1 running")).toBeVisible();
    expect(within(band).getByText("2 waiting")).toBeVisible();
    expect(
      within(band).getByRole("meter", {
        name: "Spend this month against the cap",
      }),
    ).toHaveAttribute("aria-valuetext", "$3.21 of $20.00");
  });

  it("says what the selected engine still needs", async () => {
    state = {
      ...state,
      instances: [second, engine({ connections: [] })],
    };
    await showPage();
    const band = screen.getByRole("group", { name: "Translation status" });
    expect(within(band).getByText("Needs a back end")).toBeVisible();
    expect(screen.getByText("No back ends yet")).toBeVisible();
  });
});

describe("Translation page, first run", () => {
  beforeEach(() => {
    state = {
      enabled: true,
      engine: null,
      fallback_engine: null,
      instances: [engine({ configured: false, connections: [] })],
      available_engines: [
        {
          plugin_id: "google_translate",
          name: "Google Translate",
          version: "1.0.0",
          source: "official",
          free: true,
          destinations: ["https://translate.googleapis.com"],
        },
      ],
    };
  });

  it("starts translating from one typed key: the back end first, then the engine", async () => {
    server.use(
      http.post(
        "/api/translation/engines/:id/connections",
        async ({ request }) => {
          record("post", "connection", await request.json());
          return HttpResponse.json(
            { connection: connection(3) },
            { status: 201 },
          );
        },
      ),
      http.put("/api/translation/pointers", async ({ request }) => {
        record("put", "pointers", await request.json());
        return HttpResponse.json({
          engine: 1,
          fallback_engine: null,
          notices: [],
        });
      }),
    );
    const user = userEvent.setup();
    customRender(<TranslationView />);
    expect(
      await screen.findByRole("heading", {
        name: "Translate the subtitles you cannot find",
      }),
    ).toBeVisible();
    // Only the type a key alone sets up is offered; the one with an address is not.
    expect(screen.queryByText("OpenAI compatible")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Get a key" })).toHaveAttribute(
      "href",
      "https://example.test/keys",
    );
    await user.type(screen.getByLabelText("OpenRouter key"), SECRET);
    await user.click(screen.getByRole("button", { name: "Start translating" }));
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls).toEqual([
      {
        method: "post",
        path: "connection",
        body: {
          backend_type: "openrouter",
          values: { api_key: SECRET },
          accept_destinations: [],
        },
      },
      { method: "put", path: "pointers", body: { engine: 1 } },
    ]);
    // The key was stored with the first request: it is not on the page any more, in text or in an input.
    expect(document.body.textContent).not.toContain(SECRET);
    expect(inputsHolding(SECRET)).toHaveLength(0);
    expect(screen.getByLabelText("OpenRouter key")).toHaveValue("");
  });

  it("asks for the key before sending anything", async () => {
    const user = userEvent.setup();
    customRender(<TranslationView />);
    await user.click(
      await screen.findByRole("button", { name: "Start translating" }),
    );
    expect(screen.getByText("Type the key first.")).toBeVisible();
    expect(calls).toHaveLength(0);
  });

  it("shows a refused key beside the field and does not select the engine", async () => {
    server.use(
      http.post("/api/translation/engines/:id/connections", () =>
        HttpResponse.json(
          {
            error: "invalid",
            message: "The values are not valid.",
            field_errors: { api_key: "is not a key this service accepts" },
          },
          { status: 400 },
        ),
      ),
      http.put("/api/translation/pointers", async ({ request }) => {
        record("put", "pointers", await request.json());
        return HttpResponse.json({ engine: 1, fallback_engine: null });
      }),
    );
    const user = userEvent.setup();
    customRender(<TranslationView />);
    await user.type(await screen.findByLabelText("OpenRouter key"), "nope");
    await user.click(screen.getByRole("button", { name: "Start translating" }));
    expect(
      await screen.findByText("is not a key this service accepts"),
    ).toBeVisible();
    expect(calls).toHaveLength(0);
  });

  it("installs a free engine in place, after saying what leaves the machine", async () => {
    server.use(
      http.get("/api/plugins/catalog/consent", ({ request }) => {
        record(
          "get",
          "consent",
          Object.fromEntries(new URL(request.url).searchParams),
        );
        return HttpResponse.json({
          ...plainSummary,
          destinations: ["https://translate.googleapis.com"],
          permissions: [{ name: "network", mark: "enforced" }],
        });
      }),
      http.post("/api/plugins/installations", async ({ request }) => {
        record("post", "install", await request.json());
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );
    const user = userEvent.setup();
    customRender(<TranslationView />);
    await user.click(
      await screen.findByRole("button", { name: "Install Google Translate" }),
    );
    const ask = await screen.findByRole("dialog", {
      name: "Install Google Translate?",
    });
    expect(
      await within(ask).findByText("https://translate.googleapis.com"),
    ).toBeInTheDocument();
    // Only the read of what the install adds has gone out.
    expect(calls.map((call) => call.path)).toEqual(["consent"]);
    expect(calls[0].body).toEqual({
      source: "official",
      id: "google_translate",
      version: "1.0.0",
    });
    const agree = within(ask).getByRole("button", { name: "Install" });
    await waitFor(() => expect(agree).toBeEnabled());
    await user.click(agree);
    await waitFor(() =>
      expect(calls.filter((call) => call.path === "install")).toEqual([
        {
          method: "post",
          path: "install",
          body: {
            source: "official",
            id: "google_translate",
            version: "1.0.0",
            consent: plainSummary.digest,
          },
        },
      ]),
    );
  });

  it("opens the full page with nothing selected on Set it up by hand", async () => {
    const user = userEvent.setup();
    customRender(<TranslationView />);
    await user.click(
      await screen.findByRole("button", { name: "Set it up by hand" }),
    );
    const group = await screen.findByRole("radiogroup", { name: "Engine" });
    expect(within(group).getByRole("radio", { name: "None" })).toBeChecked();
    // The engine that is not installed is offered in the list, with Install.
    expect(
      within(group).getByRole("button", { name: "Install Google Translate" }),
    ).toBeVisible();
  });
});

describe("Translation page, defaults and activity", () => {
  it("saves only the defaults that were changed, typed", async () => {
    const posted: string[] = [];
    server.use(
      http.post("/api/system/settings", async ({ request }) => {
        posted.push(await request.text());
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("tab", { name: "Defaults" }));
    const score = await screen.findByLabelText(
      "Score of a translated subtitle",
    );
    expect(score).toHaveValue("50");
    expect(
      screen.getByRole("button", { name: "Save defaults" }),
    ).toBeDisabled();
    // No caps without a server that reports them.
    expect(
      screen.queryByLabelText("Cost cap per month"),
    ).not.toBeInTheDocument();
    await user.clear(score);
    await user.type(score, "65");
    await user.click(screen.getByRole("button", { name: "Save defaults" }));
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toContain("settings-translator-default_score");
    expect(posted[0]).toContain("65");
    expect(posted[0]).not.toContain("min_source_score");
    expect(posted[0]).not.toContain("translator_info");
  });

  it("holds the minimum wait before translating with the other defaults, and saves it typed", async () => {
    const posted: string[] = [];
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: {},
          translator: {
            default_score: 50,
            min_source_score: 90,
            min_source_wait_minutes: 15,
            translator_info: true,
            openrouter_max_concurrent: 2,
          },
        }),
      ),
      http.post("/api/system/settings", async ({ request }) => {
        posted.push(await request.text());
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("tab", { name: "Defaults" }));
    const wait = await screen.findByLabelText(
      "Minimum wait before translating",
    );
    // What is stored is what the field shows.
    expect(wait).toHaveValue("15");
    expect(screen.getByText("Timing")).toBeVisible();

    await user.clear(wait);
    await user.type(wait, "45");
    await user.click(screen.getByRole("button", { name: "Save defaults" }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toContain("settings-translator-min_source_wait_minutes");
    expect(posted[0]).toContain("45");
    // Only what was changed goes.
    expect(posted[0]).not.toContain("default_score");
    expect(posted[0]).not.toContain("min_source_score");
  });

  it("shows no wait before translating as zero when nothing is stored", async () => {
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("tab", { name: "Defaults" }));
    expect(
      await screen.findByLabelText("Minimum wait before translating"),
    ).toHaveValue("0");
  });

  it("refuses a wait longer than a week and says why, without saving", async () => {
    const posted: string[] = [];
    server.use(
      http.post("/api/system/settings", async ({ request }) => {
        posted.push(await request.text());
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("tab", { name: "Defaults" }));
    const wait = await screen.findByLabelText(
      "Minimum wait before translating",
    );
    await user.clear(wait);
    await user.type(wait, "10081");

    expect(
      await screen.findByText("Enter a number of minutes from 0 to 10080."),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Save defaults" }),
    ).toBeDisabled();
    expect(posted).toEqual([]);
  });

  it("saves the caps through the limits route, an emptied cap as none", async () => {
    state = { ...state, capabilities: ["summary", "limits"] };
    server.use(
      http.get("/api/translation/summary", () =>
        HttpResponse.json({
          month: { key: "2026-11", spent: 3.21, cap: 20 },
          job_cap: 1,
          queue: { running: 0, pending: 0, limit: 2 },
        }),
      ),
      http.put("/api/translation/limits", async ({ request }) => {
        const body = (await request.json()) as {
          month_cap: number | null;
          job_cap: number | null;
        };
        record("put", "limits", body);
        return HttpResponse.json({
          month: { key: "2026-11", spent: 3.21, cap: body.month_cap },
          job_cap: body.job_cap,
          queue: { running: 0, pending: 0, limit: 2 },
        });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("tab", { name: "Defaults" }));
    const month = await screen.findByLabelText("Cost cap per month");
    await user.clear(month);
    await user.type(month, "35");
    await user.clear(screen.getByLabelText("Cost cap per job"));
    await user.click(screen.getByRole("button", { name: "Save defaults" }));
    await waitFor(() =>
      expect(calls).toEqual([
        {
          method: "put",
          path: "limits",
          body: { month_cap: 35, job_cap: null },
        },
      ]),
    );
  });

  it("lists what was translated and opens a job's detail", async () => {
    server.use(
      http.get("/api/translation/history", ({ request }) => {
        const status = new URL(request.url).searchParams.get("status");
        const rows = [
          job(1, { status: "running", finished_at: null }),
          job(2, { media_title: "Dune: Part Two" }),
          job(3, {
            media_title: "Flow",
            status: "failed",
            error_class: "content_error",
            error_detail: "The model returned 211 lines for 214.",
            input_tokens: 5495,
            output_tokens: 0,
          }),
        ].filter((item) => !status || item.status === status);
        return HttpResponse.json({ data: rows, total: rows.length });
      }),
    );
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("tab", { name: "Activity" }));
    const now = await screen.findByRole("list", { name: "Translating now" });
    expect(within(now).getByText("Film 1")).toBeVisible();
    const history = screen.getByRole("list", { name: "History" });
    // A running job is listed once, above.
    expect(within(history).queryByText("Film 1")).not.toBeInTheDocument();
    expect(within(history).getByText("Dune: Part Two")).toBeVisible();
    expect(
      within(history).getAllByText(/English to Hungarian/)[0],
    ).toBeVisible();
    const flow = within(history).getByRole("button", { name: /Flow/ });
    // Closed, the row has no detail on the page, so it names none.
    expect(flow).toHaveAttribute("aria-expanded", "false");
    expect(flow).not.toHaveAttribute("aria-controls");
    await user.click(flow);
    expect(within(history).getByText(/for 5,495 tokens$/)).toBeVisible();
    expect(
      await screen.findByText(
        "The model returned 211 lines for 214. (content_error)",
      ),
    ).toBeVisible();
    expect(flow).toHaveAttribute("aria-expanded", "true");
    expect(flow).toHaveAttribute("aria-controls");
    await user.click(flow);
    expect(flow).not.toHaveAttribute("aria-controls");
  });

  it("says so when nothing has been translated yet", async () => {
    const user = userEvent.setup();
    await showPage();
    await user.click(screen.getByRole("tab", { name: "Activity" }));
    expect(
      await screen.findByText("Nothing has been translated yet"),
    ).toBeVisible();
  });

  it("opens on the Activity tab by default with Activity listed first", async () => {
    customRender(<TranslationView />);
    const tabs = await screen.findAllByRole("tab");
    expect(tabs.map((tab) => tab.textContent?.trim())).toEqual([
      "Activity",
      "Engine",
      "Defaults",
    ]);
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    expect(
      await screen.findByText("Nothing has been translated yet"),
    ).toBeVisible();
  });

  it("deep-links to a running job card and stops it when Stop is clicked", async () => {
    const actions: Array<{ id: string | null; action: string | null }> = [];
    server.use(
      http.post("/api/system/jobs", ({ request }) => {
        const params = new URL(request.url).searchParams;
        actions.push({
          id: params.get("id"),
          action: params.get("action"),
        });
        return new HttpResponse(null, { status: 204 });
      }),
      http.get("/api/translation/history", ({ request }) => {
        const status = new URL(request.url).searchParams.get("status");
        const rows = [
          job(1, {
            media_type: "movie",
            media_id: 1890,
            media_route: "/movies/2008",
            media_title: "Kölcsönlakás",
            source_language: "hu",
            target_language: "en",
            status: "running",
            finished_at: null,
            input_tokens: 9193,
            output_tokens: 0,
            duration_seconds: 60,
            tokens_per_second: 153.2,
            source_label: "Kolcsonlakas (2019).mkv (embedded hu)",
            live: {
              queue_job_id: 12,
              progress_value: 160,
              progress_max: 1395,
              progress_message:
                "OpenCode (opencode/free-model): 160 of 1,395 lines, 2 batches done",
            },
            connections: [
              {
                connection_id: 1,
                backend_type: "opencode",
                models: ["opencode/free-model"],
                attempts: 0,
                batches: 2,
                input_tokens: 9193,
                output_tokens: 0,
                cost: 0,
                failed_over: false,
                last_error_class: null,
              },
            ],
          }),
        ].filter((item) => !status || item.status === status);
        return HttpResponse.json({ data: rows, total: rows.length });
      }),
    );
    window.history.replaceState({}, "", "/?job=1");
    const user = userEvent.setup();
    customRender(<TranslationView />);
    const now = await screen.findByRole("list", { name: "Translating now" });
    const cards = within(now).getAllByRole("listitem");
    expect(cards[0]).toHaveAttribute("data-selected", "true");
    expect(within(now).getByText("11%")).toBeVisible();
    expect(within(now).getByText("160 of 1,395 lines")).toBeVisible();
    expect(within(now).getByText("2 batches done")).toBeVisible();
    expect(within(now).getByText("9,193")).toBeVisible();
    expect(within(now).getAllByText("153 tok/s").length).toBeGreaterThanOrEqual(
      1,
    );
    expect(within(now).getByText("Queue job #12")).toBeVisible();
    expect(
      within(now).getByText(/Kolcsonlakas \(2019\)\.mkv \(embedded hu\)/),
    ).toBeVisible();
    expect(
      within(now).getByRole("link", { name: "Kölcsönlakás" }),
    ).toHaveAttribute("href", "/movies/2008");
    await user.click(within(now).getByRole("button", { name: "Stop" }));
    await waitFor(() =>
      expect(actions).toEqual([{ id: "12", action: "cancel" }]),
    );
  });

  it("filters history rows by title or model", async () => {
    server.use(
      http.get("/api/translation/history", () =>
        HttpResponse.json({
          data: [
            job(2, { media_title: "Dune: Part Two" }),
            job(3, { media_title: "Flow" }),
          ],
          total: 2,
        }),
      ),
    );
    const user = userEvent.setup();
    customRender(<TranslationView />);
    const history = await screen.findByRole("list", { name: "History" });
    expect(within(history).getByText("Dune: Part Two")).toBeVisible();
    expect(within(history).getByText("Flow")).toBeVisible();
    await user.type(screen.getByLabelText("Filter history"), "Flow");
    expect(within(history).queryByText("Dune: Part Two")).toBeNull();
    expect(within(history).getByText("Flow")).toBeVisible();
  });

  it("displays tok/s throughput on history rows and in expanded details", async () => {
    server.use(
      http.get("/api/translation/history", ({ request }) => {
        const status = new URL(request.url).searchParams.get("status");
        const rows = [
          job(11, {
            media_title: "Arrival",
            status: "completed",
            input_tokens: 12000,
            output_tokens: 0,
            duration_seconds: 100,
            tokens_per_second: 120.0,
            connections: [
              {
                connection_id: 1,
                backend_type: "openrouter",
                models: ["z-ai/glm-5.3-flash"],
                attempts: 1,
                batches: 4,
                input_tokens: 12000,
                output_tokens: 0,
                cost: 0.01,
                tokens_per_second: 120.0,
                failed_over: false,
                last_error_class: null,
              },
            ],
          }),
        ].filter((item) => !status || item.status === status);
        return HttpResponse.json({ data: rows, total: rows.length });
      }),
    );
    const user = userEvent.setup();
    customRender(<TranslationView />);
    const history = await screen.findByRole("list", { name: "History" });
    expect(within(history).getByText("120 tok/s")).toBeVisible();
    await user.click(within(history).getByRole("button", { name: /Arrival/ }));
    expect(within(history).getAllByText("120 tok/s").length).toBeGreaterThan(1);
    expect(within(history).getByText("Speed")).toBeVisible();
  });

  it("links history rows via resolved media_route and hides broken links when null", async () => {
    server.use(
      http.get("/api/translation/history", () =>
        HttpResponse.json({
          data: [
            job(21, {
              media_type: "movie",
              media_id: 1890,
              media_route: "/movies/2008",
              media_title: "Kölcsönlakás",
            }),
            job(22, {
              media_type: "episode",
              media_id: 999,
              media_route: "/series/42",
              media_title: "Severance",
            }),
            job(23, {
              media_type: "movie",
              media_id: 77777,
              media_route: null,
              media_title: "Deleted Film",
            }),
          ],
          total: 3,
        }),
      ),
    );
    const user = userEvent.setup();
    customRender(<TranslationView />);
    const history = await screen.findByRole("list", { name: "History" });

    await user.click(
      within(history).getByRole("button", { name: /Kölcsönlakás/ }),
    );
    expect(
      within(history).getByRole("link", { name: "Open movie" }),
    ).toHaveAttribute("href", "/movies/2008");

    await user.click(
      within(history).getByRole("button", { name: /Severance/ }),
    );
    expect(
      within(history).getByRole("link", { name: "Open series" }),
    ).toHaveAttribute("href", "/series/42");

    await user.click(
      within(history).getByRole("button", { name: /Deleted Film/ }),
    );
    expect(
      within(history)
        .getAllByRole("link")
        .map((el) => el.getAttribute("href")),
    ).toEqual(["/movies/2008", "/series/42"]);
  });

  it("animates an indeterminate progress bar while a running job is at 0%", async () => {
    server.use(
      http.get("/api/translation/history", ({ request }) => {
        const status = new URL(request.url).searchParams.get("status");
        const rows = [
          job(31, {
            media_title: "The Exam",
            media_route: "/movies/1953",
            status: "running",
            finished_at: null,
            input_tokens: 0,
            output_tokens: 0,
            live: {
              queue_job_id: 1,
              progress_value: 0,
              progress_max: 859,
              progress_message:
                "OpenCode (opencode/opencode-go/subq-savant-1.4-free): Batch 1: request in progress for 20 lines (attempt 3)",
            },
          }),
        ].filter((item) => !status || item.status === status);
        return HttpResponse.json({ data: rows, total: rows.length });
      }),
    );
    customRender(<TranslationView />);
    const now = await screen.findByRole("list", { name: "Translating now" });
    expect(within(now).getByText("0%")).toBeVisible();
    expect(
      within(now).getByText(/request in progress for 20 lines \(attempt 3\)/),
    ).toBeVisible();
    expect(
      within(now).getByRole("progressbar", { name: "Translation progress" }),
    ).toHaveAttribute("aria-valuenow", "100");
  });

  it("supports Retry, Pass to next back end, and Cancel in Activity", async () => {
    const actions: Array<{ kind: string; id: string; body?: unknown }> = [];
    state = {
      enabled: true,
      engine: 1,
      fallback_engine: 2,
      capabilities: ["queue"],
      instances: [
        second,
        engine({
          connections: [
            connection(1, { backend_type: "openrouter", model: "fast-1" }),
            connection(2, {
              backend_type: "openai_compatible",
              model: "codex/gpt-6-luna",
              values: {
                base_url: "http://ai-harness.bazarr.internal:8080/v1",
                model: "codex/gpt-6-luna",
              },
            }),
          ],
        }),
      ],
    };
    server.use(
      http.get("/api/translation/queue", () =>
        HttpResponse.json({
          data: [
            {
              job_id: "1",
              media_type: "movie",
              media_id: 1890,
              media_title: "Kölcsönlakás",
              source_language: "hu",
              target_language: "en",
              engine_instance_id: 1,
              last_connection_id: 1,
              can_retry: true,
              status: "awaiting_retry",
              queued_at: "2026-12-07T12:00:00",
            },
          ],
          total: 1,
        }),
      ),
      http.get("/api/translation/history", ({ request }) => {
        const status = new URL(request.url).searchParams.get("status");
        const rows = [
          job(1, {
            job_id: "1",
            media_title: "Kölcsönlakás",
            status: "awaiting_retry",
            can_retry: true,
            finished_at: null,
            connections: [
              {
                connection_id: 1,
                backend_type: "openrouter",
                models: ["fast-1"],
                attempts: 1,
                batches: 2,
                input_tokens: 5000,
                output_tokens: 0,
                cost: 0,
                failed_over: false,
                last_error_class: "interrupted",
              },
            ],
          }),
          job(2, {
            job_id: "2",
            media_title: "Active Movie",
            status: "running",
            finished_at: null,
            connections: [
              {
                connection_id: 1,
                backend_type: "openrouter",
                models: ["fast-1"],
                attempts: 0,
                batches: 1,
                input_tokens: 1500,
                output_tokens: 0,
                cost: 0,
                failed_over: false,
                last_error_class: null,
              },
            ],
          }),
        ].filter((item) => !status || item.status === status);
        return HttpResponse.json({ data: rows, total: rows.length });
      }),
      http.post(
        "/api/translation/jobs/:id/retry",
        async ({ params, request }) => {
          const body = await request.json();
          actions.push({ kind: "retry", id: String(params.id), body });
          return HttpResponse.json({
            action: "queued",
            job_id: String(params.id),
            queue_job_id: 42,
            connection_id:
              typeof (body as { connection_id?: number }).connection_id ===
              "number"
                ? (body as { connection_id: number }).connection_id
                : null,
          });
        },
      ),
      http.post("/api/translation/jobs/:id/cancel", ({ params }) => {
        actions.push({ kind: "cancel", id: String(params.id) });
        return HttpResponse.json({
          action: "cancelled",
          job_id: String(params.id),
          queue_job_id: null,
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<TranslationView />);

    const now = await screen.findByRole("list", { name: "Translating now" });
    await user.click(
      within(now).getByRole("button", { name: "Pass to Codex CLI" }),
    );
    await waitFor(() =>
      expect(actions).toContainEqual({
        kind: "retry",
        id: "2",
        body: { connection_id: 2 },
      }),
    );

    const waiting = await screen.findByRole("list", { name: "Waiting" });
    await user.click(within(waiting).getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(actions).toContainEqual({
        kind: "retry",
        id: "1",
        body: { mode: "same" },
      }),
    );
    await user.click(
      within(waiting).getByRole("button", { name: "Pass to Codex CLI" }),
    );
    await waitFor(() =>
      expect(actions).toContainEqual({
        kind: "retry",
        id: "1",
        body: { connection_id: 2 },
      }),
    );
    await user.click(within(waiting).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(actions).toContainEqual({ kind: "cancel", id: "1" }),
    );

    const history = screen.getByRole("list", { name: "History" });
    await user.click(
      within(history).getByRole("button", { name: /Kölcsönlakás/ }),
    );
    expect(
      within(history).getByRole("button", { name: "Retry" }),
    ).toBeVisible();
    expect(
      within(history).getByRole("button", { name: "Cancel retry" }),
    ).toBeVisible();
  });

  it("refreshes history automatically when a running job finishes", async () => {
    let finished = false;
    server.use(
      http.get("/api/translation/history", ({ request }) => {
        const status = new URL(request.url).searchParams.get("status");
        const rows = finished
          ? [job(1, { media_title: "Kölcsönlakás", status: "completed" })]
          : [
              job(1, {
                media_title: "Kölcsönlakás",
                status: "running",
                finished_at: null,
              }),
            ];
        const filtered = rows.filter(
          (item) => !status || item.status === status,
        );
        return HttpResponse.json({ data: filtered, total: filtered.length });
      }),
    );

    customRender(<TranslationView />);
    const now = await screen.findByRole("list", { name: "Translating now" });
    expect(within(now).getByText("Kölcsönlakás")).toBeVisible();
    expect(screen.queryByRole("list", { name: "History" })).toBeNull();

    finished = true;
    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: ["translation", "history", "running"],
      });
    });

    const history = await screen.findByRole("list", { name: "History" });
    expect(within(history).getByText("Kölcsönlakás")).toBeVisible();
    expect(within(history).getByText("Completed")).toBeVisible();
  });
});

describe("Translation page, uninstalled engine deduplication and secret hint refresh", () => {
  it("renders Google Translate once when an uninstalled instance row coexists with its catalog offer", async () => {
    state = {
      enabled: true,
      engine: null,
      fallback_engine: null,
      instances: [
        engine({ configured: false, connections: [] }),
        engine({
          id: 2,
          plugin_id: "google_translate",
          name: "Google Translate",
          official: false,
          plugin: null,
          configured: false,
          connections: [],
        }),
      ],
      available_engines: [
        {
          plugin_id: "google_translate",
          name: "Google Translate",
          version: "0.1.1",
          source: "official",
          free: true,
          destinations: ["https://translate.googleapis.com"],
        },
      ],
    };

    const user = userEvent.setup();
    customRender(<TranslationView />);
    expect(
      await screen.findByRole("button", { name: "Install Google Translate" }),
    ).toBeVisible();
    expect(screen.queryByText("Plugin not running")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Set it up by hand" }));
    const group = await screen.findByRole("radiogroup", { name: "Engine" });
    expect(within(group).getAllByText("Google Translate")).toHaveLength(1);
    expect(
      within(group).queryByText("Plugin not running"),
    ).not.toBeInTheDocument();
  });

  it("updates saved secret trailing characters in place immediately on connection save", async () => {
    const initial = connection(1, {
      backend_type: "openrouter",
      model: "z-ai/glm-5.3-flash",
      secrets: { api_key: { configured: true, last4: "f280", stale: false } },
    });
    const updated = connection(1, {
      backend_type: "openrouter",
      model: "z-ai/glm-5.3-flash",
      revision: 2,
      secrets: { api_key: { configured: true, last4: "9zxy", stale: false } },
    });
    let serverConnection = initial;
    state = {
      enabled: true,
      engine: 1,
      fallback_engine: null,
      instances: [engine({ connections: [initial] })],
    };
    server.use(
      http.get("/api/translation/state", () =>
        HttpResponse.json({
          ...state,
          instances: [engine({ connections: [serverConnection] })],
        }),
      ),
      http.patch("/api/translation/connections/:id", () => {
        serverConnection = updated;
        return HttpResponse.json({ connection: updated });
      }),
    );

    const user = userEvent.setup();
    await showPage();
    expect(await screen.findByText("Key ending f280")).toBeVisible();
    await user.click(screen.getByRole("button", { name: /Edit OpenRouter/i }));
    await user.type(
      screen.getByLabelText("API key"),
      "sk-or-v1-updated-key-value-9zxy",
    );
    await user.click(screen.getByRole("button", { name: "Save back end" }));
    expect(await screen.findByText("Key ending 9zxy")).toBeVisible();
  });

  it("retries and cancels waiting jobs in bulk from Activity", async () => {
    const bulkCalls: { kind: string; body: unknown }[] = [];
    state = {
      enabled: true,
      engine: 1,
      fallback_engine: null,
      capabilities: ["summary", "queue"],
      instances: [engine()],
    };
    server.use(
      http.get("/api/translation/queue", () =>
        HttpResponse.json({
          data: [
            {
              job_id: "101",
              media_type: "movie",
              media_id: 10,
              media_title: "Stuck Movie 1",
              source_language: "en",
              target_language: "hu",
              engine_instance_id: 1,
              last_connection_id: 1,
              can_retry: true,
              status: "awaiting_retry",
              queued_at: "2026-12-10T10:00:00Z",
            },
            {
              job_id: "102",
              media_type: "movie",
              media_id: 11,
              media_title: "Queued Movie 2",
              source_language: "en",
              target_language: "hu",
              engine_instance_id: 1,
              last_connection_id: null,
              can_retry: true,
              status: "queued",
              queued_at: "2026-12-10T10:05:00Z",
            },
          ],
          total: 2512,
        }),
      ),
      http.post("/api/translation/jobs/bulk/retry", async ({ request }) => {
        bulkCalls.push({ kind: "retry", body: await request.json() });
        return HttpResponse.json(
          { action: "queued", queued: 50, skipped: 0, remaining: 2461 },
          { status: 202 },
        );
      }),
      http.post("/api/translation/jobs/bulk/cancel", async ({ request }) => {
        bulkCalls.push({ kind: "cancel", body: await request.json() });
        return HttpResponse.json({
          action: "cancelled",
          cancelled: 2512,
          skipped: 0,
        });
      }),
    );

    const user = userEvent.setup();
    customRender(<TranslationView />);

    expect(await screen.findByText("2,512 queued")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Retry waiting" }));
    await waitFor(() =>
      expect(bulkCalls).toContainEqual({
        kind: "retry",
        body: { scope: "awaiting_retry" },
      }),
    );

    await user.click(
      screen.getByRole("button", { name: "Cancel all waiting" }),
    );
    await waitFor(() =>
      expect(bulkCalls).toContainEqual({
        kind: "cancel",
        body: { scope: "waiting" },
      }),
    );
  });
});

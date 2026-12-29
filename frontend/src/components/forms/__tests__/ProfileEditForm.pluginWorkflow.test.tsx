/* eslint-disable camelcase -- API fixtures use backend field names */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import { pluginActionsQueryKey } from "@/apis/hooks/pluginTools";
import queryClient from "@/apis/queries";
import type {
  PluginOptionSlotMeta,
  PluginSelectableOption,
} from "@/apis/raw/pluginTools";
import ProfileEditForm from "@/components/forms/ProfileEditForm";
import { customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";

async function openOptionSelect(
  user: ReturnType<typeof userEvent.setup>,
  label: string,
) {
  const input = await screen.findByRole("combobox", { name: label });
  await user.click(input);
  if (input.getAttribute("aria-expanded") !== "true") {
    await user.keyboard("{ArrowDown}");
  }
  const controlled = input.getAttribute("aria-controls");
  const listboxes = await screen.findAllByRole("listbox", { hidden: true });
  return (
    listboxes.find((box) => box.getAttribute("id") === controlled) ??
    listboxes[0]
  );
}

const LANGUAGES = [
  { code2: "en", name: "English" },
  { code2: "hu", name: "Hungarian" },
];

function makeProfile(
  overrides: Partial<Language.Profile> = {},
): Language.Profile {
  return {
    name: "Default Profile",
    profileId: 1,
    cutoff: null,
    items: [
      {
        id: 1,
        audio_exclude: "False",
        audio_only_include: "False",
        forced: "False",
        hi: "False",
        language: "en",
        translate_from: null,
      },
    ],
    mustContain: [],
    mustNotContain: [],
    originalFormat: null,
    tag: undefined,
    ...overrides,
  };
}

function mockStatusAndActions(payload: {
  selectableOptions?: Record<string, PluginSelectableOption[]>;
  optionSlots?: Record<string, PluginOptionSlotMeta>;
}) {
  server.use(
    http.get("/api/system/status", () =>
      HttpResponse.json({
        data: { translation_availability: { available: true, reason: "" } },
      }),
    ),
    http.get("/api/subtitles/plugin-actions", () =>
      HttpResponse.json({
        subtitle_actions: [],
        media_actions: [],
        selectable_options: payload.selectableOptions ?? {},
        option_slots: payload.optionSlots ?? {},
      }),
    ),
  );
}

async function waitForActionsLoaded() {
  await waitFor(() =>
    expect(queryClient.getQueryState(pluginActionsQueryKey)?.status).toBe(
      "success",
    ),
  );
}

describe("ProfileEditForm generic plugin options", () => {
  it("hides the plugin options section when no slots exist and profile has no saved plugin_options", async () => {
    mockStatusAndActions({});
    customRender(
      <ProfileEditForm languages={LANGUAGES} profile={makeProfile()} />,
    );
    await waitForActionsLoaded();

    expect(
      screen.queryByText("Plugin options (optional)"),
    ).not.toBeInTheDocument();
  });

  it("renders slots from selectable_options with metadata or title-cased fallback labels, supports bare and qualified ids, and clears cleanly", async () => {
    const user = userEvent.setup();
    const onComplete = vi.fn();
    mockStatusAndActions({
      optionSlots: {
        fallback_pipeline: {
          label: "Fallback Pipeline",
          description: "Choose the pipeline used when no match is found.",
          has_consumer: true,
        },
      },
      selectableOptions: {
        fallback_pipeline: [
          {
            plugin_id: "runner_a",
            id: "unique_plan",
            label: "Unique Plan",
            description: "",
          },
          {
            plugin_id: "runner_a",
            id: "shared_plan",
            label: "Shared Plan",
            description: "",
          },
          {
            plugin_id: "runner_b",
            id: "shared_plan",
            label: "Shared Plan",
            description: "",
          },
        ],
        post_check_mode: [
          {
            plugin_id: "checker_a",
            id: "strict",
            label: "Strict Check",
            description: "",
          },
        ],
      },
    });

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={makeProfile()}
        onComplete={onComplete}
      />,
    );
    await waitForActionsLoaded();

    expect(
      screen.getByText("Choose the pipeline used when no match is found."),
    ).toBeVisible();
    expect(
      screen.getByRole("combobox", { name: "Post Check Mode" }),
    ).toBeInTheDocument();

    const listbox = await openOptionSelect(user, "Fallback Pipeline");
    await user.click(
      within(listbox).getByRole("option", { name: "Unique Plan" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenLastCalledWith(
      expect.objectContaining({
        plugin_options: { fallback_pipeline: "unique_plan" },
      }),
    );

    const listbox2 = await openOptionSelect(user, "Fallback Pipeline");
    await user.click(
      within(listbox2).getByRole("option", { name: "Shared Plan (runner_b)" }),
    );
    const listbox3 = await openOptionSelect(user, "Post Check Mode");
    await user.click(
      within(listbox3).getByRole("option", { name: "Strict Check" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenLastCalledWith(
      expect.objectContaining({
        plugin_options: {
          fallback_pipeline: "runner_b:shared_plan",
          post_check_mode: "strict",
        },
      }),
    );

    await user.click(
      screen.getByRole("button", { name: "Clear Fallback Pipeline" }),
    );
    await user.click(
      screen.getByRole("button", { name: "Clear Post Check Mode" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenLastCalledWith(
      expect.objectContaining({ plugin_options: {} }),
    );
  });

  it("keeps an orphaned saved option visible as unavailable, shows note when has_consumer is false, and allows clearing", async () => {
    const user = userEvent.setup();
    const onComplete = vi.fn();
    mockStatusAndActions({
      optionSlots: {
        fallback_pipeline: {
          label: "Fallback Pipeline",
          has_consumer: false,
        },
      },
    });

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={makeProfile({
          plugin_options: { fallback_pipeline: "removed_plan" },
        })}
        onComplete={onComplete}
      />,
    );
    await waitForActionsLoaded();

    expect(
      await screen.findByDisplayValue("removed_plan (unavailable)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/No enabled plugin currently uses this option\./),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Clear Fallback Pipeline" }),
    );
    expect(
      screen.queryByText(/No enabled plugin currently uses this option\./),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenCalledWith(
      expect.objectContaining({ plugin_options: {} }),
    );
  });

  it("preserves a qualified saved pin matching a single active plugin without marking it unavailable", async () => {
    const user = userEvent.setup();
    const onComplete = vi.fn();
    mockStatusAndActions({
      optionSlots: {
        fallback_pipeline: {
          label: "Fallback Pipeline",
          has_consumer: true,
        },
      },
      selectableOptions: {
        fallback_pipeline: [
          {
            plugin_id: "runner_a",
            id: "solo_plan",
            label: "Solo Plan",
            description: "",
          },
        ],
      },
    });

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={makeProfile({
          plugin_options: { fallback_pipeline: "runner_a:solo_plan" },
        })}
        onComplete={onComplete}
      />,
    );
    await waitForActionsLoaded();

    expect(await screen.findByDisplayValue("Solo Plan")).toBeInTheDocument();
    expect(screen.queryByDisplayValue(/unavailable/)).not.toBeInTheDocument();
    expect(
      screen.queryByText(/No enabled plugin currently uses this option\./),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenCalledWith(
      expect.objectContaining({
        plugin_options: { fallback_pipeline: "runner_a:solo_plan" },
      }),
    );
  });

  it("ignores reserved prototype slot keys and guards inherited Object.prototype lookups", async () => {
    const user = userEvent.setup();
    const onComplete = vi.fn();
    const rawSelectable = JSON.parse(
      '{"__proto__":[{"plugin_id":"runner_a","id":"bad_dunder","label":"Bad Dunder","description":""}],' +
        JSON.stringify({
          constructor: [
            {
              plugin_id: "runner_a",
              id: "bad",
              label: "Bad Constructor",
              description: "",
            },
          ],
          prototype: [
            {
              plugin_id: "runner_a",
              id: "bad_proto",
              label: "Bad Prototype",
              description: "",
            },
          ],
          toString: [
            {
              plugin_id: "runner_a",
              id: "safe_fmt",
              label: "Safe Format",
              description: "",
            },
          ],
        }).slice(1),
    ) as Record<string, PluginSelectableOption[]>;
    const rawSaved = JSON.parse(
      '{"constructor":"evil","prototype":"evil","__proto__":"evil","safe_slot":"kept"}',
    ) as Record<string, string>;

    mockStatusAndActions({
      selectableOptions: rawSelectable,
      optionSlots: {},
    });

    // Unset plugin_options with a contributed `constructor` slot must not crash.
    const { unmount } = customRender(
      <ProfileEditForm languages={LANGUAGES} profile={makeProfile()} />,
    );
    await waitForActionsLoaded();
    expect(
      screen.queryByRole("combobox", { name: /constructor/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "ToString" }),
    ).toBeInTheDocument();
    unmount();

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={makeProfile({ plugin_options: rawSaved })}
        onComplete={onComplete}
      />,
    );
    await waitForActionsLoaded();

    expect(
      screen.queryByRole("combobox", { name: /constructor/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: /prototype/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: /proto/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "ToString" }),
    ).toBeInTheDocument();
    expect(
      await screen.findByDisplayValue("kept (unavailable)"),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenCalledTimes(1);
    const submitted = onComplete.mock.calls[0][0] as Language.Profile;
    expect(submitted.plugin_options).toEqual({ safe_slot: "kept" });
    expect(
      Object.prototype.hasOwnProperty.call(
        submitted.plugin_options,
        "constructor",
      ),
    ).toBe(false);
    expect(
      Object.prototype.hasOwnProperty.call(
        submitted.plugin_options,
        "prototype",
      ),
    ).toBe(false);
    expect(
      Object.prototype.hasOwnProperty.call(
        submitted.plugin_options,
        "__proto__",
      ),
    ).toBe(false);
  });
});

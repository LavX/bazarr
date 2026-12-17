/* eslint-disable camelcase -- API fixtures use backend field names */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import { pluginActionsQueryKey } from "@/apis/hooks/pluginTools";
import queryClient from "@/apis/queries";
import ProfileEditForm from "@/components/forms/ProfileEditForm";
import { customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";

async function openWorkflowSelect(user: ReturnType<typeof userEvent.setup>) {
  const input = await screen.findByRole("combobox", {
    name: "Pinned Fallback Workflow",
  });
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
  options: {
    plugin_id: string;
    id: string;
    label: string;
    description: string;
  }[];
  hasWorkflowProvider: boolean;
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
        selectable_options:
          payload.options.length > 0
            ? { fallback_workflow: payload.options }
            : {},
        has_workflow_provider: payload.hasWorkflowProvider,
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

describe("ProfileEditForm pinned fallback workflow", () => {
  it("hides the select when no options exist and the profile has no saved workflow_id", async () => {
    mockStatusAndActions({ options: [], hasWorkflowProvider: false });
    customRender(
      <ProfileEditForm languages={LANGUAGES} profile={makeProfile()} />,
    );
    await waitForActionsLoaded();

    expect(
      screen.queryByRole("combobox", { name: "Pinned Fallback Workflow" }),
    ).not.toBeInTheDocument();
  });

  it("uses bare id when unique and qualified plugin_id:id when ambiguous, storing null when cleared", async () => {
    const user = userEvent.setup();
    const onComplete = vi.fn();
    mockStatusAndActions({
      hasWorkflowProvider: true,
      options: [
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
    });

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={makeProfile()}
        onComplete={onComplete}
      />,
    );
    await waitForActionsLoaded();

    const listbox = await openWorkflowSelect(user);
    await user.click(
      within(listbox).getByRole("option", { name: "Unique Plan" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenLastCalledWith(
      expect.objectContaining({ workflow_id: "unique_plan" }),
    );

    const listbox2 = await openWorkflowSelect(user);
    await user.click(
      within(listbox2).getByRole("option", { name: "Shared Plan (runner_b)" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenLastCalledWith(
      expect.objectContaining({ workflow_id: "runner_b:shared_plan" }),
    );

    await user.click(
      screen.getByRole("button", { name: "Clear pinned fallback workflow" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenLastCalledWith(
      expect.objectContaining({ workflow_id: null }),
    );
  });

  it("keeps an orphaned workflow_id visible as unavailable, displays provider-disabled note, and allows clearing", async () => {
    const user = userEvent.setup();
    const onComplete = vi.fn();
    mockStatusAndActions({ options: [], hasWorkflowProvider: false });

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={makeProfile({ workflow_id: "removed_plan" })}
        onComplete={onComplete}
      />,
    );
    await waitForActionsLoaded();

    expect(
      await screen.findByDisplayValue("removed_plan (unavailable)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/No fallback workflow provider is currently enabled\./),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Clear pinned fallback workflow" }),
    );
    expect(
      screen.queryByText(
        /No fallback workflow provider is currently enabled\./,
      ),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenCalledWith(
      expect.objectContaining({ workflow_id: null }),
    );
  });

  it("preserves a qualified saved pin matching a single active plugin without marking it unavailable", async () => {
    const user = userEvent.setup();
    const onComplete = vi.fn();
    mockStatusAndActions({
      hasWorkflowProvider: true,
      options: [
        {
          plugin_id: "runner_a",
          id: "solo_plan",
          label: "Solo Plan",
          description: "",
        },
      ],
    });

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={makeProfile({ workflow_id: "runner_a:solo_plan" })}
        onComplete={onComplete}
      />,
    );
    await waitForActionsLoaded();

    expect(await screen.findByDisplayValue("Solo Plan")).toBeInTheDocument();
    expect(screen.queryByDisplayValue(/unavailable/)).not.toBeInTheDocument();
    expect(
      screen.queryByText(
        /No fallback workflow provider is currently enabled\./,
      ),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onComplete).toHaveBeenCalledWith(
      expect.objectContaining({ workflow_id: "runner_a:solo_plan" }),
    );
  });
});

/* eslint-disable camelcase -- API fixtures use backend field names */
import { Button } from "@mantine/core";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { pluginActionsQueryKey } from "@/apis/hooks/pluginTools";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import SubtitleToolsMenu from "@/components/SubtitleToolsMenu";
import { customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import { openSelect } from "@/tests/select";

const SAMPLE_ACTIONS = [
  {
    plugin_id: "acme_tool",
    id: "tidy_text",
    label: "Tidy Text",
    description: "Normalize punctuation and line breaks.",
    op: "process",
    media_types: ["movie", "source"],
    requires_existing_subtitle: true,
    group: "Polish Tools",
    supports_preview: true,
    formats: ["srt"],
    profiles: [
      { id: "light", label: "Light Pass" },
      { id: "strict", label: "Strict Pass" },
    ],
  },
  {
    plugin_id: "beta_tool",
    id: "ass_only",
    label: "ASS Layout",
    description: "Adjust script headers.",
    op: "process",
    media_types: ["movie"],
    requires_existing_subtitle: true,
    group: "Polish Tools",
    supports_preview: false,
    formats: ["ass"],
    profiles: [],
  },
  {
    plugin_id: "gamma_tool",
    id: "episode_only",
    label: "Episode Pass",
    description: "Only for episodes.",
    op: "process",
    media_types: ["episode"],
    requires_existing_subtitle: true,
    group: "Episode Group",
    supports_preview: false,
    formats: [],
    profiles: [],
  },
  {
    plugin_id: "delta_runner",
    id: "build_track",
    label: "Build Track",
    description: "Run an automated multi-step task.",
    op: "run",
    media_types: ["movie"],
    requires_existing_subtitle: false,
    group: "Automation",
    supports_preview: false,
    formats: [],
    profiles: [],
  },
];

function selection(
  overrides: Partial<FormType.ModifySubtitle> = {},
): FormType.ModifySubtitle {
  return {
    id: 42,
    type: "movie",
    language: "en",
    path: "/movies/example.en.srt",
    hi: "True",
    forced: "False",
    arr_instance_id: 3,
    ...overrides,
  };
}

async function waitForActionsLoaded() {
  await waitFor(() =>
    expect(queryClient.getQueryState(pluginActionsQueryKey)?.status).toBe(
      "success",
    ),
  );
}

describe("SubtitleToolsMenu dynamic plugin actions", () => {
  it("renders no extra plugin sections when no actions match", async () => {
    const user = userEvent.setup();
    customRender(
      <SubtitleToolsMenu selections={[selection()]}>
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );
    await waitForActionsLoaded();

    await user.click(screen.getByRole("button", { name: "Tools" }));
    expect(
      await screen.findByRole("menuitem", { name: "Cleanup & Style" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Polish Tools")).not.toBeInTheDocument();
    expect(screen.queryByText("Automation")).not.toBeInTheDocument();
  });

  it("filters by media type and format, groups dynamically, and submits with profile", async () => {
    const user = userEvent.setup();
    const posted: unknown[] = [];
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [{ job_id: 19, status: "completed" }],
    );
    server.use(
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({
          subtitle_actions: SAMPLE_ACTIONS,
          media_actions: [],
          selectable_options: {},
          option_slots: {},
        }),
      ),
      http.post("/api/subtitles/plugin-action", async ({ request }) => {
        posted.push(await request.json());
        return HttpResponse.json({ job_id: 19 }, { status: 202 });
      }),
    );

    customRender(
      <SubtitleToolsMenu selections={[selection()]}>
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );
    await waitForActionsLoaded();

    await user.click(screen.getByRole("button", { name: "Tools" }));
    const polishSub = await screen.findByRole("menuitem", {
      name: "Polish Tools",
    });
    const automationSub = screen.getByRole("menuitem", { name: "Automation" });
    await user.hover(automationSub);
    expect(
      await screen.findByRole("menuitem", { name: "Build Track" }),
    ).toBeInTheDocument();
    await user.hover(polishSub);
    const tidyItem = await screen.findByRole("menuitem", { name: "Tidy Text" });
    expect(
      screen.queryByRole("menuitem", { name: "ASS Layout" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("menuitem", { name: "Episode Pass" }),
    ).not.toBeInTheDocument();

    await user.click(tidyItem);
    const dialog = await screen.findByRole("dialog", { name: "Tidy Text" });
    expect(
      within(dialog).getByText("Normalize punctuation and line breaks."),
    ).toBeInTheDocument();
    expect(
      within(dialog).queryByLabelText("Target language"),
    ).not.toBeInTheDocument();

    const listbox = await openSelect(user, "Default");
    await user.click(
      within(listbox).getByRole("option", { name: "Strict Pass" }),
    );

    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toEqual({
      plugin_id: "acme_tool",
      action_id: "tidy_text",
      media_type: "movie",
      id: 42,
      arr_instance_id: 3,
      subtitle_ref: {
        language: "en",
        hi: true,
        forced: false,
        filename: "example.en.srt",
      },
      language: "en",
      hi: true,
      forced: false,
      params: { profile: "strict" },
    });
    expect(
      await screen.findByText(/Action queued\. Follow progress in Jobs\./),
    ).toBeInTheDocument();
  });

  it("shows optional target language for op=run and surfaces errors inline", async () => {
    const user = userEvent.setup();
    const posted: unknown[] = [];
    let attempt = 0;
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [{ job_id: 21, status: "completed" }],
    );
    server.use(
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({
          subtitle_actions: SAMPLE_ACTIONS,
          media_actions: [],
          selectable_options: {},
          option_slots: {},
        }),
      ),
      http.post("/api/subtitles/plugin-action", async ({ request }) => {
        attempt += 1;
        posted.push(await request.json());
        if (attempt === 1) {
          return HttpResponse.json(
            { error: "Plugin worker is busy." },
            { status: 500 },
          );
        }
        return HttpResponse.json({ job_id: 21 }, { status: 202 });
      }),
    );

    customRender(
      <SubtitleToolsMenu
        selections={[]}
        missingLanguage={{
          code2: "hu",
          name: "Hungarian",
          hi: false,
          forced: false,
          path: null,
        }}
        mediaId={42}
        mediaType="movie"
        arrInstanceId={3}
        mediaLabel="The Matrix"
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );
    await waitForActionsLoaded();

    await user.click(screen.getByRole("button", { name: "Tools" }));
    const automationSub = await screen.findByRole("menuitem", {
      name: "Automation",
    });
    expect(
      screen.queryByRole("menuitem", { name: "Polish Tools" }),
    ).not.toBeInTheDocument();
    await user.hover(automationSub);
    const runItem = await screen.findByRole("menuitem", {
      name: "Build Track",
    });

    await user.click(runItem);
    const dialog = await screen.findByRole("dialog", { name: "Build Track" });
    expect(
      within(dialog).getByText("Target: The Matrix (Hungarian)"),
    ).toBeInTheDocument();
    const langInput = within(dialog).getByLabelText("Target language");
    expect(langInput).toHaveValue("hu");
    await user.clear(langInput);
    await user.type(langInput, "de");

    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    expect(
      await within(dialog).findByText("Plugin worker is busy."),
    ).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(posted).toHaveLength(2));
    expect(posted[1]).toEqual({
      plugin_id: "delta_runner",
      action_id: "build_track",
      media_type: "movie",
      id: 42,
      arr_instance_id: 3,
      target_language: "de",
    });
  });

  it("matches source media selections", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({
          subtitle_actions: SAMPLE_ACTIONS,
          media_actions: [],
          selectable_options: {},
          option_slots: {},
        }),
      ),
    );

    customRender(
      <SubtitleToolsMenu
        selections={[
          selection({
            id: 7,
            type: "source",
            path: "/folder/video.en.srt",
            arr_instance_id: undefined,
          }),
        ]}
        mediaType="source"
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );
    await waitForActionsLoaded();

    await user.click(screen.getByRole("button", { name: "Tools" }));
    const polishSub = await screen.findByRole("menuitem", {
      name: "Polish Tools",
    });
    expect(
      screen.queryByRole("menuitem", { name: "Automation" }),
    ).not.toBeInTheDocument();
    await user.hover(polishSub);
    expect(
      await screen.findByRole("menuitem", { name: "Tidy Text" }),
    ).toBeInTheDocument();
  });
});

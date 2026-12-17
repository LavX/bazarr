/* eslint-disable camelcase -- API fixtures use backend field names */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { pluginActionsQueryKey } from "@/apis/hooks/pluginTools";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import PluginMediaActionsMenu from "@/components/PluginMediaActionsMenu";
import { customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";

const MEDIA_ACTIONS = [
  {
    plugin_id: "runner_a",
    id: "generate_sub",
    label: "Generate Track",
    description: "Create subtitles directly from audio.",
    op: "run",
    media_types: ["movie", "source"],
    requires_existing_subtitle: false,
    group: "Automation",
  },
  {
    plugin_id: "runner_b",
    id: "needs_existing",
    label: "Needs Existing",
    description: "Should be excluded from media bar.",
    op: "run",
    media_types: ["movie"],
    requires_existing_subtitle: true,
    group: "Automation",
  },
  {
    plugin_id: "runner_c",
    id: "sports_only",
    label: "Sports Run",
    description: "Only for sports events.",
    op: "run",
    media_types: ["sports"],
    requires_existing_subtitle: false,
    group: "Event Tools",
  },
];

async function waitForActionsLoaded() {
  await waitFor(() =>
    expect(queryClient.getQueryState(pluginActionsQueryKey)?.status).toBe(
      "success",
    ),
  );
}

describe("PluginMediaActionsMenu", () => {
  it("renders nothing when no media actions match", async () => {
    customRender(
      <PluginMediaActionsMenu mediaType="movie" id={5} itemLabel="Example" />,
    );
    await waitForActionsLoaded();
    expect(
      screen.queryByRole("button", { name: /Plugin Actions/i }),
    ).not.toBeInTheDocument();
  });

  it("filters matching actions, opens PluginActionModal, and posts to plugin-action", async () => {
    const user = userEvent.setup();
    const posted: unknown[] = [];
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [{ job_id: 31, status: "completed" }],
    );
    server.use(
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({
          subtitle_actions: [],
          media_actions: MEDIA_ACTIONS,
          selectable_options: {},
          has_workflow_provider: true,
        }),
      ),
      http.post("/api/subtitles/plugin-action", async ({ request }) => {
        posted.push(await request.json());
        return HttpResponse.json({ job_id: 31 }, { status: 202 });
      }),
    );

    customRender(
      <PluginMediaActionsMenu
        mediaType="movie"
        id={55}
        arrInstanceId={2}
        itemLabel="Arrival"
      />,
    );
    await waitForActionsLoaded();

    await user.click(
      screen.getByRole("button", { name: "Plugin Actions: Arrival" }),
    );
    const item = await screen.findByRole("menuitem", {
      name: "Generate Track",
    });
    expect(screen.getByText("Automation")).toBeInTheDocument();
    expect(
      screen.queryByRole("menuitem", { name: "Needs Existing" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("menuitem", { name: "Sports Run" }),
    ).not.toBeInTheDocument();

    await user.click(item);
    const dialog = await screen.findByRole("dialog", {
      name: "Generate Track",
    });
    await user.type(within(dialog).getByLabelText("Target language"), "hu");
    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toEqual({
      plugin_id: "runner_a",
      action_id: "generate_sub",
      workflow_id: "generate_sub",
      media_type: "movie",
      id: 55,
      arr_instance_id: 2,
      target_language: "hu",
    });
  });

  it("queues one request per target when given multiple targets", async () => {
    const user = userEvent.setup();
    const posted: unknown[] = [];
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [
        { job_id: 41, status: "completed" },
        { job_id: 42, status: "completed" },
      ],
    );
    let nextId = 41;
    server.use(
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({
          subtitle_actions: [],
          media_actions: MEDIA_ACTIONS,
          selectable_options: {},
          has_workflow_provider: true,
        }),
      ),
      http.post("/api/subtitles/plugin-action", async ({ request }) => {
        posted.push(await request.json());
        return HttpResponse.json({ job_id: nextId++ }, { status: 202 });
      }),
    );

    customRender(
      <PluginMediaActionsMenu
        mediaType="source"
        targets={[
          { id: 101, label: "Clip 1" },
          { id: 102, label: "Clip 2" },
        ]}
        itemLabel="Season 1"
        scopeLabel="episodes"
      />,
    );
    await waitForActionsLoaded();

    await user.click(
      screen.getByRole("button", { name: "Plugin Actions: Season 1" }),
    );
    await user.click(
      await screen.findByRole("menuitem", { name: "Generate Track" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Generate Track",
    });
    expect(
      within(dialog).getByText("Runs on 2 episodes in Season 1."),
    ).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(posted).toHaveLength(2));
    expect(posted).toEqual([
      {
        plugin_id: "runner_a",
        action_id: "generate_sub",
        workflow_id: "generate_sub",
        media_type: "source",
        id: 101,
      },
      {
        plugin_id: "runner_a",
        action_id: "generate_sub",
        workflow_id: "generate_sub",
        media_type: "source",
        id: 102,
      },
    ]);
  });

  it("retries only failed targets after a partial failure without re-queuing succeeded items", async () => {
    const user = userEvent.setup();
    const postedIds: number[] = [];
    let fail102 = true;
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [
        { job_id: 51, status: "completed" },
        { job_id: 52, status: "completed" },
        { job_id: 53, status: "completed" },
      ],
    );
    server.use(
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({
          subtitle_actions: [],
          media_actions: MEDIA_ACTIONS,
          selectable_options: {},
          has_workflow_provider: true,
        }),
      ),
      http.post("/api/subtitles/plugin-action", async ({ request }) => {
        const body = (await request.json()) as { id: number };
        postedIds.push(body.id);
        if (body.id === 102 && fail102) {
          return HttpResponse.json(
            { error: "Temporary failure." },
            { status: 500 },
          );
        }
        return HttpResponse.json({ job_id: body.id - 50 }, { status: 202 });
      }),
    );

    customRender(
      <PluginMediaActionsMenu
        mediaType="source"
        targets={[
          { id: 101, label: "Clip 1" },
          { id: 102, label: "Clip 2" },
          { id: 103, label: "Clip 3" },
        ]}
        itemLabel="Season 1"
        scopeLabel="episodes"
      />,
    );
    await waitForActionsLoaded();

    await user.click(
      screen.getByRole("button", { name: "Plugin Actions: Season 1" }),
    );
    await user.click(
      await screen.findByRole("menuitem", { name: "Generate Track" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Generate Track",
    });

    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(postedIds).toHaveLength(3));
    expect(postedIds).toEqual([101, 102, 103]);
    expect(
      await within(dialog).findByText(
        "2 of 3 already queued. 1 failed: Temporary failure.",
      ),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "2 of 3 already queued. Confirm retries 1 remaining item.",
      ),
    ).toBeInTheDocument();

    fail102 = false;
    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(postedIds).toHaveLength(4));
    expect(postedIds).toEqual([101, 102, 103, 102]);
    expect(
      await screen.findByText("Queued 3 jobs. Follow progress in Jobs."),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Generate Track" }),
      ).not.toBeInTheDocument(),
    );
  });
});

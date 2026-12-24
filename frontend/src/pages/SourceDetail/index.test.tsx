/* eslint-disable camelcase */
import { createMemoryRouter, RouterProvider } from "react-router";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { vi } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import { invalidateSourceDetails } from "@/apis/queries/sourceDetails";
import client from "@/apis/raw/client";
import { AllProviders } from "@/providers";
import { act, fireEvent, rawRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import { sourceDetailApi, sourceDetailKeys, type SourceItem } from "./api";
import {
  SourceLeagueDetailView,
  SourceMovieActions,
  SourceMovieDetailView,
  SourceSeriesDetailView,
} from ".";

const movie = {
  id: 7,
  source_id: 3,
  library_id: 11,
  kind: "movie",
  group_id: null,
  title: "Folder movie",
  parsed_title: "Folder movie",
  year: "2026",
  poster: null,
  imdb_id: null,
  profile_id: 1,
  monitored: true,
  identity_state: "identified",
  identity_candidates: [],
  path: "/media/movie.mkv",
  scene_name: null,
  season: null,
  episode: null,
  arr_shadow: false,
  audio_language: ["English", "Japanese"],
  subtitles: [
    ["en:hi", "/media/movie.en.hi.srt", 60],
    ["de", null, null, "pgs"],
  ],
  missing_subtitles: ["hu:forced"],
};

function openPage(kind: "movie" | "series" | "sports") {
  const route = `/${kind === "movie" ? "movies" : kind}/source`;
  const router = createMemoryRouter(
    [
      {
        path: `${route}/:id`,
        element:
          kind === "movie" ? (
            <SourceMovieDetailView />
          ) : kind === "series" ? (
            <SourceSeriesDetailView />
          ) : (
            <SourceLeagueDetailView />
          ),
      },
      {
        path: "/subtitles/edit/:type/:id/:language",
        element: <div>Source subtitle editor route</div>,
      },
    ],
    {
      initialEntries: [`${route}/7`],
    },
  );
  return {
    ...rawRender(
      <AllProviders>
        <RouterProvider router={router} />
      </AllProviders>,
    ),
    router,
  };
}

beforeEach(() => {
  server.use(
    http.get("/api/system/settings", () =>
      HttpResponse.json({ general: {}, media_sources: { visible: true } }),
    ),
    http.get("/api/system/media-sources", () =>
      HttpResponse.json({
        data: [
          {
            id: 3,
            name: "Folder owner",
            kind: "folder",
            enabled: true,
            libraries: [{ id: 11, enabled: true, content_kind: "movie" }],
          },
        ],
      }),
    ),
    http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
    http.get("/api/system/languages", () => HttpResponse.json([])),
    http.get("/api/sources/items/7", () => HttpResponse.json(movie)),
    http.get("/api/sources/items/7/history", () =>
      HttpResponse.json({ data: [], total: 0 }),
    ),
    http.get("/api/sources/groups/7/history", () =>
      HttpResponse.json({ data: [], total: 0 }),
    ),
  );
});

it("groups source events by season and uses the source item action", async () => {
  const user = userEvent.setup();
  const search = vi.fn();
  const identify = vi.fn();
  const events = [
    {
      ...movie,
      kind: "sports_event",
      id: 60,
      title: "Earlier race",
      season: 2026,
      episode: 2,
      event_date: "2026-02-03",
      part_name: "Qualifying",
    },
    {
      ...movie,
      kind: "sports_event",
      id: 61,
      title: "Later race",
      season: 2026,
      event_date: "2026-04-04",
    },
    { ...movie, kind: "sports_event", id: 62, title: "Friendly" },
  ];
  server.use(
    http.get("/api/sources/groups/7", ({ request }) => {
      expect(new URL(request.url).searchParams.get("kind")).toBe("league");
      return HttpResponse.json({
        ...movie,
        kind: "league",
        title: "Folder league",
      });
    }),
    http.get("/api/sources/groups/7/items", () =>
      HttpResponse.json({ data: events, total: events.length }),
    ),
    http.get("/api/sources/items/60", ({ request }) => {
      expect(new URL(request.url).searchParams.get("kind")).toBe(
        "sports_event",
      );
      return HttpResponse.json(events[0]);
    }),
    http.post("/api/sources/items/60/search", () => {
      search();
      return HttpResponse.json({ job_id: null });
    }),
    http.patch("/api/sources/items/60", async ({ request }) => {
      expect(new URL(request.url).searchParams.get("kind")).toBe(
        "sports_event",
      );
      identify(await request.json());
      return HttpResponse.json(events[0]);
    }),
  );
  openPage("sports");
  expect(await screen.findByText("Season 2026")).toBeVisible();
  expect(screen.getByText("Unknown season")).toBeVisible();
  expect(
    screen
      .getAllByRole("row")
      .filter((row) => /race/i.test(row.textContent ?? ""))
      .map((row) => row.textContent),
  ).toEqual([
    expect.stringContaining("Earlier race"),
    expect.stringContaining("Later race"),
  ]);
  expect(screen.getByText("2026-02-03")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Earlier race" }));
  const dialog = within(await screen.findByRole("dialog"));
  await user.click(await dialog.findByRole("button", { name: /^Search$/ }));
  await waitFor(() => expect(search).toHaveBeenCalledTimes(1));
  expect(dialog.getByRole("button", { name: "Manual Search" })).toBeEnabled();
  expect(dialog.getByRole("button", { name: "Upload" })).toBeEnabled();
  await user.click(dialog.getByRole("button", { name: "Identity fix" }));
  const correction = within(
    await screen.findByRole("dialog", { name: "Identity fix" }),
  );
  await user.clear(correction.getByLabelText("Part"));
  await user.type(correction.getByLabelText("Part"), "Sprint");
  await user.click(correction.getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(identify).toHaveBeenCalledWith({
      title: "Earlier race",
      year: 2026,
      event_date: "2026-02-03",
      season: 2026,
      round: 2,
      part_name: "Sprint",
    }),
  );
});

it.each([
  { clear: "Date", empty: false },
  { clear: "Season", empty: false },
  { clear: "Round", empty: false },
  { clear: null, empty: false },
  { clear: null, empty: true },
])(
  "preserves Sports identity fields with $clear cleared and empty=$empty",
  async ({ clear, empty }) => {
    const user = userEvent.setup();
    const identify = vi.fn();
    const event = {
      ...movie,
      id: 60,
      kind: "sports_event",
      title: "Identity race",
      season: empty ? null : 2026,
      episode: empty ? null : 2,
      event_date: empty ? null : "2026-02-03",
      part_name: "Qualifying",
    };
    server.use(
      http.get("/api/sources/groups/7", () =>
        HttpResponse.json({ ...movie, kind: "league", title: "Folder league" }),
      ),
      http.get("/api/sources/groups/7/items", () =>
        HttpResponse.json({ data: [event], total: 1 }),
      ),
      http.get("/api/sources/items/60", () => HttpResponse.json(event)),
      http.patch("/api/sources/items/60", async ({ request }) => {
        identify(await request.json());
        return HttpResponse.json(event);
      }),
    );
    openPage("sports");
    await user.click(await screen.findByRole("button", { name: event.title }));
    const dialog = within(
      await screen.findByRole("dialog", { name: event.title }),
    );
    await user.click(dialog.getByRole("button", { name: "Identity fix" }));
    const correction = within(
      await screen.findByRole("dialog", { name: "Identity fix" }),
    );
    if (clear) await user.clear(correction.getByLabelText(clear));
    if (empty) {
      fireEvent.change(correction.getByLabelText("Date"), {
        target: { value: "2026-02-03" },
      });
    }
    await user.click(correction.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(identify).toHaveBeenCalledWith({
        title: event.title,
        year: 2026,
        part_name: "Qualifying",
        ...(!empty
          ? {
              event_date: clear === "Date" ? null : event.event_date,
              season: clear === "Season" ? null : event.season,
              round: clear === "Round" ? null : event.episode,
            }
          : { event_date: "2026-02-03" }),
      }),
    );
  },
);

it("keeps manual Sports tools available for an unprofiled, shadowed recording", async () => {
  const user = userEvent.setup();
  const event = {
    ...movie,
    id: 60,
    kind: "sports_event",
    title: "Unprofiled recording",
    identity_state: "unmatched",
    profile_id: null,
    effective_profile_id: null,
    arr_shadow: true,
    shadowed_by: "Race archive",
  };
  server.use(
    http.get("/api/sources/groups/7", () =>
      HttpResponse.json({ ...movie, kind: "league", title: "Folder league" }),
    ),
    http.get("/api/sources/groups/7/items", () =>
      HttpResponse.json({ data: [event], total: 1 }),
    ),
    http.get("/api/sources/items/60", () => HttpResponse.json(event)),
  );
  openPage("sports");
  expect(await screen.findByText("Managed by Race archive")).toBeVisible();
  await user.click(await screen.findByRole("button", { name: event.title }));
  const dialog = within(
    await screen.findByRole("dialog", { name: event.title }),
  );
  expect(dialog.getByRole("button", { name: "Search" })).toBeDisabled();
  expect(dialog.getByRole("button", { name: "Manual Search" })).toBeEnabled();
  expect(dialog.getByRole("button", { name: "Upload" })).toBeEnabled();
  expect(dialog.queryByRole("button", { name: "Actions" })).toBeNull();
  expect(dialog.getByRole("button", { name: "Subtitle Tools" })).toBeDisabled();
  await user.click(dialog.getByRole("button", { name: "Manual Search" }));
  expect(
    await screen.findByRole("dialog", { name: "Search Subtitles" }),
  ).toBeVisible();
});

const toolEvent = {
  ...movie,
  id: 60,
  kind: "sports_event",
  group_id: 7,
  title: "Wet race recording",
  path: "/media/race.mkv",
  subtitles: [
    ["en:hi", "/media/race.en.hi.srt", 60],
    ["de", null, null, "pgs"],
  ],
};

function serveToolEvent(current: () => object = () => toolEvent) {
  server.use(
    http.get("/api/sources/groups/7", () =>
      HttpResponse.json({ ...movie, kind: "league", title: "Folder league" }),
    ),
    http.get("/api/sources/groups/7/items", () =>
      HttpResponse.json({ data: [toolEvent], total: 1 }),
    ),
    http.get("/api/sources/items/60", ({ request }) => {
      expect(new URL(request.url).searchParams.get("kind")).toBe(
        "sports_event",
      );
      return HttpResponse.json(current());
    }),
  );
}

it("opens subtitle tools for the selected Sports recording and uses its source file for mods, Sync and Edit", async () => {
  const user = userEvent.setup();
  const writes = vi.fn();
  const references = vi.fn();
  serveToolEvent();
  server.use(
    http.get("/api/subtitles", ({ request }) => {
      references(Object.fromEntries(new URL(request.url).searchParams));
      return HttpResponse.json({
        data: {
          audio_tracks: [{ stream: "a:0", name: "Race audio", language: "en" }],
          embedded_subtitles_tracks: [],
          external_subtitles_tracks: [],
        },
      });
    }),
    http.patch("/api/subtitles", async ({ request }) => {
      writes(
        new URL(request.url).searchParams.get("action"),
        Object.fromEntries(await request.formData()),
      );
      return new HttpResponse(null, { status: 204 });
    }),
  );
  const { router } = openPage("sports");
  await user.click(
    await screen.findByRole("button", { name: toolEvent.title }),
  );
  const event = within(
    await screen.findByRole("dialog", { name: toolEvent.title }),
  );
  expect(event.queryByRole("button", { name: "Upgrade" })).toBeNull();
  expect(event.getByRole("button", { name: "Manual Search" })).toBeEnabled();
  expect(event.getByRole("button", { name: "Upload" })).toBeEnabled();
  await user.click(
    await event.findByRole("button", { name: "Subtitle Tools" }),
  );
  const tools = within(
    await screen.findByRole("dialog", { name: "Subtitle Tools" }),
  );
  expect(
    await tools.findByRole("checkbox", { name: /race\.en\.hi\.srt/ }),
  ).toBeEnabled();
  expect(tools.queryByRole("checkbox", { name: /pgs/ })).toBeNull();
  expect(tools.queryByRole("button", { name: "Upgrade" })).toBeNull();
  expect(tools.getByRole("button", { name: "History" })).toBeVisible();

  await user.click(tools.getByRole("button", { name: "Actions" }));
  expect(
    screen.queryByRole("menuitem", { name: /OCR to text|Extract to file/i }),
  ).toBeNull();
  await user.hover(
    await screen.findByRole("menuitem", { name: "Cleanup & Style" }),
  );
  await user.click(
    await screen.findByRole("menuitem", { name: "Remove Style Tags" }),
  );
  await waitFor(() =>
    expect(writes).toHaveBeenNthCalledWith(1, "remove_tags", {
      id: "60",
      type: "source",
      path: "/media/race.en.hi.srt",
      language: "en",
      hi: "True",
      forced: "False",
    }),
  );

  await user.click(tools.getByRole("button", { name: "Actions" }));
  await user.hover(
    await screen.findByRole("menuitem", { name: "Sync & Timing" }),
  );
  await user.click(await screen.findByRole("menuitem", { name: "Sync..." }));
  const sync = within(
    await screen.findByRole("dialog", { name: "Sync Subtitle Options" }),
  );
  await waitFor(() =>
    expect(references).toHaveBeenCalledWith({
      sourceItemId: "60",
      subtitlesPath: "/media/race.en.hi.srt",
    }),
  );
  await user.click(sync.getByRole("button", { name: "Sync" }));
  await waitFor(() =>
    expect(writes).toHaveBeenNthCalledWith(
      2,
      "sync",
      expect.objectContaining({
        id: "60",
        type: "source",
        path: "/media/race.en.hi.srt",
      }),
    ),
  );
  expect(writes.mock.calls[1][1]).not.toHaveProperty("arr_instance_id");
  await waitFor(() =>
    expect(
      screen.queryByRole("dialog", { name: "Sync Subtitle Options" }),
    ).toBeNull(),
  );

  await user.click(tools.getByRole("button", { name: "Actions" }));
  await user.click(await screen.findByRole("menuitem", { name: "Edit" }));
  expect(await screen.findByText("Source subtitle editor route")).toBeVisible();
  expect(router.state.location.pathname).toBe(
    "/subtitles/edit/source/60/en%3Ahi",
  );
});

it("withholds event actions after its numeric ID resolves under a different source owner", async () => {
  const user = userEvent.setup();
  const write = vi.fn();
  serveToolEvent(() => ({ ...toolEvent, source_id: 4, title: "Foreign race" }));
  server.use(
    http.patch("/api/subtitles", () => {
      write();
      return new HttpResponse(null, { status: 204 });
    }),
  );
  openPage("sports");
  await user.click(
    await screen.findByRole("button", { name: toolEvent.title }),
  );
  const dialog = within(
    await screen.findByRole("dialog", { name: "Event unavailable" }),
  );
  expect(dialog.getByRole("alert")).toHaveTextContent(
    "This event is no longer available.",
  );
  expect(dialog.queryByRole("button", { name: "Actions" })).toBeNull();
  expect(dialog.queryByRole("button", { name: "Subtitle Tools" })).toBeNull();
  expect(dialog.queryByText("Foreign race")).toBeNull();
  expect(write).not.toHaveBeenCalled();
});

it.each(["league", "event list", "event dialog"] as const)(
  "keeps confirmed %s absence through a failed revisit and restores it on success",
  async (removed) => {
    const user = userEvent.setup();
    const league = { ...movie, kind: "league", title: "Cached league" };
    const event = {
      ...movie,
      id: 60,
      group_id: league.id,
      kind: "sports_event",
      title: "Cached race",
      season: 2026,
    };
    const restoredLeague = { ...league, title: "Restored league" };
    const restoredEvent = { ...event, title: "Restored race" };
    let status = 200;
    let restored = false;
    const readDetail = vi.fn();
    function respond(resource: typeof removed, data: object) {
      if (resource === removed) {
        readDetail(status);
        if (status !== 200)
          return HttpResponse.json({ error: "request_failed" }, { status });
      }
      return HttpResponse.json(data);
    }
    server.use(
      http.get("/api/sources/groups/7", () =>
        respond("league", restored ? restoredLeague : league),
      ),
      http.get("/api/sources/groups/7/items", () =>
        respond("event list", {
          data: [restored && removed === "event list" ? restoredEvent : event],
          total: 1,
        }),
      ),
      http.get("/api/sources/items/60", () =>
        respond("event dialog", restored ? restoredEvent : event),
      ),
    );
    const { unmount } = openPage("sports");
    const race = await screen.findByRole("button", { name: event.title });
    if (removed === "event dialog") {
      await user.click(race);
      const dialog = within(
        await screen.findByRole("dialog", { name: event.title }),
      );
      await waitFor(() =>
        expect(
          queryClient.getQueryState(sourceDetailKeys.item(60, "sports_event"))
            ?.status,
        ).toBe("success"),
      );
      expect(
        dialog.getByRole("button", { name: "Manual Search" }),
      ).toBeVisible();
      expect(dialog.getByText("movie.en.hi.srt")).toBeVisible();
    }

    const key =
      removed === "league"
        ? sourceDetailKeys.group(7, "league")
        : removed === "event list"
          ? sourceDetailKeys.leagueEvents(7)
          : sourceDetailKeys.item(60, "sports_event");
    const unavailableMessage = {
      league: "This league is no longer available.",
      "event list": "These events are no longer available.",
      "event dialog": "This event is no longer available.",
    }[removed];
    status = 404;
    await act(async () => {
      await invalidateSourceDetails(queryClient, {
        sourceId: 3,
        libraryId: 11,
      });
    });
    expect(await screen.findByText(unavailableMessage)).toBeVisible();
    readDetail.mockClear();
    await act(async () => {
      await invalidateSourceDetails(queryClient, {
        sourceId: 3,
        libraryId: 12,
      });
    });
    expect(readDetail).not.toHaveBeenCalled();

    status = 503;
    if (removed === "event dialog") {
      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      await user.click(
        await screen.findByRole("button", { name: event.title }),
      );
    } else {
      unmount();
      openPage("sports");
    }
    await waitFor(() =>
      expect(queryClient.getQueryState(key)?.error).toMatchObject({
        response: { status: 503 },
      }),
    );
    expect(screen.getByText(unavailableMessage)).toBeVisible();

    if (removed === "event dialog") {
      const dialog = within(
        screen.getByRole("dialog", { name: "Event unavailable" }),
      );
      expect(
        dialog.queryByRole("button", { name: "Change Profile" }),
      ).not.toBeInTheDocument();
      expect(
        dialog.queryByRole("button", { name: "Identity fix" }),
      ).not.toBeInTheDocument();
      expect(dialog.queryByText("movie.en.hi.srt")).not.toBeInTheDocument();
    } else {
      expect(
        screen.queryByRole("button", { name: event.title }),
      ).not.toBeInTheDocument();
      if (removed === "league") {
        expect(
          screen.queryByText(league.title, { exact: true }),
        ).not.toBeInTheDocument();
      } else {
        expect(
          screen.getByRole("heading", { name: league.title }),
        ).toBeVisible();
      }
      expect(screen.getByRole("alert")).toBeVisible();
    }

    restored = true;
    status = 200;
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: key, exact: true });
    });
    if (removed === "event dialog") {
      const dialog = within(
        await screen.findByRole("dialog", { name: restoredEvent.title }),
      );
      expect(
        dialog.getByRole("button", { name: "Change Profile" }),
      ).toBeVisible();
      expect(
        dialog.getByRole("button", { name: "Identity fix" }),
      ).toBeVisible();
      expect(dialog.getByText("movie.en.hi.srt")).toBeVisible();
    } else if (removed === "league") {
      expect(
        await screen.findByRole("heading", { name: restoredLeague.title }),
      ).toBeVisible();
      expect(
        await screen.findByRole("button", { name: event.title }),
      ).toBeVisible();
    } else {
      expect(
        await screen.findByRole("button", { name: restoredEvent.title }),
      ).toBeVisible();
    }
    expect(screen.queryByText(unavailableMessage)).not.toBeInTheDocument();
  },
);

it("reads the source movie despite a colliding Arr cache and normalizes its stored subtitle rows", async () => {
  const user = userEvent.setup();
  queryClient.setQueryData([QueryKeys.Movies, 7], { title: "Wrong Arr movie" });
  queryClient.setQueryData(sourceDetailKeys.item(7, "episode"), {
    ...movie,
    kind: "episode",
    title: "Wrong source episode",
  });
  openPage("movie");
  expect(
    await screen.findByRole("heading", { name: /Folder movie/ }),
  ).toBeVisible();
  expect(screen.queryByText("Wrong Arr movie")).not.toBeInTheDocument();
  expect(screen.queryByText("Wrong source episode")).not.toBeInTheDocument();
  expect(screen.getByText("English", { exact: true })).toBeVisible();
  expect(screen.getByText("Japanese", { exact: true })).toBeVisible();
  expect(screen.getByText("movie.en.hi.srt")).toBeVisible();
  expect(screen.getByText("en:HI")).toBeVisible();
  expect(screen.getByText("hu:Forced")).toBeVisible();
  expect(screen.getByText("PGS")).toBeVisible();
  await waitFor(() =>
    expect(screen.getAllByLabelText("Actions")).toHaveLength(2),
  );
  expect(queryClient.getQueryData(sourceDetailKeys.item(7))).toMatchObject({
    id: 7,
    title: "Folder movie",
  });
  expect(screen.getByRole("button", { name: "Upgrade" })).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Subtitle Tools" }));
  const tools = within(
    await screen.findByRole("dialog", { name: "Subtitle Tools" }),
  );
  await waitFor(() =>
    expect(tools.getByRole("button", { name: "Upgrade" })).toBeVisible(),
  );
});

it("labels untagged source audio tracks while preserving named tracks", async () => {
  server.use(
    http.get("/api/sources/items/7", () =>
      HttpResponse.json({
        ...movie,
        audio_language: ["English", null, "Japanese"],
      }),
    ),
  );

  openPage("movie");

  expect(
    await screen.findByRole("heading", { name: /Folder movie/ }),
  ).toBeVisible();
  expect(screen.getAllByLabelText("Audio Language")).toHaveLength(3);
  expect(
    screen
      .getAllByLabelText("Audio Language")
      .map((badge) => badge.textContent),
  ).toEqual(["English", "Unknown", "Japanese"]);
});

it("sends search and scan to the source item and its owning library", async () => {
  const user = userEvent.setup();
  const search = vi.fn();
  const scan = vi.fn();
  server.use(
    http.post("/api/sources/items/7/search", () => {
      search();
      return HttpResponse.json({ job_id: null });
    }),
    http.post("/api/system/media-sources/3/libraries/11/scan", () => {
      scan();
      return HttpResponse.json({ job_id: null });
    }),
  );
  openPage("movie");
  const searchButton = await screen.findByRole("button", { name: "Search" });
  await waitFor(() => expect(searchButton).toBeEnabled());
  await user.click(searchButton);
  await waitFor(() => expect(search).toHaveBeenCalledTimes(1));
  await user.click(screen.getByRole("button", { name: "Scan Disk" }));
  await waitFor(() => expect(scan).toHaveBeenCalledTimes(1));
});

it("clears the profile with source JSON and preserves a failed identity edit for retry", async () => {
  const user = userEvent.setup();
  const patches: unknown[] = [];
  server.use(
    http.patch("/api/sources/items/7", async ({ request }) => {
      const body = await request.json();
      patches.push(body);
      if (body && typeof body === "object" && "profile_id" in body)
        return HttpResponse.json({ ...movie, profile_id: null });
      return HttpResponse.json(
        {
          error: "conflict",
          message:
            "The candidate list changed. Refresh the title and choose again.",
        },
        { status: 409 },
      );
    }),
  );
  openPage("movie");
  await user.click(
    await screen.findByRole("button", { name: "Change Profile" }),
  );
  await user.click(
    await screen.findByRole("button", { name: "Clear Profile" }),
  );
  await waitFor(() => expect(patches).toContainEqual({ profile_id: null }));
  await user.click(screen.getByRole("button", { name: "Identity fix" }));
  const dialog = await screen.findByRole("dialog", { name: "Identity fix" });
  await user.clear(within(dialog).getByLabelText(/^Title/));
  await user.type(within(dialog).getByLabelText(/^Title/), "Corrected movie");
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  expect(
    await within(dialog).findByText(
      "The candidate list changed. Refresh the title and choose again.",
    ),
  ).toBeVisible();
  expect(within(dialog).getByLabelText(/^Title/)).toHaveValue(
    "Corrected movie",
  );
  expect(patches).toContainEqual({ title: "Corrected movie", year: 2026 });
});

it("pages episodes by group and opens only source episode actions", async () => {
  const user = userEvent.setup();
  const list = vi.fn();
  server.use(
    http.get("/api/sources/groups/7", () =>
      HttpResponse.json({ ...movie, kind: "show", title: "Folder show" }),
    ),
    http.get("/api/sources/items", ({ request }) => {
      const params = new URL(request.url).searchParams;
      list(Object.fromEntries(params));
      return HttpResponse.json({
        data: [
          {
            ...movie,
            id: 71,
            kind: "episode",
            group_id: 7,
            title: "Folder episode",
            season: 2,
            episode: 3,
          },
        ],
        total: 51,
      });
    }),
    http.get("/api/sources/items/71", () =>
      HttpResponse.json({
        ...movie,
        id: 71,
        kind: "episode",
        group_id: 7,
        title: "Folder episode",
      }),
    ),
  );
  openPage("series");
  await user.click(
    await screen.findByRole("button", { name: "Folder episode" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Folder episode" });
  await waitFor(() =>
    expect(
      within(dialog).getByRole("button", { name: "Manual Search" }),
    ).toBeVisible(),
  );
  expect(list).toHaveBeenCalledWith({
    group_id: "7",
    kind: "episode",
    start: "0",
    length: "-1",
  });
  expect(screen.queryByText("Extract Embedded Tracks")).not.toBeInTheDocument();
});

it("keeps profile writes typed as a number or null", async () => {
  const bodies: unknown[] = [];
  const kinds: (string | null)[] = [];
  server.use(
    http.patch("/api/sources/groups/7", async ({ request }) => {
      bodies.push(await request.json());
      kinds.push(new URL(request.url).searchParams.get("kind"));
      return HttpResponse.json({ ...movie, kind: "show" });
    }),
  );
  await sourceDetailApi.updateProfile("groups", 7, 4);
  await sourceDetailApi.updateProfile("groups", 7, null);
  expect(bodies).toEqual([{ profile_id: 4 }, { profile_id: null }]);
  expect(kinds).toEqual(["show", "show"]);
});

it("uses an inherited profile and backend subtitle details", async () => {
  server.use(
    http.get("/api/sources/items/7", () =>
      HttpResponse.json({
        ...movie,
        profile_id: null,
        effective_profile_id: 4,
        subtitle_details: [
          {
            code2: "fr",
            name: "French",
            hi: false,
            forced: false,
            path: "/media/authoritative.fr.srt",
          },
        ],
        missing_subtitle_details: [
          { code2: "es", name: "Spanish", hi: false, forced: true },
        ],
      }),
    ),
  );
  openPage("movie");
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Manual Search" })).toBeEnabled(),
  );
  expect(screen.getByText("authoritative.fr.srt")).toBeVisible();
  expect(screen.queryByText("movie.en.hi.srt")).not.toBeInTheDocument();
  expect(screen.getByText("es:Forced")).toBeVisible();
});

it.each(["source", "library"] as const)(
  "disables file actions for a disabled %s while keeping metadata edits available",
  async (disabled) => {
    server.use(
      http.get("/api/system/media-sources", () =>
        HttpResponse.json({
          data: [
            {
              id: 3,
              name: "Disabled owner",
              kind: "folder",
              enabled: disabled !== "source",
              libraries: [
                {
                  id: 11,
                  enabled: disabled !== "library",
                  content_kind: "movie",
                },
              ],
            },
          ],
        }),
      ),
    );
    openPage("movie");
    await screen.findByRole("heading", { name: /Folder movie/ });
    await screen.findByText("Disabled owner");
    for (const name of ["Search", "Manual Search", "Upload", "Scan Disk"])
      expect(screen.getByRole("button", { name })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Change Profile" }),
    ).toBeEnabled();
    expect(screen.getByRole("button", { name: "Identity fix" })).toBeEnabled();
    expect(screen.queryByLabelText("Actions")).not.toBeInTheDocument();
  },
);

it("allows a group search to select eligible children without a group profile", async () => {
  const user = userEvent.setup();
  const searches = vi.fn();
  server.use(
    http.get("/api/sources/groups/7", () =>
      HttpResponse.json({
        ...movie,
        kind: "show",
        title: "Folder show",
        profile_id: null,
        effective_profile_id: null,
        identity_state: "unmatched",
      }),
    ),
    http.get("/api/sources/items", () =>
      HttpResponse.json({ data: [], total: 0 }),
    ),
    http.post("/api/sources/groups/7/search", () => {
      searches();
      return HttpResponse.json({ job_id: null });
    }),
  );
  openPage("series");
  const search = await screen.findByRole("button", { name: "Search" });
  await waitFor(() => expect(search).toBeEnabled());
  await user.click(search);
  await waitFor(() => expect(searches).toHaveBeenCalledTimes(1));
});

it("deletes only the selected source sidecar and hides embedded track actions", async () => {
  const user = userEvent.setup();
  const deleted: unknown[] = [];
  server.use(
    http.delete("/api/sources/items/7/subtitles", async ({ request }) => {
      deleted.push(Object.fromEntries(await request.formData()));
      return new HttpResponse(null, { status: 204 });
    }),
  );
  openPage("movie");
  const actionButtons = await screen.findAllByLabelText("Actions");
  await user.click(actionButtons[0]);
  expect(
    screen.queryByRole("menuitem", {
      name: /OCR to text|Extract to file|Hide track/,
    }),
  ).not.toBeInTheDocument();
  await user.click(await screen.findByRole("menuitem", { name: "Delete..." }));
  const dialog = await screen.findByRole("dialog", {
    name: "The following subtitles will be deleted",
  });
  await user.click(within(dialog).getByRole("button", { name: "Delete" }));
  await waitFor(() =>
    expect(deleted).toEqual([
      {
        subtitles_path: "/media/movie.en.hi.srt",
        language: "en",
        hi: "true",
        forced: "false",
      },
    ]),
  );
});

it("searches and downloads from the source manual routes", async () => {
  const user = userEvent.setup();
  const searches = vi.fn();
  const downloads: unknown[] = [];
  queryClient.setQueryData(
    [QueryKeys.System, QueryKeys.Jobs],
    [{ job_id: 92, status: "completed" }],
  );
  server.use(
    http.post("/api/sources/items/7/manual/search", () => {
      searches();
      return HttpResponse.json({ job_id: 92 });
    }),
    http.get("/api/system/jobs/result", () =>
      HttpResponse.json({
        result: {
          data: [
            {
              score: 99,
              language: "en",
              hearing_impaired: "False",
              forced: "False",
              provider: "test-provider",
              subtitle: "signed-source-result",
              release_info: ["Source release"],
              matches: [],
              dont_matches: [],
            },
          ],
          providers: [],
        },
      }),
    ),
    http.post("/api/sources/items/7/manual", async ({ request }) => {
      downloads.push(Object.fromEntries(await request.formData()));
      return HttpResponse.json({ job_id: null });
    }),
  );
  openPage("movie");
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Manual Search" })).toBeEnabled(),
  );
  await user.click(screen.getByRole("button", { name: "Manual Search" }));
  const dialog = await screen.findByRole("dialog", {
    name: "Search Subtitles",
  });
  await user.click(within(dialog).getByRole("button", { name: "Search" }));
  await user.click(await within(dialog).findByLabelText("Download"));
  await waitFor(() => expect(downloads).toHaveLength(1));
  expect(downloads[0]).toMatchObject({
    provider: "test-provider",
    subtitle: "signed-source-result",
    hi: "False",
    forced: "False",
  });
  expect(searches).toHaveBeenCalledTimes(1);
});

it("does not start a manual search when the item moved after opening the dialog", async () => {
  const user = userEvent.setup();
  const search = vi.fn();
  openPage("movie");
  const manual = await screen.findByRole("button", { name: "Manual Search" });
  await waitFor(() => expect(manual).toBeEnabled());
  await user.click(manual);
  const dialog = await screen.findByRole("dialog", {
    name: "Search Subtitles",
  });
  server.use(
    http.get("/api/sources/items/7", () =>
      HttpResponse.json({ ...movie, path: "/media/replacement.mkv" }),
    ),
    http.post("/api/sources/items/7/manual/search", () => {
      search();
      return HttpResponse.json({ job_id: null });
    }),
  );
  await user.click(within(dialog).getByRole("button", { name: "Search" }));
  expect(await within(dialog).findByText(/source item moved/)).toBeVisible();
  expect(search).not.toHaveBeenCalled();
});

it("uploads a subtitle to its source item with the selected language flags", async () => {
  const post = vi
    .spyOn(client.axios, "post")
    .mockResolvedValueOnce({ data: { job_id: null } });
  try {
    await sourceDetailApi.upload(
      7,
      new File(["1\n00:00:00,000 --> 00:00:01,000\nTest"], "movie.en.srt"),
      "en",
      true,
      false,
    );
    expect(post).toHaveBeenCalledTimes(1);
    const [path, form, config] = post.mock.calls[0];
    expect(path).toBe("/sources/items/7/subtitles");
    expect(config?.headers).toEqual({ "Content-Type": "multipart/form-data" });
    expect(form).toBeInstanceOf(FormData);
    if (!(form instanceof FormData))
      throw new Error("Expected a multipart upload");
    expect(form.get("file")).toMatchObject({ name: "movie.en.srt" });
    expect(form.get("language")).toBe("en");
    expect(form.get("hi")).toBe("true");
    expect(form.get("forced")).toBe("false");
  } finally {
    post.mockRestore();
  }
});

it("does not upload to a replacement file after the upload dialog opens", async () => {
  const user = userEvent.setup();
  const upload = vi.fn();
  server.use(
    http.get("/api/system/languages", () =>
      HttpResponse.json([{ code2: "en", name: "English", enabled: true }]),
    ),
    http.post("/api/sources/items/7/subtitles", () => {
      upload();
      return HttpResponse.json({ job_id: null });
    }),
  );
  openPage("movie");
  const open = await screen.findByRole("button", { name: "Upload" });
  await waitFor(() => expect(open).toBeEnabled());
  await user.click(open);
  const dialog = await screen.findByRole("dialog", {
    name: "Upload Subtitles",
  });
  const file = new File(["subtitle"], "movie.en.srt");
  await user.upload(within(dialog).getByLabelText("Subtitle file"), file);
  await user.click(within(dialog).getByRole("combobox", { name: "Language" }));
  await user.click(await screen.findByRole("option", { name: "English" }));
  server.use(
    http.get("/api/sources/items/7", () =>
      HttpResponse.json({ ...movie, path: "/media/replacement.mkv" }),
    ),
  );
  await user.click(within(dialog).getByRole("button", { name: "Upload" }));
  expect(await within(dialog).findByText(/source item moved/)).toBeVisible();
  expect(upload).not.toHaveBeenCalled();
});

it("invalidates Sports source queries when a source subtitle action finishes", async () => {
  const user = userEvent.setup();
  const wantedSourceKey = [
    QueryKeys.Sports,
    "wanted",
    { includeSources: true },
  ];
  const historySourceKey = [
    QueryKeys.Sports,
    "history",
    { includeSources: true },
  ];
  const wantedArrKey = [QueryKeys.Sports, "wanted", { includeSources: false }];
  queryClient.setQueryData(wantedSourceKey, []);
  queryClient.setQueryData(historySourceKey, []);
  queryClient.setQueryData(wantedArrKey, []);
  try {
    serveToolEvent();
    server.use(
      http.get("/api/subtitles", () =>
        HttpResponse.json({
          data: {
            audio_tracks: [],
            embedded_subtitles_tracks: [],
            external_subtitles_tracks: [],
          },
        }),
      ),
      http.patch(
        "/api/subtitles",
        () => new HttpResponse(null, { status: 204 }),
      ),
    );
    openPage("sports");
    await user.click(
      await screen.findByRole("button", { name: toolEvent.title }),
    );
    const event = within(
      await screen.findByRole("dialog", { name: toolEvent.title }),
    );
    await user.click(
      await event.findByRole("button", { name: "Subtitle Tools" }),
    );
    const tools = within(
      await screen.findByRole("dialog", { name: "Subtitle Tools" }),
    );
    await user.click(await tools.findByRole("button", { name: "Actions" }));
    await user.hover(
      await screen.findByRole("menuitem", { name: "Cleanup & Style" }),
    );
    await user.click(
      await screen.findByRole("menuitem", { name: "Remove Style Tags" }),
    );

    await waitFor(() =>
      expect(queryClient.getQueryState(wantedSourceKey)?.isInvalidated).toBe(
        true,
      ),
    );
    expect(queryClient.getQueryState(historySourceKey)?.isInvalidated).toBe(
      true,
    );
    expect(queryClient.getQueryState(wantedArrKey)?.isInvalidated).toBe(false);
  } finally {
    queryClient.removeQueries({ queryKey: [QueryKeys.Sports] });
  }
});

it("offers Extract, OCR, and Hide track actions on embedded source tracks", async () => {
  const user = userEvent.setup();
  const patchRequests: unknown[] = [];
  const hideRequests: unknown[] = [];
  server.use(
    http.get("/api/subtitles/embedded-hidden", () =>
      HttpResponse.json({
        data: [
          {
            media_type: "source",
            media_id: 7,
            arr_instance_id: null,
            language: "fr",
            code2: "fr",
            name: "French",
            hi: false,
            forced: false,
            codec: "subrip",
            hidden_at: null,
          },
        ],
      }),
    ),
    http.patch("/api/subtitles", async ({ request }) => {
      const action = new URL(request.url).searchParams.get("action");
      const form = Object.fromEntries(await request.formData());
      patchRequests.push({ action, ...form });
      return HttpResponse.json({ job_id: 77, path: "/media/movie.de.srt" });
    }),
    http.post("/api/subtitles/embedded-hidden", async ({ request }) => {
      hideRequests.push(Object.fromEntries(await request.formData()));
      return HttpResponse.json({
        data: {
          wanted: false,
          covered_by: [],
          hidden: { code2: "de", name: "German", hi: false, forced: false },
          newly_wanted: [],
          still_wanted: [],
          remaining_subtitles: [],
          covering_subtitles: [],
        },
      });
    }),
  );

  openPage("movie");
  const actionButtons = await screen.findAllByLabelText("Actions");
  expect(actionButtons).toHaveLength(2);
  expect(screen.getByText("Video File Subtitle Track")).toBeInTheDocument();
  expect(screen.getByText("PGS")).toBeInTheDocument();
  expect(
    await screen.findByRole("button", { name: /Hidden tracks \(1\)/i }),
  ).toBeInTheDocument();
  await user.click(actionButtons[1]);
  expect(
    await screen.findByRole("menuitem", { name: "OCR to text..." }),
  ).toBeInTheDocument();
  await user.click(
    await screen.findByRole("menuitem", { name: "Extract to file" }),
  );
  await waitFor(() =>
    expect(patchRequests).toEqual([
      {
        action: "extract",
        id: "7",
        type: "source",
        language: "de",
        path: "",
        hi: "False",
        forced: "False",
        codec: "pgs",
      },
    ]),
  );

  await user.click(actionButtons[1]);
  await user.click(
    await screen.findByRole("menuitem", { name: "Hide track..." }),
  );
  const dialog = await screen.findByRole("dialog", {
    name: "Hide this embedded track?",
  });
  await user.click(within(dialog).getByRole("button", { name: "Hide track" }));
  await waitFor(() =>
    expect(hideRequests).toEqual([
      {
        media_type: "source",
        media_id: "7",
        language: "de",
        hi: "False",
        forced: "False",
      },
    ]),
  );
});

it("passes origin=source in PlayOnMenu and shows dash fallbacks for blank league cells", async () => {
  const user = userEvent.setup();
  const requests: string[] = [];
  server.use(
    http.get("/api/system/media-server-links/destinations", () =>
      HttpResponse.json({
        data: [{ instance_id: "emby-1", kind: "emby", display_name: "Emby" }],
      }),
    ),
    http.get("/api/system/media-server-links/candidates", ({ request }) => {
      requests.push(new URL(request.url).search);
      return HttpResponse.json({
        data: [{ instance_id: "emby-1", kind: "emby", display_name: "Emby" }],
      });
    }),
    http.get("/api/system/media-server-links/resolve", ({ request }) => {
      requests.push(new URL(request.url).search);
      return HttpResponse.json({
        instance_id: "emby-1",
        state: "resolved",
        url: "https://emby.example.com/item",
      });
    }),
  );

  openPage("movie");
  const playButton = await screen.findByLabelText(
    /Play on Emby: Folder movie/i,
  );
  await user.pointer({ target: playButton });
  await waitFor(() =>
    expect(requests.some((search) => search.includes("origin=source"))).toBe(
      true,
    ),
  );
  await waitFor(() =>
    expect(playButton).toHaveAttribute("href", "https://emby.example.com/item"),
  );

  const episodeItem = {
    ...movie,
    id: 8,
    kind: "episode",
    title: "Folder episode",
  } as unknown as SourceItem;
  rawRender(
    <AllProviders>
      <SourceMovieActions item={episodeItem} openEditor={vi.fn()} />
    </AllProviders>,
  );
  const episodePlay = await screen.findByLabelText(
    /Play on Emby: Folder episode/i,
  );
  await user.pointer({ target: episodePlay });
  await waitFor(() =>
    expect(
      requests.some(
        (search) =>
          search.includes("media_type=episode") &&
          search.includes("origin=source"),
      ),
    ).toBe(true),
  );
});

it("renders unified season-grouped series detail with header counts, TMDB overview, inline scores, and row actions", async () => {
  const user = userEvent.setup();
  server.use(
    http.get("/api/sources/groups/7", () =>
      HttpResponse.json({
        ...movie,
        id: 7,
        kind: "show",
        title: "The Goldbergs",
        year: "2013",
        tmdb_id: "49009",
        episode_file_count: 2,
        episode_missing_count: 1,
        audio_language: ["English"],
      }),
    ),
    http.get("/api/discover/metadata/shows/49009", () =>
      HttpResponse.json({
        data: {
          item: {
            backdrop_url: "https://image.tmdb.org/t/p/w1280/backdrop.jpg",
            overview:
              "Before there were parenting blogs, there was a simpler time.",
          },
        },
      }),
    ),
    http.get("/api/sources/items", () =>
      HttpResponse.json({
        data: [
          {
            ...movie,
            id: 71,
            kind: "episode",
            group_id: 7,
            title: "Jackie Likes Star Trek",
            season: 5,
            episode: 5,
            path: "/tv/goldbergs/s05e05.mkv",
            audio_language: ["English"],
            subtitles: [
              {
                code2: "en",
                name: "English",
                hi: false,
                forced: false,
                path: "/tv/goldbergs/s05e05.en.srt",
              },
            ],
            missing_subtitles: [
              { code2: "hu", name: "Hungarian", hi: false, forced: false },
            ],
          },
          {
            ...movie,
            id: 72,
            kind: "episode",
            group_id: 7,
            title: "Season Four Opener",
            season: 4,
            episode: 1,
            path: "/tv/goldbergs/s04e01.mkv",
            audio_language: ["English"],
            subtitles: [],
            missing_subtitles: [],
          },
        ],
        total: 2,
      }),
    ),
    http.get("/api/sources/groups/7/history", () =>
      HttpResponse.json({
        data: [
          {
            item_id: 71,
            history_id: 901,
            action: 1,
            language: {
              code2: "en",
              name: "English",
              hi: false,
              forced: false,
            },
            provider: "opensubtitlescom",
            score: "95.5%",
            matches: ["series", "season", "episode"],
            dont_matches: [],
            timestamp_iso: "2026-12-15T10:00:00",
            subtitles_path: "/tv/goldbergs/s05e05.en.srt",
          },
        ],
        total: 1,
      }),
    ),
  );

  openPage("series");

  // Header shows show counts, source name, and TMDB overview
  expect(await screen.findByText("2 files")).toBeVisible();
  expect(screen.getByText("1 missing subtitle")).toBeVisible();
  expect(
    await screen.findByText(/Before there were parenting blogs/),
  ).toBeVisible();

  // Highest season (Season 5) auto-expands with inline scored subtitle + missing pill + actions
  expect(await screen.findByText("Season 5")).toBeVisible();
  expect(screen.getByText("Season 4")).toBeVisible();
  expect(
    await screen.findByRole("button", { name: "Jackie Likes Star Trek" }),
  ).toBeVisible();
  expect(screen.getByText(/95\.5%/)).toBeVisible();
  expect(screen.queryByText("Season Four Opener")).not.toBeInTheDocument();

  // Inline row action icons match Sonarr Series page
  expect(screen.getByLabelText("Manual Search")).toBeEnabled();
  expect(screen.getByLabelText("History")).toBeEnabled();
  expect(screen.getByLabelText("WhisperAI Rule")).toBeEnabled();
  expect(screen.getByLabelText("Transcribe with WhisperAI")).toBeEnabled();

  // Expand All expands Season 4 as well
  await user.click(screen.getByRole("button", { name: "Expand All" }));
  expect(
    await screen.findByRole("button", { name: "Season Four Opener" }),
  ).toBeVisible();
});

it("renders unified Sports league detail with header counts, season GroupTable, inline subtitles, and row actions", async () => {
  const user = userEvent.setup();
  server.use(
    http.get("/api/sources/groups/7", ({ request }) => {
      expect(new URL(request.url).searchParams.get("kind")).toBe("league");
      return HttpResponse.json({
        ...movie,
        id: 7,
        kind: "league",
        title: "NHL",
        event_file_count: 2,
        event_missing_count: 1,
        audio_language: ["English"],
      });
    }),
    http.get("/api/sources/groups/7/items", () =>
      HttpResponse.json({
        data: [
          {
            ...movie,
            id: 81,
            kind: "sports_event",
            group_id: 7,
            title: "San Jose Sharks vs Minnesota Wild",
            season: 2026,
            episode: 449,
            event_date: "2026-03-10",
            part_name: "Full Game",
            path: "/sports/nhl/2026/sharks_vs_wild.mkv",
            audio_language: ["English"],
            subtitles: [
              {
                code2: "en",
                name: "English",
                hi: false,
                forced: false,
                path: "/sports/nhl/2026/sharks_vs_wild.en.srt",
              },
            ],
            missing_subtitles: [
              { code2: "hu", name: "Hungarian", hi: false, forced: false },
            ],
          },
          {
            ...movie,
            id: 82,
            kind: "sports_event",
            group_id: 7,
            title: "Classic Exhibition",
            season: 2025,
            episode: 1,
            event_date: "2025-10-01",
            path: "/sports/nhl/2025/classic.mkv",
            audio_language: ["English"],
            subtitles: [],
            missing_subtitles: [],
          },
        ],
        total: 2,
      }),
    ),
    http.get("/api/sources/groups/7/history", ({ request }) => {
      expect(new URL(request.url).searchParams.get("kind")).toBe("league");
      return HttpResponse.json({
        data: [
          {
            item_id: 81,
            history_id: 951,
            action: 1,
            language: {
              code2: "en",
              name: "English",
              hi: false,
              forced: false,
            },
            provider: "whisperai",
            score: "100%",
            matches: ["title"],
            dont_matches: [],
            timestamp_iso: "2026-12-15T10:30:00",
            subtitles_path: "/sports/nhl/2026/sharks_vs_wild.en.srt",
          },
        ],
        total: 1,
      });
    }),
  );

  openPage("sports");

  // Header shows event file/missing counts
  expect(await screen.findByText("2 files")).toBeVisible();
  expect(screen.getByText("1 missing subtitle")).toBeVisible();

  // Highest season (Season 2026) auto-expands with inline scored subtitle + missing pill + actions
  expect(await screen.findByText("Season 2026")).toBeVisible();
  expect(screen.getByText("Season 2025")).toBeVisible();
  expect(
    await screen.findByRole("button", {
      name: "San Jose Sharks vs Minnesota Wild",
    }),
  ).toBeVisible();
  expect(screen.getByText(/100%/)).toBeVisible();
  expect(screen.queryByText("Classic Exhibition")).not.toBeInTheDocument();

  // Inline row action icons match Sportarr League page
  expect(screen.getByLabelText("Manual Search")).toBeEnabled();
  expect(screen.getByLabelText("History")).toBeEnabled();
  expect(screen.getByLabelText("WhisperAI Rule")).toBeEnabled();
  expect(screen.getByLabelText("Transcribe with WhisperAI")).toBeEnabled();

  // Expand All expands Season 2025 as well
  await user.click(screen.getByRole("button", { name: "Expand All" }));
  expect(
    await screen.findByRole("button", { name: "Classic Exhibition" }),
  ).toBeVisible();
});

it("offers full missing-subtitle alternatives on source movie rows", async () => {
  const user = userEvent.setup();
  openPage("movie");

  const trigger = await screen.findByRole("button", {
    name: "Missing Subtitle Actions",
  });
  await user.click(trigger);

  expect(await screen.findByRole("menuitem", { name: "Search" })).toBeEnabled();
  expect(
    screen.getByRole("menuitem", { name: "Manual Search..." }),
  ).toBeEnabled();
  expect(screen.getByRole("menuitem", { name: "Translate..." })).toBeEnabled();
  expect(
    screen.getByRole("menuitem", { name: "Transcribe with WhisperAI..." }),
  ).toBeEnabled();
  expect(screen.getByRole("menuitem", { name: "Upload..." })).toBeEnabled();
  expect(
    screen.queryByRole("menuitem", { name: "Delete..." }),
  ).not.toBeInTheDocument();
});

it("shows a translated subtitle's recorded score on source series episode rows", async () => {
  server.use(
    http.get("/api/sources/groups/7", () =>
      HttpResponse.json({
        ...movie,
        id: 7,
        kind: "show",
        title: "The Goldbergs",
        year: "2013",
        tmdb_id: "49009",
        episode_file_count: 1,
        episode_missing_count: 0,
        audio_language: ["English"],
      }),
    ),
    http.get("/api/discover/metadata/shows/49009", () =>
      HttpResponse.json({
        data: { item: { backdrop_url: null, overview: null } },
      }),
    ),
    http.get("/api/sources/items", () =>
      HttpResponse.json({
        data: [
          {
            ...movie,
            id: 71,
            kind: "episode",
            group_id: 7,
            title: "Jackie Likes Star Trek",
            season: 5,
            episode: 5,
            path: "/tv/goldbergs/s05e05.mkv",
            audio_language: ["English"],
            subtitles: [
              {
                code2: "cs",
                name: "Czech",
                hi: false,
                forced: false,
                path: "/tv/goldbergs/s05e05.cs.srt",
              },
            ],
            missing_subtitles: [],
          },
        ],
        total: 1,
      }),
    ),
    http.get("/api/sources/groups/7/history", () =>
      HttpResponse.json({
        data: [
          {
            item_id: 71,
            history_id: 902,
            action: 6,
            language: {
              code2: "cs",
              name: "Czech",
              hi: false,
              forced: false,
            },
            provider: null,
            score: "70.0%",
            matches: [],
            dont_matches: [],
            timestamp_iso: "2026-12-15T10:05:00",
            subtitles_path: "/tv/goldbergs/s05e05.cs.srt",
          },
        ],
        total: 1,
      }),
    ),
  );

  openPage("series");
  expect(
    await screen.findByRole("button", { name: "Jackie Likes Star Trek" }),
  ).toBeVisible();
  expect(screen.getByText(/70%/)).toBeVisible();
});

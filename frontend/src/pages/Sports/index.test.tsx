/* eslint-disable camelcase */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import {
  sportarr,
  sportarrSibling,
  sportsProfile,
} from "@/pages/Settings/Connections/__tests__/fixtures";
import Sports from "@/pages/Sports";
import { act, customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import { openSelect } from "@/tests/select";

describe("sports library", () => {
  beforeEach(() => {
    // Every sports surface is gated on the master toggle now.
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({ general: { use_sportarr: true } }),
      ),
    );
  });
  it("shows colliding Arr and source leagues and sends the selected source key", async () => {
    const user = userEvent.setup();
    let selected: string[] = [];
    const availability = { browsable: true, searchable: true, retained: false };
    const rows = [
      {
        id: 51,
        title: "Arr race league",
        origin: "arr",
        arr_instance_id: 42,
        eventCount: 1,
        eventFileCount: 1,
        tags: [],
        audio_language: [],
      },
      {
        id: 51,
        title: "Local race league",
        origin: "source",
        source_key: "source:8",
        source_name: "Local races",
        eventCount: 1,
        eventFileCount: 1,
        tags: [],
        audio_language: [],
      },
    ];
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([sportarr]),
      ),
      http.get("/api/system/media-sources", () =>
        HttpResponse.json({
          data: [
            {
              id: 8,
              name: "Local races",
              kind: "folder",
              enabled: true,
              libraries: [{ id: 9, enabled: true, content_kind: "sports" }],
            },
          ],
          availability: {
            movie: availability,
            series: availability,
            sports: availability,
          },
        }),
      ),
      http.get("/api/sports/leagues", ({ request }) => {
        const params = new URL(request.url).searchParams;
        expect(params.get("sources")).toBe("1");
        selected = params.getAll("source_key[]");
        const data = selected.length
          ? rows.filter((row) => row.origin === "source")
          : rows;
        return HttpResponse.json({ data, total: data.length });
      }),
    );
    customRender(<Sports />);
    expect(
      await screen.findByRole(
        "link",
        { name: "Arr race league" },
        { timeout: 8000 },
      ),
    ).toHaveAttribute("href", "/sports/51?instance=42");
    expect(
      screen.getByRole("link", { name: "Local race league" }),
    ).toHaveAttribute("href", "/sports/source/51");
    const source = screen.getByRole("row", { name: /Local race league/ });
    expect(within(source).getByText("Local races")).toBeVisible();
    expect(within(source).queryByRole("checkbox")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Toggle filters" }));
    const listbox = await openSelect(user, "Filter by source...");
    await user.click(
      within(listbox).getByRole("option", { name: "Local races" }),
    );
    await waitFor(() => expect(selected).toEqual(["source:8"]));
    expect(screen.queryByRole("link", { name: "Arr race league" })).toBeNull();
  });
  it.each([
    ["include", "Hungarian league", "English league"],
    ["exclude", "English league", "Hungarian league"],
  ])("uses standalone audio to %s leagues", async (filter, kept, omitted) => {
    const user = userEvent.setup();
    const unavailable = {
      browsable: false,
      searchable: false,
      retained: false,
    };
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({ general: { use_sportarr: false } }),
      ),
      http.get("/api/system/arr-instances", () => HttpResponse.json([])),
      http.get("/api/system/media-sources", () =>
        HttpResponse.json({
          data: [
            {
              id: 8,
              name: "Folder leagues",
              kind: "folder",
              enabled: true,
              libraries: [{ id: 9, enabled: true, content_kind: "sports" }],
            },
          ],
          availability: {
            movie: unavailable,
            series: unavailable,
            sports: { ...unavailable, browsable: true, searchable: true },
          },
        }),
      ),
      http.get("/api/system/languages/audio", ({ request }) => {
        const includesSources =
          new URL(request.url).searchParams.get("sources") === "1";
        return HttpResponse.json([
          { code2: "en", name: "English" },
          ...(includesSources ? [{ code2: "hu", name: "Hungarian" }] : []),
        ]);
      }),
      http.get("/api/sports/leagues", () => {
        const data = ["Hungarian", "English"].map((language, index) => ({
          id: index + 51,
          title: language + " league",
          origin: "source",
          source_key: "source:8",
          source_name: "Folder leagues",
          eventCount: 1,
          eventFileCount: 1,
          tags: [],
          audio_language: [language],
        }));
        return HttpResponse.json({ data, total: data.length });
      }),
    );
    customRender(<Sports />);
    await waitFor(() => {
      expect(screen.getByRole("link", { name: kept })).toBeVisible();
      expect(screen.getByRole("link", { name: omitted })).toBeVisible();
    });
    await user.click(screen.getByRole("button", { name: "Toggle filters" }));
    const listbox = await openSelect(user, `Select languages to ${filter}...`);
    await user.click(
      await within(listbox).findByRole("option", { name: "Hungarian" }),
    );
    await waitFor(() => {
      expect(screen.getByRole("link", { name: kept })).toBeVisible();
      expect(screen.queryByRole("link", { name: omitted })).toBeNull();
    });
  });

  it("renders leagues in the shared table with owner, sport and event counts", async () => {
    const user = userEvent.setup();
    let assigned: unknown;
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([sportarr, sportarrSibling]),
      ),
      http.get("/api/system/languages/profiles", () =>
        HttpResponse.json([sportsProfile]),
      ),
      http.get("/api/sports/leagues", () =>
        HttpResponse.json({
          data: [
            {
              id: 51,
              arr_instance_id: 42,
              sportarrLeagueId: 7,
              title: "Premier League",
              sport: "Football",
              monitored: true,
              tags: [],
              audio_language: [],
              poster: "https://images.example/poster.jpg",
              eventCount: 4,
              eventFileCount: 4,
              profileId: null,
            },
          ],
          total: 1,
        }),
      ),
      http.patch("/api/sports/leagues/51", async ({ request }) => {
        assigned = await request.json();
        return new HttpResponse(null, { status: 204 });
      }),
    );
    customRender(<Sports />);

    // The row links to the league by local id, exactly as Series links to a show.
    // Three queries have to settle before a row exists: the instance list, the
    // settings that carry the master toggle, and only then the leagues page.
    // That chain outruns findBy's 1s default when the whole suite is running.
    expect(
      await screen.findByRole(
        "link",
        { name: "Premier League" },
        { timeout: 8000 },
      ),
    ).toHaveAttribute("href", "/sports/51?instance=42");

    // Same table furniture Series and Movies get, which the old poster grid had none of.
    expect(screen.getByRole("table")).toBeInTheDocument();
    for (const header of [
      "Name",
      "Sport",
      "Audio",
      "Languages Profile",
      "Events",
    ]) {
      expect(
        screen.getByRole("columnheader", { name: header }),
      ).toBeInTheDocument();
    }
    expect(screen.getByText("Football")).toBeInTheDocument();
    // A count, not a ratio. Files can never be fewer than events (every row in
    // the sports events table is a playable file), so the only real divergence
    // is a multipart event, which the dedicated test below covers.
    expect(screen.getByText("4")).toBeInTheDocument();
    expect(
      within(screen.getByRole("table")).getByText("Main Sportarr"),
    ).toBeInTheDocument();

    // Row selection drives the batch profile toolbar, as on the other two pages.
    await user.click(
      screen.getByRole("checkbox", { name: "Select Premier League" }),
    );
    expect(
      await screen.findByRole("button", { name: /change profile/i }),
    ).toBeInTheDocument();
    expect(assigned).toBeUndefined();
  });

  it("offers the same batch toolbar the other two libraries carry", async () => {
    const user = userEvent.setup();
    let batched: unknown;
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([sportarr]),
      ),
      http.get("/api/sports/leagues", () =>
        HttpResponse.json({
          data: [
            {
              id: 51,
              arr_instance_id: 42,
              sportarrLeagueId: 7,
              title: "Premier League",
              sport: "Football",
              monitored: true,
              tags: [],
              audio_language: [],
              eventCount: 4,
              eventFileCount: 3,
              profileId: 5,
            },
          ],
          total: 1,
        }),
      ),
      http.post("/api/subtitles/batch", async ({ request }) => {
        batched = await request.json();
        return HttpResponse.json({ queued: 1, skipped: 0, errors: [] });
      }),
    );
    customRender(<Sports />);

    await user.click(
      await screen.findByRole(
        "checkbox",
        { name: "Select Premier League" },
        { timeout: 8000 },
      ),
    );
    // Selecting rows used to offer only Change Profile: the batch endpoint
    // dropped anything that was not an episode, a movie or a series, so none
    // of these buttons had a backend to talk to.
    for (const label of [
      "Sync Subtitles",
      "Subtitle Tools",
      "Translate",
      "Combine",
      "More",
    ]) {
      expect(
        await screen.findByRole("button", { name: label }),
      ).toBeInTheDocument();
    }

    await user.click(screen.getByRole("button", { name: "More" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Scan Disk" }),
    );
    await user.click(
      await screen.findByRole("button", { name: /Apply to 1 Item/ }),
    );

    await waitFor(() => expect(batched).toBeDefined());
    // A league batches as one item, the way a series does; the backend expands
    // it into its events. The owner travels with it because a sports path
    // mapping is always per instance.
    expect(batched).toEqual({
      items: [
        { type: "sportsLeague", sportsLeagueId: 51, arr_instance_id: 42 },
      ],
      action: "scan-disk",
      options: undefined,
    });
  });

  it("does not present event and file counts as a completion ratio", async () => {
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([sportarr]),
      ),
      http.get("/api/sports/leagues", () =>
        HttpResponse.json({
          data: [
            {
              id: 51,
              arr_instance_id: 42,
              sportarrLeagueId: 7,
              title: "Premier League",
              sport: "Football",
              monitored: true,
              tags: [],
              audio_language: [],
              // One two-part event: one distinct upstream event, two playable
              // files. As a ratio this is 2/1, a bar past 100% that also
              // colours a complete league yellow.
              eventCount: 1,
              eventFileCount: 2,
              missingLanguageCount: 0,
              profileId: 5,
            },
          ],
          total: 1,
        }),
      ),
    );
    customRender(<Sports />);

    expect(
      await screen.findByText("1 (2 files)", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(screen.queryByText("2/1")).toBeNull();
  });

  it("shows the missing-language count per league and nothing for a covered league", async () => {
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([sportarr]),
      ),
      http.get("/api/sports/leagues", () =>
        HttpResponse.json({
          data: [
            {
              id: 51,
              arr_instance_id: 42,
              sportarrLeagueId: 7,
              title: "Partial League",
              sport: "Football",
              monitored: true,
              tags: [],
              audio_language: [],
              eventCount: 1,
              eventFileCount: 1,
              missingLanguageCount: 2,
              profileId: null,
            },
            {
              id: 52,
              arr_instance_id: 42,
              sportarrLeagueId: 8,
              title: "Complete League",
              sport: "Football",
              monitored: true,
              tags: [],
              audio_language: [],
              eventCount: 1,
              eventFileCount: 1,
              missingLanguageCount: 0,
              profileId: null,
            },
          ],
          total: 2,
        }),
      ),
    );
    customRender(<Sports />);
    const rowFor = (label: string): HTMLElement => {
      const link = screen.getByRole("link", { name: label });
      // eslint-disable-next-line testing-library/no-node-access
      const row = link.closest("tr");
      if (!row) throw new Error(`No row for ${label}`);
      return row;
    };
    await screen.findByRole(
      "link",
      { name: "Partial League" },
      { timeout: 8000 },
    );
    await screen.findByRole(
      "link",
      { name: "Complete League" },
      { timeout: 8000 },
    );
    // The aggregate count is rendered next to the events count and hidden
    // while the league has no event still wanting a language.
    expect(within(rowFor("Partial League")).getByText("2")).toBeInTheDocument();
    expect(within(rowFor("Complete League")).queryByText("2")).toBeNull();
  });

  it("does not request the library with no enabled Sportarr", async () => {
    let requests = 0;
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([{ ...sportarr, enabled: false }]),
      ),
      http.get("/api/sports/leagues", () => {
        requests++;
        return HttpResponse.json({ data: [], total: 0 });
      }),
    );
    customRender(<Sports />);
    expect(
      await screen.findByText(
        "Enable a Sportarr instance in Connections to view sports.",
      ),
    ).toBeInTheDocument();
    expect(requests).toBe(0);
  });
  it("filters leagues by any selected Sportarr tag", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([sportarr]),
      ),
      http.get("/api/sports/leagues", () =>
        HttpResponse.json({
          data: [
            {
              id: 51,
              arr_instance_id: 42,
              sportarrLeagueId: 7,
              title: "Premier League",
              sport: "Football",
              monitored: true,
              tags: ["Football"],
              audio_language: [],
              eventCount: 4,
              eventFileCount: 4,
              profileId: null,
            },
            {
              id: 52,
              arr_instance_id: 42,
              sportarrLeagueId: 8,
              title: "Basketball League",
              sport: "Basketball",
              monitored: true,
              tags: ["Basketball"],
              audio_language: [],
              eventCount: 2,
              eventFileCount: 2,
              profileId: null,
            },
          ],
          total: 2,
        }),
      ),
    );
    customRender(<Sports />);
    await screen.findByRole(
      "link",
      { name: "Basketball League" },
      { timeout: 8000 },
    );

    await user.click(screen.getByRole("button", { name: "Toggle filters" }));
    const listbox = await openSelect(user, "Filter by tags...");
    await user.click(
      within(listbox).getByRole("option", { name: "Football", hidden: true }),
    );

    expect(
      screen.getByRole("link", { name: "Premier League" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Basketball League" }),
    ).toBeNull();
  });
  it("keeps the league tags filter visible when no tags are available", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([sportarr]),
      ),
      http.get("/api/sports/leagues", () =>
        HttpResponse.json({ data: [], total: 0 }),
      ),
    );
    customRender(<Sports />);
    await screen.findByRole("table", undefined, { timeout: 8000 });

    await user.click(screen.getByRole("button", { name: "Toggle filters" }));

    expect(
      screen.getByPlaceholderText("No tags available"),
    ).toBeInTheDocument();
  });
  it("drops a disabled owner's cached leagues while another owner stays enabled", async () => {
    let enabled = true;
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([{ ...sportarr, enabled }, sportarrSibling]),
      ),
      http.get("/api/sports/leagues", () =>
        HttpResponse.json({
          data: enabled
            ? [
                {
                  id: 51,
                  arr_instance_id: 42,
                  sportarrLeagueId: 7,
                  title: "Disabled owner league",
                  sport: "Football",
                  eventCount: 0,
                  eventFileCount: 0,
                  profileId: null,
                },
              ]
            : [],
          total: enabled ? 1 : 0,
        }),
      ),
    );
    customRender(<Sports />);
    expect(
      await screen.findByRole("link", { name: "Disabled owner league" }),
    ).toBeInTheDocument();
    enabled = false;
    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: [QueryKeys.ArrInstances],
      });
    });
    await waitFor(() =>
      expect(
        screen.queryByRole("link", { name: "Disabled owner league" }),
      ).toBeNull(),
    );
  });
  // The first filter keystroke switches the leagues query to fetch every row,
  // and until that answers the query client hands back the page it had as
  // placeholder data. A count taken over that page said "1 of 60" for a
  // search that matches two, and the status region read it out.
  it("does not count a filter over the page standing in for the library", async () => {
    let release: () => void = () => undefined;
    const fullList = new Promise<void>((resolve) => {
      release = resolve;
    });
    const leagues = Array.from({ length: 60 }, (_, index) => ({
      id: 100 + index,
      arr_instance_id: 42,
      sportarrLeagueId: index,
      title:
        index === 3
          ? "Northern Cup"
          : index === 55
            ? "Southern Cup"
            : `League ${index}`,
      sport: "Football",
      monitored: true,
      tags: [],
      audio_language: [],
      eventCount: 1,
      eventFileCount: 1,
      profileId: null,
    }));
    server.use(
      http.get("/api/system/arr-instances", () =>
        HttpResponse.json([sportarr]),
      ),
      http.get("/api/sports/leagues", async ({ request }) => {
        const url = new URL(request.url);
        const length = Number(url.searchParams.get("length"));
        if (length < 0) {
          await fullList;
          return HttpResponse.json({ data: leagues, total: leagues.length });
        }
        const start = Number(url.searchParams.get("start"));
        return HttpResponse.json({
          data: leagues.slice(start, start + length),
          total: leagues.length,
        });
      }),
    );
    const user = userEvent.setup();
    customRender(<Sports />);
    await screen.findByRole(
      "link",
      { name: "Northern Cup" },
      { timeout: 8000 },
    );
    expect(await screen.findAllByText("60 leagues")).not.toHaveLength(0);

    await user.type(screen.getByPlaceholderText("Search by title..."), "cup");
    // One cup is on the page standing in for the library; the other is not.
    expect(screen.queryAllByText(/ of 60 leagues$/)).toHaveLength(0);
    // The label falls back to the total while the placeholder page stands
    // in, the same words it has shown since the first load, so the band
    // keeps its width and invents no number.
    expect(
      screen.getByText("60 leagues", {
        ignore: "script, style, [role=status]",
      }),
    ).toBeVisible();

    await act(async () => {
      release();
    });
    expect(await screen.findAllByText("2 of 60 leagues")).not.toHaveLength(0);
    expect(screen.queryAllByText("1 of 60 leagues")).toHaveLength(0);
  });
  it.each(["include", "exclude"] as const)(
    "filters owned league audio by %s after catalogue load and update",
    async (mode) => {
      let release: () => void = () => undefined;
      const loaded = new Promise<void>((resolve) => {
        release = resolve;
      });
      let catalogue = [
        { code2: "en", name: "English" },
        { code2: "fr", name: "French" },
      ];
      server.use(
        http.get("/api/system/arr-instances", () =>
          HttpResponse.json([sportarr, sportarrSibling]),
        ),
        http.get("/api/system/languages/audio", async () => {
          await loaded;
          return HttpResponse.json(catalogue);
        }),
        http.get("/api/sports/leagues", () =>
          HttpResponse.json({
            data: [
              {
                id: 51,
                arr_instance_id: 42,
                sportarrLeagueId: 7,
                title: "English League",
                monitored: true,
                tags: [],
                audio_language: ["English", "Klingon"],
                eventCount: 2,
                eventFileCount: 2,
                profileId: null,
              },
              {
                id: 52,
                arr_instance_id: 43,
                sportarrLeagueId: 7,
                title: "French League",
                monitored: true,
                tags: [],
                audio_language: ["French"],
                eventCount: 1,
                eventFileCount: 1,
                profileId: null,
              },
            ],
            total: 2,
          }),
        ),
      );
      customRender(<Sports />);
      await screen.findByRole("link", { name: "English League" });
      expect(screen.getByText("Klingon")).toBeInTheDocument();
      await act(async () => {
        release();
      });
      const actor = userEvent.setup();
      await actor.click(screen.getByRole("button", { name: "Toggle filters" }));
      const choose = async (name: string) => {
        const input = await screen.findByPlaceholderText(
          `Select languages to ${mode}...`,
        );
        await actor.click(input);
        if (input.getAttribute("aria-expanded") !== "true")
          await actor.keyboard("{ArrowDown}");
        const listboxes = await screen.findAllByRole("listbox", {
          hidden: true,
        });
        const listbox = listboxes.find(
          (element) => element.id === input.getAttribute("aria-controls"),
        );
        if (!listbox) throw new Error("Audio filter listbox did not open");
        await actor.click(
          within(listbox).getByRole("option", { name, hidden: true }),
        );
        await actor.keyboard("{Escape}");
        const retained =
          mode === "include" ? "English League" : "French League";
        const removed = mode === "include" ? "French League" : "English League";
        await waitFor(() =>
          expect(screen.queryByRole("link", { name: removed })).toBeNull(),
        );
        expect(
          screen.getByRole("link", { name: retained }),
        ).toBeInTheDocument();
      };
      await choose("English");
      await actor.click(screen.getByRole("button", { name: "Clear all" }));
      catalogue = [...catalogue, { code2: "kl", name: "Klingon" }];
      await act(async () => {
        await queryClient.invalidateQueries({
          queryKey: [QueryKeys.System, QueryKeys.Languages, "audio"],
        });
      });
      await choose("Klingon");
    },
  );
});

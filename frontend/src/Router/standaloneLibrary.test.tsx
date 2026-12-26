/* eslint-disable camelcase -- API field names. */
import { MemoryRouter, useRoutes as useRouterRoutes } from "react-router";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import { makeInstance } from "@/pages/Settings/Connections/__tests__/fixtures";
import { AllProviders } from "@/providers";
import { rawRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import { openSelect } from "@/tests/select";
import { useRoutes } from ".";

function LibraryRoutes() {
  return useRouterRoutes(useRoutes()[0].children ?? []);
}

function renderLibrary(path: string) {
  return rawRender(
    <AllProviders>
      <MemoryRouter initialEntries={[path]}>
        <LibraryRoutes />
      </MemoryRouter>
    </AllProviders>,
  );
}

const unavailable = { browsable: false, searchable: false, retained: false };
const id = 42;
const sourceId = 8;
const libraryId = 11;

describe.each([
  ["series", "sonarr", "series", "groups", QueryKeys.Series],
  ["movies", "radarr", "movie", "items", QueryKeys.Movies],
] as const)(
  "mixed %s library",
  (kind, arrKind, contentKind, detailKind, key) => {
    function setup({
      arr = true,
      attention = true,
      visible = true,
      enabled = true,
      episodeProfileOnly = false,
    } = {}) {
      const folder = {
        ...unavailable,
        browsable: visible,
        searchable: enabled,
      };
      const arrRow = {
        id,
        arr_instance_id: 5,
        ...(kind === "series" ? { sonarrSeriesId: 777 } : { radarrId: 777 }),
        title: "Arr title",
        profileId: 7,
        audio_language: [],
        missing_subtitles: [],
        episodeFileCount: 2,
        episodeMissingCount: 1,
      };
      const sourceRow = {
        ...arrRow,
        ...(kind === "series" ? { sonarrSeriesId: null } : { radarrId: null }),
        origin: "source",
        source_key: `source:${sourceId}`,
        arr_instance_id: null,
        source_id: sourceId,
        library_id: libraryId,
        source_name: "Archive",
        profileId: episodeProfileOnly ? null : arrRow.profileId,
        identity_state: attention ? "unmatched" : "identified",
        shadowed_by: null,
        needs_attention: attention,
        title: "Archive title",
        path: kind === "movies" ? "/media/archive.mkv" : null,
      };
      const list = vi.fn();
      const saveArr = vi.fn();
      const saveSource = vi.fn();
      const batchArr = vi.fn();
      const searchSource = vi.fn();
      const scanSource = vi.fn();
      server.use(
        http.get("/api/system/settings", () =>
          HttpResponse.json({
            general: { [`use_${arrKind}`]: arr },
            media_sources: { visible },
          }),
        ),
        http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
        http.get("/api/badges", () => HttpResponse.json({})),
        http.get("/api/system/languages/audio", () => HttpResponse.json([])),
        http.get("/api/system/languages/profiles", () => HttpResponse.json([])),
        http.get("/api/subtitles/upgradable", () =>
          HttpResponse.json({ series: [], movies: [], sports: [] }),
        ),
        http.get("/api/system/arr-instances", () =>
          HttpResponse.json(
            arr ? [makeInstance({ kind: arrKind, id: 5, name: "Main" })] : [],
          ),
        ),
        http.get("/api/system/media-sources", () =>
          HttpResponse.json({
            data: visible
              ? [
                  {
                    id: sourceId,
                    name: "Archive",
                    kind: "folder",
                    enabled,
                    libraries: [
                      { id: libraryId, enabled, content_kind: contentKind },
                    ],
                  },
                ]
              : [],
            availability: {
              ...{
                series: unavailable,
                movie: unavailable,
                sports: unavailable,
              },
              [contentKind]: folder,
            },
          }),
        ),
        http.get(`/api/${kind}`, ({ request }) => {
          const params = new URL(request.url).searchParams;
          list(
            params.get("sources"),
            params.getAll("source_key[]"),
            params.get("needs_attention"),
          );
          const keys = params.getAll("source_key[]");
          const onlyAttention = params.get("needs_attention") === "1";
          const data = [
            ...(!onlyAttention && (!keys.length || keys.includes("arr:5"))
              ? [arrRow]
              : []),
            ...(visible &&
            params.get("sources") === "1" &&
            (!onlyAttention || attention) &&
            (!keys.length || keys.includes(`source:${sourceId}`))
              ? [sourceRow]
              : []),
          ];
          return HttpResponse.json({ data, total: data.length });
        }),
        http.post(`/api/${kind}`, async ({ request }) => {
          const contentType = request.headers.get("content-type") ?? "";
          if (contentType.includes("application/json")) {
            const body = (await request.json()) as {
              id?: number[];
              profileid?: Array<number | null>;
            };
            saveArr(body.id ?? [], body.profileid ?? []);
          } else {
            const form = await request.formData();
            saveArr(form.getAll("id"), form.getAll("profileid"));
          }
          return new HttpResponse(null, { status: 204 });
        }),
        http.patch(`/api/sources/${detailKind}/${id}`, async ({ request }) => {
          saveSource(await request.json());
          return HttpResponse.json({ id });
        }),
        http.post("/api/subtitles/batch", async ({ request }) => {
          batchArr(await request.json());
          return HttpResponse.json({ queued: 1, skipped: 0, errors: [] });
        }),
        http.post(`/api/sources/${detailKind}/${id}/search`, () => {
          searchSource();
          return HttpResponse.json({ job_id: null }, { status: 202 });
        }),
        http.post(
          `/api/system/media-sources/${sourceId}/libraries/${libraryId}/scan`,
          () => {
            scanSource();
            return HttpResponse.json({ job_id: null }, { status: 202 });
          },
        ),
      );
      return { list, saveArr, saveSource, batchArr, searchSource, scanSource };
    }

    it("shows distinct links, leaves the numeric detail cache Arr-owned, and scopes mass profile writes", async () => {
      const { list, saveArr, saveSource } = setup();
      const user = userEvent.setup();
      renderLibrary(`/${kind}`);
      expect(
        await screen.findByRole("link", { name: "Archive title" }),
      ).toHaveAttribute("href", `/${kind}/source/${id}`);
      expect(screen.getByRole("link", { name: "Arr title" })).toHaveAttribute(
        "href",
        `/${kind}/${id}`,
      );
      expect(
        screen.getByRole("columnheader", { name: "Source" }),
      ).toBeInTheDocument();
      expect(
        within(screen.getByRole("table")).getByText("Archive", { exact: true }),
      ).toBeInTheDocument();
      expect(list).toHaveBeenCalledWith("1", [], null);
      expect(queryClient.getQueryData([key, id])).toEqual(
        expect.objectContaining({ title: "Arr title" }),
      );
      expect(
        queryClient.getQueryData([key, "library-row", `source:${id}`]),
      ).toEqual(expect.objectContaining({ title: "Archive title" }));
      await user.click(
        screen.getByRole("checkbox", { name: "Select Archive title" }),
      );
      expect(
        screen.getByRole("checkbox", { name: "Select Arr title" }),
      ).not.toBeChecked();
      expect(
        screen.queryByRole("button", { name: "Sync Subtitles" }),
      ).not.toBeInTheDocument();
      await user.click(
        screen.getByRole("checkbox", { name: "Select Arr title" }),
      );
      expect(
        screen.getByRole("checkbox", { name: "Select Archive title" }),
      ).toBeChecked();
      await user.click(screen.getByRole("button", { name: "Change Profile" }));
      await user.click(
        await screen.findByRole("button", { name: "Clear Profile" }),
      );
      await user.click(await screen.findByRole("button", { name: "Save" }));
      await waitFor(() => expect(saveArr).toHaveBeenCalledWith([id], [null]));
      await waitFor(() =>
        expect(saveSource).toHaveBeenCalledWith({ profile_id: null }),
      );
    });

    it("passes the source and attention filters, and clears both together", async () => {
      const { list } = setup();
      const user = userEvent.setup();
      renderLibrary(`/${kind}`);
      await waitFor(() => {
        expect(
          screen.getByRole("link", { name: "Archive title" }),
        ).toBeVisible();
        expect(screen.getByRole("link", { name: "Arr title" })).toBeVisible();
        expect(list).toHaveBeenLastCalledWith("1", [], null);
      });
      await user.click(screen.getByRole("button", { name: "Toggle filters" }));
      const ownerFilter = await openSelect(user, "Filter by source...");
      await user.click(
        await within(ownerFilter).findByRole("option", { name: "Archive" }),
      );
      await waitFor(() =>
        expect(list).toHaveBeenLastCalledWith(
          "1",
          [`source:${sourceId}`],
          null,
        ),
      );
      expect(
        await screen.findByRole("link", { name: "Archive title" }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("link", { name: "Arr title" }),
      ).not.toBeInTheDocument();
      await user.click(
        screen.getByRole("checkbox", { name: "Needs attention" }),
      );
      await waitFor(() =>
        expect(list).toHaveBeenLastCalledWith("1", [`source:${sourceId}`], "1"),
      );
      await user.click(screen.getByText("Clear all"));
      expect(
        await screen.findByRole("link", { name: "Arr title" }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("checkbox", { name: "Needs attention" }),
      ).not.toBeChecked();
    });

    if (kind === "series") {
      it("includes a show with episode-level missing subtitles in the Missing filter", async () => {
        setup({ episodeProfileOnly: true });
        const user = userEvent.setup();
        renderLibrary("/series");
        await screen.findByRole("link", { name: "Archive title" });
        await user.click(
          screen.getByRole("button", { name: "Toggle filters" }),
        );
        const subtitles = screen.getByRole("combobox", { name: "Subtitles" });
        await user.click(subtitles);
        await user.click(
          screen.getByRole("option", { name: "Missing some", hidden: true }),
        );
        expect(subtitles).toHaveValue("Missing some");
        expect(
          screen.getByRole("link", { name: "Archive title" }),
        ).toBeVisible();
      });
    }

    it("searches and scans mixed selections through their respective owners", async () => {
      const { batchArr, searchSource, scanSource } = setup({
        attention: false,
      });
      const user = userEvent.setup();
      renderLibrary(`/${kind}`);
      await waitFor(() => {
        expect(
          screen.getByRole("checkbox", { name: "Select Arr title" }),
        ).toBeEnabled();
        expect(
          screen.getByRole("checkbox", { name: "Select Archive title" }),
        ).toBeEnabled();
      });
      await user.click(
        screen.getByRole("checkbox", { name: "Select Archive title" }),
      );
      await user.click(
        screen.getByRole("checkbox", { name: "Select Arr title" }),
      );
      const arrItem = {
        type: contentKind,
        arr_instance_id: 5,
        [kind === "series" ? "sonarrSeriesId" : "radarrId"]: 777,
      };
      await user.click(screen.getByRole("button", { name: "Search Missing" }));
      await waitFor(() => {
        expect(batchArr).toHaveBeenNthCalledWith(1, {
          action: "search-missing",
          items: [arrItem],
        });
        expect(searchSource).toHaveBeenCalledOnce();
        expect(screen.getByRole("button", { name: "Scan Disk" })).toBeEnabled();
      });
      await user.click(screen.getByRole("button", { name: "Scan Disk" }));
      await waitFor(() => {
        expect(batchArr).toHaveBeenNthCalledWith(2, {
          action: "scan-disk",
          items: [arrItem],
        });
        expect(scanSource).toHaveBeenCalledOnce();
      });
    });

    it("applies a selected subtitle tool only to its physical source item", async () => {
      const { batchArr } = setup({ attention: false });
      const user = userEvent.setup();
      const itemId = kind === "series" ? 71 : id;
      const itemKind = kind === "series" ? "episode" : "movie";
      const item = {
        id: itemId,
        kind: itemKind,
        source_id: sourceId,
        library_id: libraryId,
        group_id: kind === "series" ? id : null,
        title: "Archive video",
        path: "/media/archive.mkv",
        subtitles: [
          ["en", "/media/archive.en.srt", null],
          ["de", "/media/archive.de.srt", null],
        ],
        missing_subtitles: [],
        arr_shadow: false,
        server_missing: false,
      };
      const tools = vi.fn();
      const episodes = vi.fn();
      const readItem = vi.fn();
      server.use(
        http.get(`/api/sources/groups/${id}`, () =>
          HttpResponse.json({
            id,
            source_id: sourceId,
            library_id: libraryId,
            kind: "show",
          }),
        ),
        http.get("/api/sources/items", ({ request }) => {
          const params = new URL(request.url).searchParams;
          episodes(params.get("group_id"), params.get("kind"));
          return HttpResponse.json({ data: [item], total: 1 });
        }),
        http.get(`/api/sources/items/${itemId}`, ({ request }) => {
          readItem(new URL(request.url).searchParams.get("kind"));
          return HttpResponse.json(item);
        }),
        http.patch("/api/subtitles", async ({ request }) => {
          const form = await request.formData();
          tools(
            new URL(request.url).searchParams.get("action"),
            Object.fromEntries(form),
          );
          return HttpResponse.json({ job_id: null }, { status: 202 });
        }),
      );
      renderLibrary(`/${kind}`);
      // The Arr instance response can replace the row checkboxes during load.
      await waitFor(() => {
        expect(
          within(screen.getByRole("row", { name: /Arr title/ })).getByText(
            "Main",
          ),
        ).toBeVisible();
        expect(
          screen.getByRole("checkbox", { name: "Select Archive title" }),
        ).toBeEnabled();
        expect(
          screen.getByRole("checkbox", { name: "Select Arr title" }),
        ).toBeEnabled();
      });
      await user.click(
        screen.getByRole("checkbox", { name: "Select Archive title" }),
      );
      await user.click(
        screen.getByRole("checkbox", { name: "Select Arr title" }),
      );
      expect(
        screen.getByRole("checkbox", { name: "Select Archive title" }),
      ).toBeChecked();
      expect(
        screen.getByRole("checkbox", { name: "Select Arr title" }),
      ).toBeChecked();
      await user.click(
        screen.getByRole("button", { name: "Source Subtitle Tools" }),
      );
      const dialog = await screen.findByRole("dialog", {
        name: "Subtitle Tools",
      });
      await within(dialog).findByText("Archive video");
      const english = within(dialog).getByRole("checkbox", {
        name: /archive\.en\.srt/,
      });
      const selectAction = within(dialog).getByRole("button", {
        name: "Select Action",
      });
      expect(selectAction).toBeDisabled();
      await user.click(english);
      expect(english).toBeChecked();
      expect(
        within(dialog).getByRole("checkbox", { name: /archive\.de\.srt/ }),
      ).not.toBeChecked();
      await user.click(selectAction);
      await user.hover(
        await screen.findByRole("menuitem", { name: "Cleanup & Style" }),
      );
      const commonFixes = await screen.findByRole("menuitem", {
        name: "Common Fixes",
      });
      expect(commonFixes).toBeEnabled();
      expect(tools).not.toHaveBeenCalled();
      readItem.mockClear();
      await user.click(commonFixes);
      await waitFor(() => {
        expect(tools).toHaveBeenCalledExactlyOnceWith("common", {
          type: "source",
          id: String(itemId),
          language: "en",
          path: "/media/archive.en.srt",
          hi: "False",
          forced: "False",
        });
      });
      expect(batchArr).not.toHaveBeenCalled();
      expect(readItem).toHaveBeenCalledWith(itemKind);
      expect(readItem).toHaveBeenCalledBefore(tools);
      if (kind === "series")
        expect(episodes).toHaveBeenCalledWith(String(id), "episode");
      else expect(episodes).not.toHaveBeenCalled();
    });

    it("opens a source-only library and targets source-owned search and scan", async () => {
      const { list, searchSource, scanSource } = setup({
        arr: false,
        attention: false,
      });
      const user = userEvent.setup();
      renderLibrary(`/${kind}`);
      await waitFor(() => {
        expect(list).toHaveBeenLastCalledWith(
          "1",
          [`source:${sourceId}`],
          null,
        );
        expect(
          screen.getByRole("link", { name: "Archive title" }),
        ).toBeInTheDocument();
      });
      expect(
        screen.queryByRole("link", { name: "Arr title" }),
      ).not.toBeInTheDocument();
      expect(queryClient.getQueryData([key, id])).toBeUndefined();
      const row = screen.getByRole("row", { name: /Archive title/ });
      await user.click(within(row).getByRole("button", { name: "Actions" }));
      expect(
        screen.queryByRole("menuitem", { name: /extract|ocr|hide embedded/i }),
      ).not.toBeInTheDocument();
      await user.click(
        await screen.findByRole("menuitem", { name: "Search Missing" }),
      );
      await waitFor(() => expect(searchSource).toHaveBeenCalledOnce());
      await user.click(
        within(
          await screen.findByRole("row", { name: /Archive title/ }),
        ).getByRole("button", { name: "Actions" }),
      );
      await user.click(
        await screen.findByRole("menuitem", { name: "Scan Disk" }),
      );
      await waitFor(() => expect(scanSource).toHaveBeenCalledOnce());
    });

    it("preserves the Arr-only list and keeps source filters out with no sources", async () => {
      const { list } = setup({ visible: false });
      const user = userEvent.setup();
      renderLibrary(`/${kind}`);
      expect(
        await screen.findByRole("link", { name: "Arr title" }),
      ).toHaveAttribute("href", `/${kind}/${id}`);
      expect(
        screen.queryByRole("link", { name: "Archive title" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("columnheader", { name: "Source" }),
      ).not.toBeInTheDocument();
      expect(list).toHaveBeenCalledWith("1", [], null);
      await user.click(screen.getByRole("button", { name: "Toggle filters" }));
      expect(
        screen.queryByRole("checkbox", { name: "Needs attention" }),
      ).not.toBeInTheDocument();
    });
  },
);

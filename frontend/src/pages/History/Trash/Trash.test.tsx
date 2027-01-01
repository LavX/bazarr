/* eslint-disable camelcase -- backend API contract */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { customRender } from "@/tests";
import server from "@/tests/mocks/node";
import SubtitleTrashView from "./index";

const SAMPLE_ITEMS = [
  {
    id: 11,
    original_path: "/movies/Dune/Dune.2021.en.srt",
    filename: "Dune.2021.en.srt",
    media_path: "/movies/Dune/Dune.2021.mkv",
    media_type: "movie",
    arr_instance_id: null,
    sonarr_series_id: null,
    sonarr_episode_id: null,
    radarr_id: 42,
    sports_event_id: null,
    source_item_id: null,
    language: "en",
    forced: false,
    hi: false,
    action_type: "manual_delete",
    size_bytes: 2048,
    deleted_at: "2026-12-31T10:00:00Z",
    expires_at: "2027-01-30T10:00:00Z",
  },
];

describe("SubtitleTrashView", () => {
  it("lists trashed subtitles, handles target_exists overwrite restore, and empties trash", async () => {
    const user = userEvent.setup();
    const restoreCalls: boolean[] = [];
    const purgeCalls: string[] = [];

    server.use(
      http.get("/api/subtitles/trash", () =>
        HttpResponse.json({
          data: SAMPLE_ITEMS,
          total: 1,
          total_size_bytes: 2048,
        }),
      ),
      http.post("/api/subtitles/trash/11/restore", async ({ request }) => {
        const body = (await request.json()) as { overwrite?: boolean };
        restoreCalls.push(Boolean(body.overwrite));
        if (!body.overwrite) {
          return HttpResponse.json(
            {
              error: "target_exists",
              message: "A subtitle already exists at the destination path.",
            },
            { status: 409 },
          );
        }
        return HttpResponse.json({
          restored: true,
          id: 11,
          path: "/movies/Dune/Dune.2021.en.srt",
          original_path: "/movies/Dune/Dune.2021.en.srt",
          media_type: "movie",
          language: "en",
        });
      }),
      http.post("/api/subtitles/trash/purge", async ({ request }) => {
        const body = (await request.json()) as { mode?: string };
        purgeCalls.push(body.mode ?? "");
        return HttpResponse.json({ purged: 1, freed_bytes: 2048 });
      }),
    );

    customRender(<SubtitleTrashView />);

    expect(await screen.findByText("Dune.2021.en.srt")).toBeInTheDocument();
    expect(
      within(screen.getByRole("table")).getByText("Manual delete"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("1 archived subtitle, 2.0 KiB"),
    ).toBeInTheDocument();

    // First Restore hits 409 target_exists and opens the overwrite confirmation modal.
    await user.click(screen.getByRole("button", { name: "Restore" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Subtitle already exists",
    });
    await user.click(
      within(dialog).getByRole("button", { name: "Replace and restore" }),
    );
    await waitFor(() => expect(restoreCalls).toEqual([false, true]));
    expect(
      await screen.findByText("Restored Dune.2021.en.srt."),
    ).toBeInTheDocument();

    // Empty Trash modal invokes POST /api/subtitles/trash/purge with mode="all".
    await user.click(screen.getByRole("button", { name: "Empty Trash" }));
    const emptyDialog = await screen.findByRole("dialog", {
      name: "Empty Subtitle Trash",
    });
    await user.click(
      within(emptyDialog).getByRole("button", { name: "Empty Trash" }),
    );
    await waitFor(() => expect(purgeCalls).toEqual(["all"]));
  });
});

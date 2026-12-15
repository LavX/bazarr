import { PropsWithChildren } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import { useSubtitleAction, useSubtitleContents } from "@/apis/hooks/subtitles";
import queryClient from "@/apis/queries";
import { QueryKeys, subtitleContentsQueryKeys } from "@/apis/queries/keys";
import { TwoPointFitModal } from "@/components/forms/TwoPointFit";
import { customRender, screen } from "@/tests";
import server from "@/tests/mocks/node";

const makeLine = (
  index: number,
  content: string,
  seconds: number,
): SubtitleContents.Line => ({
  index,
  content,
  proprietary: "",
  start: {
    hours: 0,
    minutes: 0,
    seconds,
    // eslint-disable-next-line camelcase
    total_seconds: seconds,
    microseconds: 0,
  },
  end: {
    hours: 0,
    minutes: 0,
    seconds: seconds + 1,
    // eslint-disable-next-line camelcase
    total_seconds: seconds + 1,
    microseconds: 0,
  },
});

const movieSelection: FormType.ModifySubtitle = {
  id: 72,
  type: "movie",
  language: "en",
  path: "/movies/film.en.srt",
};

const wrapper = ({ children }: PropsWithChildren) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);

describe("subtitle contents cache refresh and TwoPointFit", () => {
  beforeEach(() => {
    queryClient.clear();
  });

  it("invalidates cached subtitle contents after a subtitle edit action", async () => {
    server.use(
      http.patch(
        "/api/subtitles",
        () => new HttpResponse(null, { status: 204 }),
      ),
    );
    const editedKey = subtitleContentsQueryKeys.file(
      "movie",
      movieSelection.id,
      movieSelection.path,
    );
    const otherKey = subtitleContentsQueryKeys.file(
      "movie",
      99,
      "/movies/other.en.srt",
    );
    queryClient.setQueryData(editedKey, [makeLine(1, "[MUSIC] Hi", 1)]);
    queryClient.setQueryData(otherKey, [makeLine(1, "Untouched", 1)]);

    const { result } = renderHook(() => useSubtitleAction(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({
        action: "remove_HI",
        form: movieSelection,
      });
    });

    expect(queryClient.getQueryState(editedKey)?.isInvalidated).toBe(true);
    expect(queryClient.getQueryState(otherKey)?.isInvalidated).toBe(false);
  });

  it("waits for a queued movie mod job before invalidating movie and subtitle contents caches", async () => {
    server.use(
      http.patch("/api/subtitles", () =>
        // eslint-disable-next-line camelcase
        HttpResponse.json({ job_id: 55 }, { status: 202 }),
      ),
    );
    const editedKey = subtitleContentsQueryKeys.file(
      "movie",
      movieSelection.id,
      movieSelection.path,
    );
    queryClient.setQueryData(editedKey, [makeLine(1, "<i>Line</i>", 1)]);
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [
        // eslint-disable-next-line camelcase
        { job_id: 55, status: "running" },
      ],
    );

    const { result } = renderHook(() => useSubtitleAction(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({
        action: "remove_tags",
        form: movieSelection,
      });
    });

    // Still running: cache must not be invalidated prematurely
    expect(queryClient.getQueryState(editedKey)?.isInvalidated).toBe(false);

    // Job completes: cache invalidates now
    act(() => {
      queryClient.setQueryData(
        [QueryKeys.System, QueryKeys.Jobs],
        [
          // eslint-disable-next-line camelcase
          { job_id: 55, status: "completed" },
        ],
      );
    });

    await waitFor(() => {
      expect(queryClient.getQueryState(editedKey)?.isInvalidated).toBe(true);
    });
  });

  it("refetches fresh subtitle contents when reopening a preview/dialog", async () => {
    let version = "Before edit";
    server.use(
      http.get("/api/subtitles/contents", () =>
        HttpResponse.json({ data: [makeLine(1, version, 1)] }),
      ),
    );

    const { result: firstResult, unmount } = renderHook(
      () => useSubtitleContents(movieSelection),
      { wrapper },
    );
    await waitFor(() => {
      expect(firstResult.current.data?.[0]?.content).toBe("Before edit");
    });
    unmount();

    version = "After edit";
    const { result: reopenedResult } = renderHook(
      () => useSubtitleContents(movieSelection),
      { wrapper },
    );
    await waitFor(() => {
      expect(reopenedResult.current.data?.[0]?.content).toBe("After edit");
    });
  });

  it("shows stale-anchor warning and disables Align when subtitle contents change underneath", async () => {
    let lines = [makeLine(1, "First line", 1), makeLine(2, "Last line", 10)];
    server.use(
      http.get("/api/subtitles/contents", () =>
        HttpResponse.json({ data: lines }),
      ),
    );

    customRender(
      <TwoPointFitModal
        context={{} as never}
        id="two-point-alignment"
        innerProps={{ selections: [movieSelection] }}
      />,
    );

    const alignBtn = await screen.findByRole("button", { name: "Align" });
    await waitFor(() => {
      expect(alignBtn).toBeEnabled();
    });

    // Simulate background edit changing timestamps/text and invalidating the query
    lines = [
      makeLine(1, "Edited first line", 3),
      makeLine(2, "Edited last line", 15),
    ];
    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: subtitleContentsQueryKeys.media("movie", movieSelection.id),
      });
    });

    expect(
      await screen.findByText(
        /Subtitle contents changed\. Reselect the affected lines before aligning\./,
      ),
    ).toBeInTheDocument();
    expect(alignBtn).toBeDisabled();
  });

  it("shows an error alert and disables Align when subtitle contents fail to load", async () => {
    server.use(
      http.get(
        "/api/subtitles/contents",
        () => new HttpResponse("Unindexed", { status: 404 }),
      ),
    );

    customRender(
      <TwoPointFitModal
        context={{} as never}
        id="two-point-alignment"
        innerProps={{ selections: [movieSelection] }}
      />,
    );

    expect(
      await screen.findByText("Unable to load subtitle contents."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Align" })).toBeDisabled();
  });
});

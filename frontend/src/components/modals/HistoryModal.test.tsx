import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { useMovieAddBlacklist, useMovieHistory } from "@/apis/hooks";
import { MovieHistoryModal } from "@/components/modals/HistoryModal";
import { customRender, screen } from "@/tests";

vi.mock("@/apis/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/apis/hooks")>();
  return {
    ...actual,
    useMovieHistory: vi.fn(),
    useMovieAddBlacklist: vi.fn(),
  };
});

describe("MovieHistoryModal", () => {
  it("renders the description info icon and shows the description popover on hover", async () => {
    const description =
      "English subtitles downloaded from opensubtitles with a score of 95%";
    vi.mocked(useMovieHistory).mockReturnValue({
      data: [
        {
          id: 1,
          action: 1,
          description,
          language: {
            code2: "en",
            code3: "eng",
            name: "English",
            hi: false,
            forced: false,
          },
          provider: "opensubtitles",
          score: "95%",
          matches: [],
          // eslint-disable-next-line camelcase
          dont_matches: [],
          timestamp: "1 hour ago",
          // eslint-disable-next-line camelcase
          parsed_timestamp: "2026-12-15 12:00:00",
          blacklisted: false,
          radarrId: 10,
          // eslint-disable-next-line camelcase
          subs_id: "sub-1",
          // eslint-disable-next-line camelcase
          subtitles_path: "/movies/film.en.srt",
        },
      ],
      isLoading: false,
      isFetching: false,
      isError: false,
    } as unknown as ReturnType<typeof useMovieHistory>);
    vi.mocked(useMovieAddBlacklist).mockReturnValue({
      mutate: vi.fn(),
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof useMovieAddBlacklist>);

    const user = userEvent.setup();
    customRender(
      <MovieHistoryModal
        context={{} as never}
        id="movie-history"
        innerProps={{
          movie: { id: 10, radarrId: 10, title: "Film" } as Item.Movie,
        }}
      />,
    );

    const infoIcon = screen
      .getAllByRole("img", { hidden: true })
      .find((el) => el.getAttribute("data-icon") === "circle-info");
    expect(infoIcon).toBeDefined();

    await user.hover(infoIcon!);
    expect(await screen.findByText(description)).toBeInTheDocument();
  });
});

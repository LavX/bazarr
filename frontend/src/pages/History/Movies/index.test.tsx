/* eslint-disable camelcase */
import { http } from "msw";
import { HttpResponse } from "msw";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import MoviesHistoryView from ".";

const mockMovieHistory = {
  data: [
    {
      action: "download",
      title: "The Dark Knight (2008) [1080p.BluRay.x264.DTS-HD.MA.5.1]",
      id: 901,
      radarrId: 1,
      language: { code2: "en", name: "English" },
      score: 0.95,
      matches: ["scene", "release"],
      dont_matches: [],
      timestamp: "2024-03-20T10:00:00Z",
      parsed_timestamp: "March 20, 2024 10:00:00",
      description: "Test description",
      upgradable: true,
      blacklisted: false,
      provider: "opensubtitlescom",
      ai_translated: true,
      subs_id: "123",
      subtitles_path: "/path/to/subtitles.srt",
    },
  ],
  total: 1,
  page: 1,
  per_page: 10,
};

describe("History Movies", () => {
  beforeEach(() => {
    server.use(
      http.get("/api/movies/history", () => {
        return HttpResponse.json(mockMovieHistory);
      }),
      http.get("/api/providers", () => {
        return HttpResponse.json({
          data: ["test-provider"],
        });
      }),
      http.get("/api/system/languages", () => {
        return HttpResponse.json({
          en: { code2: "en", name: "English" },
        });
      }),
    );
  });

  it("should render the movies history table", async () => {
    customRender(<MoviesHistoryView />);

    await waitFor(() => {
      expect(
        screen.getByText(
          "The Dark Knight (2008) [1080p.BluRay.x264.DTS-HD.MA.5.1]",
        ),
      ).toBeInTheDocument();
    });

    expect(screen.getByText("Name")).toBeInTheDocument();
    expect(screen.getByText("Language")).toBeInTheDocument();
    expect(
      screen.getByLabelText("AI-translated by provider"),
    ).toHaveTextContent("AI");
    expect(screen.getByText("Score")).toBeInTheDocument();
    expect(screen.getByText("Match")).toBeInTheDocument();
    expect(screen.getByText("Date")).toBeInTheDocument();
    expect(screen.getByText("Info")).toBeInTheDocument();
    expect(screen.getByText("Upgradable")).toBeInTheDocument();
    expect(screen.getByText("Excluded")).toBeInTheDocument();
  });

  it("should display movie information correctly", async () => {
    customRender(<MoviesHistoryView />);

    await waitFor(() => {
      expect(
        screen.getByText(
          "The Dark Knight (2008) [1080p.BluRay.x264.DTS-HD.MA.5.1]",
        ),
      ).toBeInTheDocument();
    });

    expect(screen.getByText("English")).toBeInTheDocument();
    expect(screen.getByText("0.95")).toBeInTheDocument();
  });

  it("should show blacklist button when movie is not blacklisted", async () => {
    customRender(<MoviesHistoryView />);

    await waitFor(() => {
      expect(screen.getByLabelText("Exclude")).toBeInTheDocument();
    });
  });

  it("should show empty state when no history is found", async () => {
    server.use(
      http.get("/api/movies/history", () => {
        return HttpResponse.json({
          data: [],
          total: 0,
          page: 1,
          per_page: 10,
        });
      }),
    );

    customRender(<MoviesHistoryView />);

    await waitFor(() => {
      expect(
        screen.getByText("Nothing Found in Movies History"),
      ).toBeInTheDocument();
    });
  });

  it("should navigate to movie details when clicking on movie title", async () => {
    customRender(<MoviesHistoryView />);

    await waitFor(() => {
      const movieLink = screen.getByText(
        "The Dark Knight (2008) [1080p.BluRay.x264.DTS-HD.MA.5.1]",
      );
      expect(movieLink).toHaveAttribute("href", "/movies/901");
    });
  });

  it("offers each row on the media servers, asking about the local movie id", async () => {
    let asked = "";
    server.use(
      http.get("/api/system/media-server-links/destinations", () =>
        HttpResponse.json({
          data: [
            { instance_id: "e1", kind: "emby", display_name: "Emby" },
            { instance_id: "p1", kind: "plex", display_name: "Plex" },
          ],
        }),
      ),
      http.get("/api/system/media-server-links/candidates", ({ request }) => {
        asked = new URL(request.url).search;
        return HttpResponse.json({ data: [] });
      }),
    );
    customRender(<MoviesHistoryView />);
    const trigger = await screen.findByRole("button", {
      name: "Play The Dark Knight (2008) [1080p.BluRay.x264.DTS-HD.MA.5.1] on a media server",
    });
    trigger.focus();
    await waitFor(() => expect(asked).toBe("?media_type=movie&id=901"));
  });
});

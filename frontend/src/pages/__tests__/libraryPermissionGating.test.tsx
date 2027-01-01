/* eslint-disable camelcase */
import { ReactElement } from "react";
import { MemoryRouter, Route, Routes } from "react-router";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import Can from "@/components/Can";
import SubtitleToolsMenu from "@/components/SubtitleToolsMenu";
import BlacklistMoviesView from "@/pages/Blacklist/Movies";
import SeriesEpisodesView from "@/pages/Episodes";
import MoviesHistoryView from "@/pages/History/Movies";
import SubtitleTrashView from "@/pages/History/Trash";
import MovieView from "@/pages/Movies";
import MovieDetailView from "@/pages/Movies/Details";
import SeriesView from "@/pages/Series";
import SubtitleEditor from "@/pages/SubtitleEditor";
import EditorToolbar from "@/pages/SubtitleEditor/EditorToolbar";
import SubtitlesManagerView from "@/pages/Subtitles";
import WantedMoviesView from "@/pages/Wanted/Movies";
import { AllProviders } from "@/providers";
import { fireEvent, rawRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import { useSessionFixture } from "@/tests/session";
import type { Permission } from "@/types/session";

function render(ui: ReactElement) {
  return rawRender(<AllProviders>{ui}</AllProviders>);
}

const SEARCHER_PERMS: readonly Permission[] = ["discover.search"];
const VIEWER_PERMS: readonly Permission[] = ["discover.search", "library.read"];
const LIBRARIAN_PERMS: readonly Permission[] = [
  "discover.search",
  "library.read",
  "subtitles.write",
];

const SAMPLE_SERIES: Item.Series = {
  sonarrSeriesId: 10,
  title: "Andor",
  year: "2022",
  episodeFileCount: 2,
  episodeMissingCount: 1,
  profileId: 1,
  audio_language: [{ code2: "en", code3: "eng", name: "English" }],
  ended: false,
  lastAired: "2025-04-22",
  seriesType: "standard",
  monitored: true,
  tags: [],
  alternativeTitles: [],
  overview: "Rebellion begins",
  path: "/tv/Andor",
  imdbId: "tt9253284",
  tvdbId: 393189,
  fanart: "",
  poster: "",
  audio_exclude: "False",
  arr_instance_id: 1,
} as unknown as Item.Series;

const SAMPLE_EPISODE: Item.Episode = {
  id: 100,
  sonarrSeriesId: 10,
  sonarrEpisodeId: 100,
  title: "Kassa",
  season: 1,
  episode: 1,
  monitored: true,
  path: "/tv/Andor/S01E01.mkv",
  sceneName: "Andor.S01E01",
  audio_language: [{ code2: "en", code3: "eng", name: "English" }],
  subtitles: [
    {
      code2: "en",
      code3: "eng",
      name: "English",
      path: "/tv/Andor/S01E01.en.srt",
      forced: false,
      hi: false,
    },
  ],
  missing_subtitles: [
    {
      code2: "hu",
      code3: "hun",
      name: "Hungarian",
      path: null,
      forced: false,
      hi: false,
    },
  ],
  arr_instance_id: 1,
} as unknown as Item.Episode;

const SAMPLE_MOVIE: Item.Movie = {
  id: 20,
  radarrId: 20,
  title: "Dune",
  year: "2021",
  profileId: 1,
  monitored: true,
  path: "/movies/Dune/Dune.mkv",
  sceneName: "Dune.2021",
  audio_language: [{ code2: "en", code3: "eng", name: "English" }],
  subtitles: [
    {
      code2: "en",
      code3: "eng",
      name: "English",
      path: "/movies/Dune/Dune.en.srt",
      forced: false,
      hi: false,
    },
  ],
  missing_subtitles: [
    {
      code2: "hu",
      code3: "hun",
      name: "Hungarian",
      path: null,
      forced: false,
      hi: false,
    },
  ],
  tags: [],
  alternativeTitles: [],
  overview: "Arrakis",
  imdbId: "tt1160419",
  tmdbId: "438631",
  fanart: "",
  poster: "",
  arr_instance_id: 1,
} as unknown as Item.Movie;

const SAMPLE_PROFILE: Language.Profile = {
  profileId: 1,
  name: "Default",
  items: [
    {
      id: 1,
      language: "en",
      audio_exclude: "False",
      audio_only_include: "False",
      hi: "False",
      forced: "False",
      translate_from: null,
    },
    {
      id: 2,
      language: "hu",
      audio_exclude: "False",
      audio_only_include: "False",
      hi: "False",
      forced: "False",
      translate_from: null,
    },
  ],
  cutoff: null,
  mustContain: [],
  mustNotContain: [],
  originalFormat: false,
  tag: undefined,
};

function registerLibraryHandlers() {
  server.use(
    http.get("/api/series", () =>
      HttpResponse.json({ data: [SAMPLE_SERIES], total: 1 }),
    ),
    http.get("/api/episodes", () =>
      HttpResponse.json({ data: [SAMPLE_EPISODE] }),
    ),
    http.get("/api/episodes/history", () => HttpResponse.json({ data: [] })),
    http.get("/api/movies", () =>
      HttpResponse.json({ data: [SAMPLE_MOVIE], total: 1 }),
    ),
    http.get("/api/movies/history", () => HttpResponse.json({ data: [] })),
    http.get("/api/system/languages/profiles", () =>
      HttpResponse.json([SAMPLE_PROFILE]),
    ),
    http.get("/api/system/languages", () =>
      HttpResponse.json([
        { code2: "en", code3: "eng", name: "English", enabled: true },
        { code2: "hu", code3: "hun", name: "Hungarian", enabled: true },
      ]),
    ),
    http.get("/api/subtitles/embedded-hidden", () =>
      HttpResponse.json({ data: {} }),
    ),
    http.get("/api/subtitles/plugin-actions", () =>
      HttpResponse.json({ subtitle_actions: [] }),
    ),
    http.get("/api/plugins/ui-slots", () => HttpResponse.json({ slots: [] })),
    http.get("/api/media-sources", () => HttpResponse.json({ data: [] })),
    http.get("/api/system/jobs", () => HttpResponse.json({ data: [] })),
    http.get("/api/system/arr-instances/labels", () =>
      HttpResponse.json([
        { id: 1, kind: "sonarr", name: "Sonarr Main" },
        { id: 2, kind: "radarr", name: "Radarr Main" },
      ]),
    ),
    http.get("/api/system/arr-instances", () =>
      HttpResponse.json([
        {
          id: 1,
          kind: "sonarr",
          name: "Sonarr Main",
          enabled: true,
          is_default: true,
        },
        {
          id: 2,
          kind: "radarr",
          name: "Radarr Main",
          enabled: true,
          is_default: true,
        },
      ]),
    ),
  );
}

describe("Can permission helper", () => {
  it("renders children only when the session holds the permission", () => {
    useSessionFixture(VIEWER_PERMS);
    render(
      <>
        <Can permission="library.read">
          <span>Can read</span>
        </Can>
        <Can permission="subtitles.write" fallback={<span>No write</span>}>
          <span>Can write</span>
        </Can>
      </>,
    );
    expect(screen.getByText("Can read")).toBeInTheDocument();
    expect(screen.queryByText("Can write")).not.toBeInTheDocument();
    expect(screen.getByText("No write")).toBeInTheDocument();
  });
});

describe("SubtitleToolsMenu readOnly and translate gating", () => {
  const selection: FormType.ModifySubtitle = {
    id: 20,
    type: "movie",
    language: "en",
    path: "/movies/Dune/Dune.en.srt",
    hi: "False",
    forced: "False",
  };

  it("shows only View and Download in readOnly mode", async () => {
    useSessionFixture(VIEWER_PERMS);
    server.use(
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({ subtitle_actions: [] }),
      ),
    );
    render(
      <SubtitleToolsMenu selections={[selection]} readOnly onAction={vi.fn()}>
        <button type="button">Open menu</button>
      </SubtitleToolsMenu>,
    );
    fireEvent.click(screen.getByText("Open menu"));
    expect(await screen.findByText("View")).toBeInTheDocument();
    expect(screen.getByText("Download")).toBeInTheDocument();
    expect(screen.queryByText("Edit")).not.toBeInTheDocument();
    expect(screen.queryByText("Delete...")).not.toBeInTheDocument();
    expect(screen.queryByText("Translate...")).not.toBeInTheDocument();
    expect(screen.queryByText("Sync & Timing")).not.toBeInTheDocument();
  });

  it("hides Translate for Librarian without subtitles.translate", async () => {
    useSessionFixture(LIBRARIAN_PERMS);
    server.use(
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({ subtitle_actions: [] }),
      ),
    );
    render(
      <SubtitleToolsMenu selections={[selection]} onAction={vi.fn()}>
        <button type="button">Open menu</button>
      </SubtitleToolsMenu>,
    );
    fireEvent.click(screen.getByText("Open menu"));
    expect(await screen.findByText("Edit")).toBeInTheDocument();
    expect(screen.getByText("Delete...")).toBeInTheDocument();
    expect(screen.queryByText("Translate...")).not.toBeInTheDocument();
  });
});

describe("Series detail permission gating", () => {
  it("hides write and manage controls for Viewer", async () => {
    useSessionFixture(VIEWER_PERMS);
    registerLibraryHandlers();
    render(
      <MemoryRouter initialEntries={["/series/10"]}>
        <Routes>
          <Route path="/series/:id" element={<SeriesEpisodesView />} />
        </Routes>
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(
        screen.getByRole("heading", { name: "Andor" }),
      ).toBeInTheDocument();
    });
    expect(
      screen.queryByRole("button", { name: "Sync" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Search" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Upload" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Mass Edit" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Combine across series" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "More" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Download" }),
    ).toBeInTheDocument();
  });

  it("shows write controls but hides manage controls for Librarian", async () => {
    useSessionFixture(LIBRARIAN_PERMS);
    registerLibraryHandlers();
    render(
      <MemoryRouter initialEntries={["/series/10"]}>
        <Routes>
          <Route path="/series/:id" element={<SeriesEpisodesView />} />
        </Routes>
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(
        screen.getByRole("heading", { name: "Andor" }),
      ).toBeInTheDocument();
    });
    expect(
      screen.queryByRole("button", { name: "Search" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Upload" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Mass Edit" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Combine across series" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Sync" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "More" }),
    ).not.toBeInTheDocument();
  });

  it("shows manage controls for library.manage role", async () => {
    useSessionFixture(["library.manage"]);
    registerLibraryHandlers();
    render(
      <MemoryRouter initialEntries={["/series/10"]}>
        <Routes>
          <Route path="/series/:id" element={<SeriesEpisodesView />} />
        </Routes>
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(
        screen.getByRole("heading", { name: "Andor" }),
      ).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "Sync" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "More" })).toBeInTheDocument();
  });
});

describe("Movie detail permission gating", () => {
  it("hides write and manage controls for Viewer", async () => {
    useSessionFixture(VIEWER_PERMS);
    registerLibraryHandlers();
    render(
      <MemoryRouter initialEntries={["/movies/20"]}>
        <Routes>
          <Route path="/movies/:id" element={<MovieDetailView />} />
        </Routes>
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Dune" })).toBeInTheDocument();
    });
    expect(
      screen.queryByRole("button", { name: "Sync" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Scan Disk" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Search" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Manual Search" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Upload" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Edit Movie" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Download" }),
    ).toBeInTheDocument();
  });
});

describe("Series and Movies list permission gating", () => {
  it("omits selection checkboxes and row actions menu below library.manage", async () => {
    useSessionFixture(LIBRARIAN_PERMS);
    registerLibraryHandlers();
    render(
      <MemoryRouter>
        <SeriesView />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByText("Andor")).toBeInTheDocument();
    });
    expect(screen.queryByLabelText("Select all")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Actions")).not.toBeInTheDocument();
  });

  it("omits movies selection checkboxes and row actions menu below library.manage", async () => {
    useSessionFixture(VIEWER_PERMS);
    registerLibraryHandlers();
    render(
      <MemoryRouter>
        <MovieView />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByText("Dune")).toBeInTheDocument();
    });
    expect(screen.queryByLabelText("Select all")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Actions")).not.toBeInTheDocument();
  });
});

describe("Wanted, Blacklist, and History permission gating", () => {
  it("hides Search All, Scan All, Mass Translate, and keeps badges non-interactive for Viewer", async () => {
    useSessionFixture(VIEWER_PERMS);
    registerLibraryHandlers();
    server.use(
      http.get("/api/movies/wanted", () =>
        HttpResponse.json({
          data: [
            {
              id: 20,
              radarrId: 20,
              title: "Dune",
              missing_subtitles: [
                { code2: "hu", name: "Hungarian", forced: false, hi: false },
              ],
              audio_language: [],
            },
          ],
          total: 1,
        }),
      ),
    );
    render(
      <MemoryRouter>
        <WantedMoviesView />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByText("Dune")).toBeInTheDocument();
    });
    expect(
      screen.queryByRole("button", { name: "Search All" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Scan All" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Mass Translate/i }),
    ).not.toBeInTheDocument();
    const badge = screen.getByText("hu");
    expect(badge.closest("[style*='cursor: pointer']")).toBeNull();
  });

  it("hides Blacklist Remove All and row delete below library.manage", async () => {
    useSessionFixture(LIBRARIAN_PERMS);
    registerLibraryHandlers();
    server.use(
      http.get("/api/movies/blacklist", () =>
        HttpResponse.json({
          data: [
            {
              id: 20,
              radarrId: 20,
              title: "Dune",
              provider: "opensubtitlescom",
              subs_id: "sub-1",
              language: {
                code2: "en",
                name: "English",
                forced: false,
                hi: false,
              },
              timestamp: "now",
              parsed_timestamp: "now",
            },
          ],
        }),
      ),
    );
    render(
      <MemoryRouter>
        <BlacklistMoviesView />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByText("Dune")).toBeInTheDocument();
    });
    expect(
      screen.queryByRole("button", { name: "Remove All" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByLabelText("Remove from Excluded"),
    ).not.toBeInTheDocument();
  });

  it("hides History Exclude action below library.manage", async () => {
    useSessionFixture(LIBRARIAN_PERMS);
    registerLibraryHandlers();
    server.use(
      http.get("/api/movies/history", () =>
        HttpResponse.json({
          data: [
            {
              id: 20,
              radarrId: 20,
              title: "Dune",
              action: 1,
              provider: "opensubtitlescom",
              subs_id: "sub-1",
              subtitles_path: "/movies/Dune/Dune.en.srt",
              language: {
                code2: "en",
                name: "English",
                forced: false,
                hi: false,
              },
              blacklisted: false,
              matches: [],
              dont_matches: [],
              timestamp: "now",
              parsed_timestamp: "now",
            },
          ],
          total: 1,
        }),
      ),
    );
    render(
      <MemoryRouter>
        <MoviesHistoryView />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByText("Dune")).toBeInTheDocument();
    });
    expect(screen.queryByLabelText("Exclude")).not.toBeInTheDocument();
  });
});

describe("Editor and Preview permission gating", () => {
  it("hides AI Translate button in EditorToolbar when allowTranslate is false", () => {
    useSessionFixture(LIBRARIAN_PERMS);
    server.use(
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({ subtitle_actions: [] }),
      ),
    );
    render(
      <EditorToolbar
        onAction={vi.fn()}
        dirty={false}
        canUndo={false}
        canRedo={false}
        format="srt"
        language="en"
        allowTranslate={false}
      />,
    );
    expect(screen.queryByLabelText("AI Translate")).not.toBeInTheDocument();
  });

  it("renders read-only subtitle preview without VideoPreview or WaveformTimeline for Viewer", async () => {
    useSessionFixture(VIEWER_PERMS);
    server.use(
      http.get("/api/movies/20/subtitles/en/content", () =>
        HttpResponse.json({
          mediaId: 20,
          mediaTitle: "Dune",
          format: "srt",
          encoding: "utf-8",
          language: "en",
          size: 64,
          content:
            "1\n00:00:01,000 --> 00:00:02,000\nFear is the mind-killer.\n\n",
        }),
      ),
    );
    render(
      <MemoryRouter initialEntries={["/subtitles/preview/movie/20/en"]}>
        <Routes>
          <Route
            path="/subtitles/preview/:mediaType/:mediaId/:language"
            element={<SubtitleEditor />}
          />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText("Subtitle Viewer")).toBeInTheDocument();
    expect(screen.getByText("1 cues")).toBeInTheDocument();
    expect(screen.queryByLabelText("Video preview")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("toolbar", { name: "Editor toolbar" }),
    ).not.toBeInTheDocument();
  });

  it("keeps SEARCHER_PERMS out of library.read", () => {
    useSessionFixture(SEARCHER_PERMS);
    render(
      <Can permission="library.read" fallback={<span>Search only</span>}>
        <span>Library visible</span>
      </Can>,
    );
    expect(screen.getByText("Search only")).toBeInTheDocument();
    expect(screen.queryByText("Library visible")).not.toBeInTheDocument();
  });

  it("hides mutation controls on Subtitles inventory and Trash for read-only Viewer", async () => {
    useSessionFixture(VIEWER_PERMS);
    server.use(
      http.get("/api/subtitles/inventory", () =>
        HttpResponse.json({
          data: [
            {
              id: 101,
              media_type: "movie",
              media_id: 20,
              series_id: null,
              arr_instance_id: 1,
              media_title: "Dune",
              secondary_title: null,
              subtitles_path: "/movies/Dune/Dune.en.srt",
              filename: "Dune.en.srt",
              language_raw: "en",
              origin: "provider_human",
              provider: "opensubtitles",
              format: "srt",
              variant: "normal",
              is_embedded: false,
              trusted: false,
              scan: null,
            },
          ],
          total: 1,
          facets: {
            providers: {},
            origins: {},
            languages: { en: 1 },
            formats: { srt: 1 },
            quick_counts: {
              all: 1,
              subtitlecat: 0,
              third_party_mt: 0,
              unattributed: 0,
              user_translated: 0,
              scan_flagged: 0,
            },
          },
          capabilities: {
            trash_enabled: true,
            trash_retention_days: 30,
            ai_check_available: false,
            ai_engine_label: null,
            block_provider_mt: true,
          },
        }),
      ),
      http.get("/api/subtitles/trash", () =>
        HttpResponse.json({
          data: [
            {
              id: 5,
              filename: "Dune.en.srt",
              original_path: "/movies/Dune/Dune.en.srt",
              language: "en",
              action_type: "manual_delete",
              size_bytes: 2048,
              deleted_at: "2026-01-01T00:00:00Z",
            },
          ],
          total: 1,
          total_size_bytes: 2048,
        }),
      ),
    );

    const { unmount } = render(
      <MemoryRouter initialEntries={["/subtitles"]}>
        <SubtitlesManagerView />
      </MemoryRouter>,
    );
    expect(await screen.findByText("Dune.en.srt")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Preview Dune.en.srt" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /rebuild index/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Delete Dune.en.srt" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("checkbox", { name: "Select all on page" }),
    ).not.toBeInTheDocument();
    unmount();

    render(
      <MemoryRouter initialEntries={["/history/trash"]}>
        <SubtitleTrashView />
      </MemoryRouter>,
    );
    expect(await screen.findByText("Dune.en.srt")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /empty trash/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^restore$/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^delete$/i }),
    ).not.toBeInTheDocument();
  });
});

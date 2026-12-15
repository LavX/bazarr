/* eslint-disable camelcase */
import { createMemoryRouter, RouterProvider } from "react-router";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import ItemEditForm from "@/components/forms/ItemEditForm";
import WhisperOverrideForm from "@/components/forms/WhisperOverrideForm";
import WhisperTranscribeForm from "@/components/forms/WhisperTranscribeForm";
import {
  SourceLeagueDetailView,
  SourceMovieActions,
} from "@/pages/SourceDetail";
import type { SourceItem } from "@/pages/SourceDetail/api";
import { AllProviders } from "@/providers";
import { customRender, rawRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

const PROFILES: Language.Profile[] = [
  {
    profileId: 1,
    name: "English + French",
    items: [
      {
        id: 1,
        audio_exclude: "False",
        audio_only_include: "False",
        forced: "False",
        hi: "False",
        language: "en",
        translate_from: null,
      },
      {
        id: 2,
        audio_exclude: "False",
        audio_only_include: "False",
        forced: "False",
        hi: "False",
        language: "fr",
        translate_from: "en",
      },
    ],
    mustContain: [],
    mustNotContain: [],
    originalFormat: false,
    cutoff: null,
    tag: undefined,
  },
];

const LANGUAGES: Language.Server[] = [
  { code2: "en", code3: "eng", name: "English", enabled: true },
  { code2: "fr", code3: "fra", name: "French", enabled: true },
];

function seedBaseApi({
  useWhisperFallback = false,
  useWhisperFallbackSeries = false,
}: {
  useWhisperFallback?: boolean;
  useWhisperFallbackSeries?: boolean;
} = {}) {
  server.use(
    http.get("/api/system/settings", () =>
      HttpResponse.json({
        general: {
          theme: "auto",
          use_whisper_fallback: useWhisperFallback,
          use_whisper_fallback_series: useWhisperFallbackSeries,
        },
      }),
    ),
    http.get("/api/system/languages/profiles", () =>
      HttpResponse.json(PROFILES),
    ),
    http.get("/api/system/languages", () => HttpResponse.json(LANGUAGES)),
  );
}

describe("WhisperAI per-item controls", () => {
  beforeEach(() => {
    queryClient.clear();
  });

  it("edits and submits whisper_fallback override in ItemEditForm", async () => {
    seedBaseApi({ useWhisperFallback: true, useWhisperFallbackSeries: false });
    const mutate = vi.fn();
    const mutation = {
      isPending: false,
      mutate,
      mutateAsync: vi.fn(),
      reset: vi.fn(),
      isIdle: true as const,
      isSuccess: false as const,
      isError: false as const,
      isPaused: false as const,
      status: "idle" as const,
      error: null,
      data: undefined,
      variables: undefined,
      context: undefined,
      submittedAt: 0,
      failureCount: 0,
      failureReason: null,
    };

    const seriesItem: Item.Series = {
      id: 42,
      sonarrSeriesId: 42,
      title: "Show One",
      path: "/tv/show",
      profileId: 1,
      fanart: "",
      overview: "",
      imdbId: "tt123",
      alternativeTitles: [],
      poster: "",
      year: "2024",
      monitored: true,
      tags: [],
      audio_language: [
        { code2: "en", name: "English", hi: false, forced: false },
      ],
      episodeFileCount: 1,
      episodeMissingCount: 0,
      ended: false,
      lastAired: "",
      seriesType: "Standard",
      tvdbId: 100,
      whisper_fallback: null,
      effective_whisper_fallback: false,
    };

    const user = userEvent.setup();
    customRender(
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      <ItemEditForm mutation={mutation as any} item={seriesItem} />,
    );

    const whisperSelect = await screen.findByRole("combobox", {
      name: /whisperai automatic fallback/i,
    });
    expect(whisperSelect).toHaveValue("Inherit (Disabled)");
    expect(screen.getByText(/effective rule: disabled/i)).toBeInTheDocument();

    await user.click(whisperSelect);
    await user.click(
      await screen.findByRole("option", { name: "Always Allow" }),
    );
    expect(screen.getByText(/effective rule: enabled/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(mutate).toHaveBeenCalledWith(
      {
        id: [42],
        profileid: [1],
        whisper_fallback: [true],
      },
      expect.any(Object),
    );
  });

  it("submits episode and sports WhisperAI rule overrides via API", async () => {
    seedBaseApi({ useWhisperFallback: false, useWhisperFallbackSeries: false });
    const patches: { url: string; body: unknown }[] = [];

    server.use(
      http.patch("/api/episodes", async ({ request }) => {
        patches.push({ url: "/api/episodes", body: await request.json() });
        return new HttpResponse(null, { status: 204 });
      }),
      http.patch("/api/sports/events/9", async ({ request }) => {
        patches.push({
          url: "/api/sports/events/9",
          body: await request.json(),
        });
        return new HttpResponse(null, { status: 204 });
      }),
    );

    const user = userEvent.setup();
    const { unmount } = customRender(
      <WhisperOverrideForm
        target={{
          kind: "episode",
          id: 11,
          arrInstanceId: 2,
          title: "S01E01 Pilot",
          whisperFallback: null,
          seriesWhisperFallback: true,
        }}
      />,
    );

    const select = await screen.findByRole("combobox", {
      name: /whisperai automatic fallback/i,
    });
    await waitFor(() => {
      expect(select).toHaveValue("Inherit (Enabled)");
    });
    await user.click(select);
    await user.click(
      await screen.findByRole("option", { name: "Never Allow" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(patches[0]).toEqual({
        url: "/api/episodes",
        body: { id: 11, whisper_fallback: false, arr_instance_id: 2 },
      });
    });

    unmount();

    customRender(
      <WhisperOverrideForm
        target={{
          kind: "sports",
          eventId: 9,
          owner: 3,
          title: "Match Day",
          whisperFallback: false,
        }}
      />,
    );

    const spSelect = await screen.findByRole("combobox", {
      name: /whisperai automatic fallback/i,
    });
    expect(spSelect).toHaveValue("Never Allow");
    await user.click(spSelect);
    await user.click(
      await screen.findByRole("option", { name: "Always Allow" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(patches[1]).toEqual({
        url: "/api/sports/events/9",
        body: { whisper_fallback: true, arr_instance_id: 3 },
      });
    });
  });

  it("queues on-demand transcription with translate default unchecked and surfaces 409/503 errors", async () => {
    seedBaseApi();
    const posts: { url: string; body: unknown }[] = [];

    server.use(
      http.post("/api/episodes/whisper", async ({ request }) => {
        posts.push({
          url: "/api/episodes/whisper",
          body: await request.json(),
        });
        return HttpResponse.json({ queued: true, job_id: 77 }, { status: 202 });
      }),
      http.post("/api/movies/whisper", async ({ request }) => {
        posts.push({ url: "/api/movies/whisper", body: await request.json() });
        return HttpResponse.json(
          { message: "WhisperAI provider is not configured." },
          { status: 409 },
        );
      }),
      http.post("/api/sports/events/5/whisper", async ({ request }) => {
        posts.push({
          url: "/api/sports/events/5/whisper",
          body: await request.json(),
        });
        return HttpResponse.json({ queued: true, job_id: 88 }, { status: 202 });
      }),
    );

    const user = userEvent.setup();
    const { unmount } = customRender(
      <WhisperTranscribeForm
        target={{
          kind: "episode",
          seriesId: 10,
          episodeId: 101,
          arrInstanceId: 1,
          title: "S01E01 Pilot",
          profileId: 1,
        }}
      />,
    );

    const translateCheckbox = await screen.findByRole("checkbox", {
      name: /translate to other profile languages after transcription/i,
    });
    expect(translateCheckbox).not.toBeChecked();

    await user.click(
      screen.getByRole("button", { name: /transcribe with whisperai/i }),
    );

    await waitFor(() => {
      expect(posts[0]).toEqual({
        url: "/api/episodes/whisper",
        body: {
          seriesid: 10,
          episodeid: 101,
          arr_instance_id: 1,
          language: "en",
          hi: false,
          forced: false,
          translate: false,
        },
      });
    });

    unmount();

    customRender(
      <WhisperTranscribeForm
        target={{
          kind: "movie",
          radarrId: 20,
          arrInstanceId: 1,
          title: "Film One",
          profileId: 1,
        }}
      />,
    );

    const movieCheckbox = await screen.findByRole("checkbox", {
      name: /translate to other profile languages after transcription/i,
    });
    await user.click(movieCheckbox);
    expect(movieCheckbox).toBeChecked();

    await user.click(
      screen.getByRole("button", { name: /transcribe with whisperai/i }),
    );

    await waitFor(() => {
      expect(
        screen.getByText(/whisperai provider is not configured/i),
      ).toBeInTheDocument();
    });
    expect(posts[1]).toEqual({
      url: "/api/movies/whisper",
      body: {
        radarrid: 20,
        arr_instance_id: 1,
        language: "en",
        hi: false,
        forced: false,
        translate: true,
      },
    });
  });

  it("submits standalone source item transcription and source item/group fallback overrides", async () => {
    seedBaseApi({ useWhisperFallback: false, useWhisperFallbackSeries: false });
    const requests: { method: string; url: string; body: unknown }[] = [];

    server.use(
      http.post("/api/sources/items/42/whisper", async ({ request }) => {
        requests.push({
          method: "POST",
          url: "/api/sources/items/42/whisper",
          body: await request.json(),
        });
        return HttpResponse.json({ queued: true, job_id: 91 }, { status: 202 });
      }),
      http.patch("/api/sources/items/42", async ({ request }) => {
        const parsed = new URL(request.url);
        requests.push({
          method: "PATCH",
          url: `${parsed.pathname}${parsed.search}`,
          body: await request.json(),
        });
        return HttpResponse.json({ id: 42, whisper_fallback: true });
      }),
      http.patch("/api/sources/groups/7", async ({ request }) => {
        const parsed = new URL(request.url);
        requests.push({
          method: "PATCH",
          url: `${parsed.pathname}${parsed.search}`,
          body: await request.json(),
        });
        return HttpResponse.json({ id: 7, whisper_fallback: false });
      }),
    );

    const user = userEvent.setup();
    const { unmount } = customRender(
      <WhisperTranscribeForm
        target={{
          kind: "source",
          itemId: 42,
          title: "NHL Sharks vs Wild",
          profileId: 1,
        }}
      />,
    );

    await user.click(
      await screen.findByRole("button", { name: /transcribe with whisperai/i }),
    );
    await waitFor(() => {
      expect(requests[0]).toEqual({
        method: "POST",
        url: "/api/sources/items/42/whisper",
        body: {
          language: "en",
          hi: false,
          forced: false,
          translate: false,
        },
      });
    });

    unmount();

    const view = customRender(
      <WhisperOverrideForm
        target={{
          kind: "source_item",
          itemId: 42,
          itemKind: "sports_event",
          title: "NHL Sharks vs Wild",
          whisperFallback: null,
          effectiveWhisperFallback: false,
        }}
      />,
    );

    const itemSelect = await screen.findByRole("combobox", {
      name: /whisperai automatic fallback/i,
    });
    await user.click(itemSelect);
    await user.click(
      await screen.findByRole("option", { name: "Always Allow" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(requests[1]).toEqual({
        method: "PATCH",
        url: "/api/sources/items/42?kind=sports_event",
        body: { whisper_fallback: true },
      });
    });

    view.unmount();

    customRender(
      <WhisperOverrideForm
        target={{
          kind: "source_group",
          groupId: 7,
          groupKind: "league",
          title: "NHL",
          whisperFallback: null,
          effectiveWhisperFallback: false,
        }}
      />,
    );

    const groupSelect = await screen.findByRole("combobox", {
      name: /whisperai automatic fallback/i,
    });
    await user.click(groupSelect);
    await user.click(
      await screen.findByRole("option", { name: "Never Allow" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(requests[2]).toEqual({
        method: "PATCH",
        url: "/api/sources/groups/7?kind=league",
        body: { whisper_fallback: false },
      });
    });
  });

  it("shows inherited group WhisperAI fallback rule for standalone source items", async () => {
    seedBaseApi({ useWhisperFallback: false, useWhisperFallbackSeries: false });

    customRender(
      <WhisperOverrideForm
        target={{
          kind: "source_item",
          itemId: 55,
          itemKind: "episode",
          title: "Bluey S01E02",
          whisperFallback: null,
          groupWhisperFallback: true,
          effectiveWhisperFallback: true,
        }}
      />,
    );

    const select = await screen.findByRole("combobox", {
      name: /whisperai automatic fallback/i,
    });
    await waitFor(() => {
      expect(select).toHaveValue("Inherit (Enabled)");
    });
    expect(screen.getByText(/effective rule: enabled/i)).toBeInTheDocument();
  });

  it("renders WhisperAI controls in SourceMovieActions and SourceLeagueDetailView with arr_shadow gating", async () => {
    seedBaseApi({ useWhisperFallback: false, useWhisperFallbackSeries: false });
    server.use(
      http.get("/api/system/media-sources", () =>
        HttpResponse.json({
          data: [
            {
              id: 3,
              name: "Folder Source",
              kind: "folder",
              enabled: true,
              libraries: [{ id: 11, enabled: true, content_kind: "mixed" }],
            },
          ],
        }),
      ),
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
      http.get("/api/sources/items/7/history", () =>
        HttpResponse.json({ data: [], total: 0 }),
      ),
      http.get("/api/sources/groups/9", () =>
        HttpResponse.json({
          id: 9,
          source_id: 3,
          library_id: 11,
          kind: "league",
          title: "NHL",
          year: null,
          poster: null,
          imdb_id: null,
          profile_id: 1,
          monitored: true,
          path: "/media/NHL",
          whisper_fallback: null,
          effective_whisper_fallback: false,
        }),
      ),
      http.get("/api/sources/groups/9/items", () =>
        HttpResponse.json({ data: [], total: 0 }),
      ),
      http.get("/api/sources/groups/9/history", () =>
        HttpResponse.json({ data: [], total: 0 }),
      ),
      http.get("/api/sources/items", () =>
        HttpResponse.json({ data: [], total: 0 }),
      ),
    );

    const baseItem: SourceItem = {
      id: 7,
      source_id: 3,
      library_id: 11,
      kind: "movie",
      group_id: null,
      title: "Standalone Film",
      parsed_title: "Standalone Film",
      year: "2026",
      poster: null,
      imdb_id: null,
      profile_id: 1,
      monitored: true,
      identity_state: "identified",
      identity_candidates: [],
      path: "/media/film.mkv",
      scene_name: null,
      season: null,
      episode: null,
      arr_shadow: false,
      audio_language: ["English"],
      subtitles: [],
      missing_subtitles: [],
      whisper_fallback: null,
      group_whisper_fallback: null,
      effective_whisper_fallback: false,
    };

    const openEditor = vi.fn();
    const { unmount: unmountMovie } = customRender(
      <SourceMovieActions item={baseItem} openEditor={openEditor} />,
    );
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Transcribe with WhisperAI" }),
      ).toBeEnabled();
      expect(
        screen.getByRole("button", { name: "WhisperAI Rule" }),
      ).toBeEnabled();
    });
    unmountMovie();

    const { unmount: unmountShadowed } = customRender(
      <SourceMovieActions
        item={{ ...baseItem, arr_shadow: true }}
        openEditor={openEditor}
      />,
    );
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "WhisperAI Rule" }),
      ).toBeEnabled();
    });
    expect(
      screen.getByRole("button", { name: "Transcribe with WhisperAI" }),
    ).toBeDisabled();
    unmountShadowed();

    const { unmount: unmountSports } = customRender(
      <SourceMovieActions
        item={{ ...baseItem, kind: "sports_event", arr_shadow: true }}
        openEditor={openEditor}
      />,
    );
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Transcribe with WhisperAI" }),
      ).toBeEnabled();
    });
    unmountSports();

    const router = createMemoryRouter(
      [{ path: "/sports/source/:id", element: <SourceLeagueDetailView /> }],
      { initialEntries: ["/sports/source/9"] },
    );
    rawRender(
      <AllProviders>
        <RouterProvider router={router} />
      </AllProviders>,
    );
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "WhisperAI Rule" }),
      ).toBeEnabled();
    });
  });
});

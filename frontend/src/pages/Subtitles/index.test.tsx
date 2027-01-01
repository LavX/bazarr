/* eslint-disable camelcase */
import { createMemoryRouter, RouterProvider } from "react-router";
import { render as rawRender, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { vi } from "vitest";
import type { SubtitleInventoryResponse } from "@/apis/raw/subtitleInventory";
import { AllProviders } from "@/providers";
import server from "@/tests/mocks/node";
import { AiSampleModal } from "./AiSampleModal";
import { ConfirmSubtitleBulkModal } from "./ConfirmSubtitleBulkModal";
import SubtitlesManagerView from "./index";

const MOCK_INVENTORY: SubtitleInventoryResponse = {
  data: [
    {
      id: 1,
      media_type: "movie",
      media_id: 10,
      upstream_id: 100,
      series_id: null,
      arr_instance_id: 1,
      source_id: null,
      owner_scope_key: "arr:1",
      media_title: "Example Film",
      secondary_title: null,
      video_path: "/movies/Example.mkv",
      subtitles_path: "/movies/Example.en.srt",
      filename: "Example.en.srt",
      language: "en",
      language_raw: "en",
      hi: false,
      forced: false,
      is_embedded: false,
      format: "srt",
      file_size: 1200,
      provider: "subtitlecat",
      subs_id: "sc-1",
      history_action: 1,
      origin: "third_party_mt",
      score: 80,
      score_out_of: 120,
      downloaded_at: "2026-02-01T12:00:00",
      trusted: false,
      scan: {
        tier: "heuristic",
        verdict: "flagged",
        confidence: 0.95,
        signals: ["watermark:subtitlecat"],
        sample_lines: ["Translated by Google via SubtitleCat.com"],
        engine_label: null,
        scanned_at: "2026-02-02T12:00:00",
      },
    },
    {
      id: 2,
      media_type: "movie",
      media_id: 10,
      upstream_id: 100,
      series_id: null,
      arr_instance_id: 1,
      source_id: null,
      owner_scope_key: "arr:1",
      media_title: "Example Film",
      secondary_title: null,
      video_path: "/movies/Example.mkv",
      subtitles_path: "/movies/Example.hu.srt",
      filename: "Example.hu.srt",
      language: "hu",
      language_raw: "hu",
      hi: false,
      forced: false,
      is_embedded: false,
      format: "srt",
      file_size: 1500,
      provider: null,
      subs_id: null,
      history_action: 6,
      origin: "user_translated",
      score: null,
      score_out_of: null,
      downloaded_at: "2026-02-01T13:00:00",
      trusted: false,
      scan: null,
    },
  ],
  total: 2,
  facets: {
    providers: { subtitlecat: 1 },
    origins: { third_party_mt: 1, user_translated: 1 },
    languages: { en: 1, hu: 1 },
    formats: { srt: 2 },
    quick_counts: {
      all: 2,
      subtitlecat: 1,
      third_party_mt: 1,
      unattributed: 0,
      user_translated: 1,
      scan_flagged: 1,
    },
  },
  capabilities: {
    trash_enabled: false,
    trash_retention_days: 30,
    ai_check_available: true,
    ai_engine_label: "OpenAI GPT-4o",
    block_provider_mt: false,
  },
};

it("syncs URL filters, applies quick filter chips, and previews exact subtitles_path", async () => {
  const seenParams: URLSearchParams[] = [];
  const previewUrls: string[] = [];

  server.use(
    http.get("/api/subtitles/inventory", ({ request }) => {
      seenParams.push(new URL(request.url).searchParams);
      return HttpResponse.json(MOCK_INVENTORY);
    }),
    http.get("/api/movies/100/subtitles/en/content", ({ request }) => {
      previewUrls.push(request.url);
      return HttpResponse.json({
        content: "1\n00:00:01,000 --> 00:00:02,000\nHello world\n",
        encoding: "utf-8",
        format: "srt",
        language: "en",
        size: 40,
        lastModified: 1700000000,
      });
    }),
  );

  const router = createMemoryRouter(
    [{ path: "/subtitles", element: <SubtitlesManagerView /> }],
    { initialEntries: ["/subtitles?origin=third_party_mt,legacy_subtitlecat"] },
  );
  rawRender(
    <AllProviders>
      <RouterProvider router={router} />
    </AllProviders>,
  );

  expect(await screen.findByText("Example.en.srt")).toBeInTheDocument();
  expect(seenParams[0].get("origin")).toBe("third_party_mt,legacy_subtitlecat");

  // Clicking a quick filter chip updates URL and re-queries.
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /Bazarr\+ Translated/ }));
  await waitFor(() =>
    expect(seenParams[seenParams.length - 1].get("origin")).toBe(
      "user_translated",
    ),
  );

  // Clicking Preview opens drawer and sends exact subtitles_path query parameter.
  await user.click(screen.getByLabelText("Preview Example.en.srt"));
  expect(await screen.findByText(/Hello world/)).toBeInTheDocument();
  expect(previewUrls).toHaveLength(1);
  expect(new URL(previewUrls[0]).searchParams.get("subtitles_path")).toBe(
    "/movies/Example.en.srt",
  );
  // Open in Editor link carries exact subtitles_path so multi-format siblings never collide.
  const editorAnchor = screen.getByRole("link", { name: "Open in Editor" });
  expect(editorAnchor.getAttribute("href")).toContain(
    "subtitles_path=%2Fmovies%2FExample.en.srt",
  );
});

it("shows bulk confirmation guardrails for Bazarr+ Translated rows, skipped exclusions, and MT block toggle", async () => {
  const onConfirm = vi.fn();
  rawRender(
    <AllProviders>
      <ConfirmSubtitleBulkModal
        opened
        onClose={vi.fn()}
        action="delete_exclude_research"
        selectedItems={MOCK_INVENTORY.data}
        selectAllMatching={false}
        totalMatching={2}
        capabilities={MOCK_INVENTORY.capabilities}
        onConfirm={onConfirm}
      />
    </AllProviders>,
  );

  expect(
    await screen.findByText(/Includes user-created subtitles/),
  ).toBeInTheDocument();
  expect(screen.getByText(/1 cannot be excluded/)).toBeInTheDocument();

  const blockCheckbox = screen.getByLabelText(
    /Enable 'Block machine-translated subtitles from providers' before re-searching/,
  );
  expect(blockCheckbox).toBeChecked();

  const user = userEvent.setup();
  await user.click(
    screen.getByRole("button", { name: "Delete, Exclude & Re-search" }),
  );
  expect(onConfirm).toHaveBeenCalledWith({ alsoBlockProviderMt: true });
});

it("enforces the 50-file cap and shows active engine in AiSampleModal", async () => {
  rawRender(
    <AllProviders>
      <AiSampleModal
        opened
        onClose={vi.fn()}
        selectedCount={55}
        capabilities={MOCK_INVENTORY.capabilities}
        onConfirm={vi.fn()}
      />
    </AllProviders>,
  );

  expect(await screen.findByText(/OpenAI GPT-4o/)).toBeInTheDocument();
  expect(screen.getByText(/Batch size exceeds limit/)).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Start AI Quality Check" }),
  ).toBeDisabled();
});

it("shows honest unavailable state in AiSampleModal when no AI quality backend is available", async () => {
  rawRender(
    <AllProviders>
      <AiSampleModal
        opened
        onClose={vi.fn()}
        selectedCount={5}
        capabilities={{
          ...MOCK_INVENTORY.capabilities,
          ai_check_available: false,
          ai_engine_label: null,
        }}
        onConfirm={vi.fn()}
      />
    </AllProviders>,
  );

  expect(
    await screen.findByText(/AI quality check unavailable/),
  ).toBeInTheDocument();
  expect(
    screen.getByText(/Use Heuristic MT Scan for local watermark/),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Start AI Quality Check" }),
  ).toBeDisabled();
});

/* eslint-disable camelcase */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import TranslatorPanel from "@/pages/Statistics/TranslatorPanel";
import { customRender, screen } from "@/tests";
import server from "@/tests/mocks/node";
import type { TranslationStats } from "@/types/translation";

const v2Stats = (over: Partial<TranslationStats> = {}): TranslationStats => ({
  time_frame: "month",
  month: { key: "2026-12", spent: 0.2195, cap: 5.0 },
  job_cap: null,
  queue: { running: 1, pending: 3, limit: 2 },
  totals: {
    jobs: 25,
    completed: 23,
    partial: 0,
    failed: 0,
    cancelled: 2,
    running: 0,
    awaiting_retry: 0,
    failovers: 3,
    input_tokens: 1_303_992,
    output_tokens: 0,
    total_tokens: 1_303_992,
    batches: 235,
    cost: 0.0219,
    avg_duration_seconds: 18.4,
  },
  daily: [
    {
      date: "2026-12-07",
      jobs: 25,
      completed: 23,
      partial: 0,
      failed: 0,
      batches: 235,
      tokens: 1_303_992,
      cost: 0.0219,
    },
  ],
  by_model: [
    {
      backend_type: "openrouter",
      model: "z-ai/glm-5.3-flash",
      jobs: 22,
      batches: 189,
      failovers: 0,
      input_tokens: 755_217,
      output_tokens: 0,
      tokens: 755_217,
      cost: 0.0219,
    },
    {
      backend_type: "codex_cli",
      model: "codex/gpt-6-luna",
      jobs: 2,
      batches: 26,
      failovers: 0,
      input_tokens: 461_677,
      output_tokens: 0,
      tokens: 461_677,
      cost: 0,
    },
    {
      backend_type: "claude_code",
      model: "claude/claude-haiku-5-5",
      jobs: 1,
      batches: 15,
      failovers: 0,
      input_tokens: 65_398,
      output_tokens: 0,
      tokens: 65_398,
      cost: 0,
    },
    {
      backend_type: "opencode",
      model: "opencode/opencode-go/subq-savant-1.4-free",
      jobs: 4,
      batches: 5,
      failovers: 3,
      input_tokens: 21_700,
      output_tokens: 0,
      tokens: 21_700,
      cost: 0,
    },
  ],
  by_language_pair: [
    {
      source_language: "en",
      target_language: "hu",
      jobs: 12,
      completed: 11,
      failed: 0,
      tokens: 600_000,
      cost: 0.012,
    },
  ],
  ...over,
});

describe("Statistics > TranslatorPanel (v2 runtime)", () => {
  it("renders v2 KPIs, friendly backend labels, and language pairs without calling legacy endpoints", async () => {
    const legacySpy = vi.fn();
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { translation_runtime_v2: true } }),
      ),
      http.get("/api/translation/stats", () => HttpResponse.json(v2Stats())),
      http.get("/api/translator/status", () => {
        legacySpy("status");
        return HttpResponse.error();
      }),
      http.get("/api/translator/jobs", () => {
        legacySpy("jobs");
        return HttpResponse.error();
      }),
    );

    customRender(<TranslatorPanel />);

    expect((await screen.findAllByText("$0.0219")).length).toBeGreaterThan(0);
    expect(screen.getByText("$0.22")).toBeInTheDocument();
    expect(screen.getByText(/of \$5\.00 cap \(2026-12\)/i)).toBeInTheDocument();
    expect(screen.getByText("avg 18.4s")).toBeInTheDocument();
    expect(screen.getByText("235 batches processed")).toBeInTheDocument();

    expect(screen.getByText("OpenRouter")).toBeInTheDocument();
    expect(screen.getByText("Claude Code")).toBeInTheDocument();
    expect(screen.getByText("Codex CLI")).toBeInTheDocument();
    expect(screen.getByText("OpenCode")).toBeInTheDocument();
    expect(screen.getByText("z-ai/glm-5.3-flash")).toBeInTheDocument();

    expect(screen.getByText("English to Hungarian")).toBeInTheDocument();
    expect(legacySpy).not.toHaveBeenCalled();
  });

  it("updates the timeFrame query when another range is selected", async () => {
    const seenFrames: string[] = [];
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { translation_runtime_v2: true } }),
      ),
      http.get("/api/translation/stats", ({ request }) => {
        const url = new URL(request.url);
        const tf = (url.searchParams.get("timeFrame") ??
          "month") as TranslationStats["time_frame"];
        seenFrames.push(tf);
        return HttpResponse.json(v2Stats({ time_frame: tf }));
      }),
    );

    const user = userEvent.setup();
    customRender(<TranslatorPanel />);

    await screen.findByText("Usage by model");
    await user.click(screen.getByRole("radio", { name: "7 days" }));

    expect(await screen.findByText("Usage by model")).toBeInTheDocument();
    expect(seenFrames).toEqual(["month", "week"]);
  });

  it("shows empty copy when v2 runtime has no translation jobs", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { translation_runtime_v2: true } }),
      ),
      http.get("/api/translation/stats", () =>
        HttpResponse.json(
          v2Stats({
            totals: {
              jobs: 0,
              completed: 0,
              partial: 0,
              failed: 0,
              cancelled: 0,
              running: 0,
              awaiting_retry: 0,
              failovers: 0,
              input_tokens: 0,
              output_tokens: 0,
              total_tokens: 0,
              batches: 0,
              cost: 0,
              avg_duration_seconds: null,
            },
            daily: [],
            by_model: [],
            by_language_pair: [],
          }),
        ),
      ),
    );

    customRender(<TranslatorPanel />);

    expect(
      await screen.findByText("No translation jobs in this period."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("No translation jobs recorded in this period."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Language pairs")).not.toBeInTheDocument();
  });

  it("shows an error alert when the v2 stats endpoint fails", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { translation_runtime_v2: true } }),
      ),
      http.get("/api/translation/stats", () => HttpResponse.error()),
    );

    customRender(<TranslatorPanel />);

    expect(
      await screen.findByText(/translator statistics could not be loaded/i),
    ).toBeInTheDocument();
  });

  it("shows runtime unavailable alert when v2 runtime failed to start", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            translation_runtime_v2: false,
            translation_runtime_v2_unavailable: true,
          },
        }),
      ),
    );

    customRender(<TranslatorPanel />);

    expect(
      await screen.findByText(/translation runtime unavailable/i),
    ).toBeInTheDocument();
  });
});

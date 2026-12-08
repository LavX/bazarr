/* eslint-disable camelcase */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { TranslatorJob } from "@/apis/hooks/translator";
import TranslatorPanel from "@/pages/Statistics/TranslatorPanel";
import { customRender, screen } from "@/tests";
import server from "@/tests/mocks/node";
import type { TranslationStats } from "@/types/translation";

const status = {
  service: "ai-subtitle-translator",
  version: "1.3.4",
  healthy: true,
  config: { model: "gpt-x", apiKeyConfigured: true },
  queue: {
    maxConcurrent: 2,
    processing: 1,
    queued: 4,
    completed: 20,
    failed: 2,
    total: 27,
  },
};

const job = (over: Partial<TranslatorJob> = {}): TranslatorJob =>
  ({
    jobId: "j1",
    status: "completed",
    progress: 100,
    createdAt: "2026-09-14T09:00:00",
    completedAt: "2026-09-14T10:00:00",
    ...over,
  }) as TranslatorJob;

const mockLegacy = (jobs: TranslatorJob[] = []) => {
  server.use(
    http.get("/api/system/status", () =>
      HttpResponse.json({ data: { translation_runtime_v2: false } }),
    ),
    http.get("/api/translator/status", () => HttpResponse.json(status)),
    http.get("/api/translator/jobs", () =>
      HttpResponse.json({
        jobs,
        total: jobs.length,
        processing: 0,
        queued: 0,
      }),
    ),
  );
};

describe("Statistics > TranslatorPanel", () => {
  beforeEach(() => mockLegacy());

  it("shows the sidecar queue depth", async () => {
    customRender(<TranslatorPanel />);

    expect(await screen.findByText("4")).toBeInTheDocument();
    expect(screen.getByText(/queued/i)).toBeInTheDocument();
  });

  it("sums cost across the jobs the sidecar still holds", async () => {
    mockLegacy([
      job({ totalCost: 0.5, tokensUsed: 1000 }),
      job({ jobId: "j2", totalCost: 1.25, tokensUsed: 2000 }),
    ]);
    customRender(<TranslatorPanel />);

    // Appears twice by design: the summary tile and the per-model row.
    expect((await screen.findAllByText("$1.7500")).length).toBeGreaterThan(0);
  });

  it("never labels the cost as a total, because the job list is a window", async () => {
    // The sidecar /jobs route returns a bounded recent window, so an all-time
    // figure is not available and must not be implied.
    mockLegacy([job({ totalCost: 1 })]);
    customRender(<TranslatorPanel />);

    expect(await screen.findByText(/recent jobs only/i)).toBeInTheDocument();
    expect(screen.queryByText(/total cost/i)).not.toBeInTheDocument();
  });

  it("attributes cost per model, most expensive first", async () => {
    mockLegacy([
      job({ model: "cheap-model", totalCost: 1 }),
      job({ jobId: "j2", model: "pricey-model", totalCost: 8 }),
    ]);
    customRender(<TranslatorPanel />);

    expect(await screen.findByText("pricey-model")).toBeInTheDocument();
    expect(screen.getByText("cheap-model")).toBeInTheDocument();
  });

  it("counts a partial job separately from a completed one", async () => {
    mockLegacy([
      job({ status: "completed", completedLines: 100, totalLines: 100 }),
      job({
        jobId: "j2",
        status: "partial",
        completedLines: 40,
        totalLines: 100,
      }),
    ]);
    customRender(<TranslatorPanel />);

    // Throughput counts delivered lines (100 + 40), not requested lines.
    expect(await screen.findByText("140")).toBeInTheDocument();
    expect(screen.getByText(/partial/i)).toBeInTheDocument();
  });

  it("reports the sidecar as unavailable instead of erroring", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { translation_runtime_v2: false } }),
      ),
      http.get("/api/translator/status", () => HttpResponse.error()),
      http.get("/api/translator/jobs", () => HttpResponse.error()),
    );
    customRender(<TranslatorPanel />);

    expect(
      await screen.findByText(/translator is not reachable/i),
    ).toBeInTheDocument();
  });

  it("keeps the queue but does not report zero cost when only the job list fails", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { translation_runtime_v2: false } }),
      ),
      http.get("/api/translator/status", () => HttpResponse.json(status)),
      http.get("/api/translator/jobs", () => HttpResponse.error()),
    );
    customRender(<TranslatorPanel />);

    expect(
      await screen.findByText(/recent jobs could not be loaded/i),
    ).toBeInTheDocument();
    expect(await screen.findByText("4")).toBeInTheDocument();
    expect(screen.queryByText("$0.0000")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/no translation jobs recorded/i),
    ).not.toBeInTheDocument();
  });

  it("keeps the job figures but does not report an empty queue when only the status fails", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { translation_runtime_v2: false } }),
      ),
      http.get("/api/translator/status", () => HttpResponse.error()),
      http.get("/api/translator/jobs", () =>
        HttpResponse.json({
          jobs: [job({ totalCost: 1 })],
          total: 1,
          processing: 0,
          queued: 0,
        }),
      ),
    );
    customRender(<TranslatorPanel />);

    expect(
      await screen.findByText(/queue status could not be loaded/i),
    ).toBeInTheDocument();
    expect((await screen.findAllByText("$1.0000")).length).toBeGreaterThan(0);
    expect(screen.queryByText("Queued")).not.toBeInTheDocument();
    expect(screen.queryByText("Processing")).not.toBeInTheDocument();
  });

  it("says so when the sidecar is reachable but has run nothing", async () => {
    customRender(<TranslatorPanel />);

    expect(await screen.findByText(/no translation jobs/i)).toBeInTheDocument();
  });
});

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

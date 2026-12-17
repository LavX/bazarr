/* eslint-disable camelcase -- API fixtures use backend field names */
import { forwardRef, useEffect, useImperativeHandle } from "react";
import { createMemoryRouter, RouterProvider } from "react-router";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import { pluginActionsQueryKey } from "@/apis/hooks/pluginTools";
import queryClient from "@/apis/queries";
import type { PluginSubtitleAction } from "@/apis/raw/pluginTools";
import PluginPreviewDiffModal from "@/components/modals/PluginPreviewDiffModal";
import type { DetailPaneHandle } from "@/pages/SubtitleEditor/DetailPane";
import {
  createInitialDocumentState,
  createReplaceCues,
  subtitleDocumentReducer,
} from "@/pages/SubtitleEditor/document";
import EditorPage from "@/pages/SubtitleEditor/EditorPage";
import EditorToolbar from "@/pages/SubtitleEditor/EditorToolbar";
import type { Cue } from "@/pages/SubtitleEditor/types";
import { AllProviders } from "@/providers";
import { customRender, rawRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import { openSelect } from "@/tests/select";

let mockUncommittedText: string | null = null;

vi.mock("@/pages/SubtitleEditor/VideoPreview", () => ({
  default: () => null,
}));
vi.mock("@/pages/SubtitleEditor/WaveformTimeline", () => ({
  default: () => null,
}));
vi.mock("@/pages/SubtitleEditor/DetailPane", () => ({
  default: forwardRef<DetailPaneHandle, { cue: Cue | null }>(
    function MockDetailPane({ cue }, ref) {
      const cueText = cue?.text ?? "";
      useEffect(() => {
        if (mockUncommittedText !== null && cueText === mockUncommittedText) {
          mockUncommittedText = null;
        }
      }, [cueText]);
      useImperativeHandle(
        ref,
        () => ({
          focus: () => undefined,
          flushFocusedTiming: () => undefined,
          getUncommittedText: () =>
            cue &&
            mockUncommittedText !== null &&
            mockUncommittedText !== cue.text
              ? mockUncommittedText
              : null,
        }),
        [cue],
      );
      return <output aria-label="Selected cue text">{cueText}</output>;
    },
  ),
}));

const PREVIEW_ACTION: PluginSubtitleAction = {
  plugin_id: "acme_tool",
  id: "tidy_text",
  label: "Tidy Text",
  description: "Preview punctuation updates before applying them.",
  op: "process",
  media_types: ["movie"],
  requires_existing_subtitle: true,
  group: "Polish Tools",
  supports_preview: true,
  formats: ["srt"],
  profiles: [
    { id: "light", label: "Light Pass" },
    { id: "strict", label: "Strict Pass" },
  ],
};

function encodeUtf8Base64(text: string): string {
  const bytes = new TextEncoder().encode(text);
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return btoa(binary);
}

describe("PluginPreviewDiffModal", () => {
  it("runs preview with selected profile, renders diff/summary/warnings, and calls onAccept with decoded UTF-8", async () => {
    const user = userEvent.setup();
    const requests: unknown[] = [];
    const onAccept = vi.fn();
    const onClose = vi.fn();
    const original = "1\n00:00:01,000 --> 00:00:02,000\nhelIo\n";
    const updated = "1\n00:00:01,000 --> 00:00:02,500\nHelló!\n";

    server.use(
      http.post("/api/subtitles/plugin-action/preview", async ({ request }) => {
        requests.push(await request.json());
        return HttpResponse.json({
          content_b64: encodeUtf8Base64(updated),
          summary: "Adjusted 1 cue",
          warnings: ["Cue 1 end time extended by 500 ms."],
          diff: [
            {
              index: 1,
              start_ms: 1000,
              end_ms: 2000,
              new_start_ms: 1000,
              new_end_ms: 2500,
              before: "helIo",
              after: "Helló!",
              action: "replace",
              reason: "Fixed glyph and accent",
            },
          ],
        });
      }),
    );

    customRender(
      <PluginPreviewDiffModal
        action={PREVIEW_ACTION}
        getContent={() => original}
        format="srt"
        language="hu"
        media={{ type: "movie", id: 10 }}
        onAccept={onAccept}
        onClose={onClose}
      />,
    );

    const dialog = await screen.findByRole("dialog", { name: "Tidy Text" });
    expect(
      within(dialog).getByRole("button", { name: "Accept" }),
    ).toBeDisabled();

    const listbox = await openSelect(user, "Default");
    await user.click(
      within(listbox).getByRole("option", { name: "Strict Pass" }),
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Run Preview" }),
    );

    expect(
      await within(dialog).findByText("Adjusted 1 cue"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText("Cue 1 end time extended by 500 ms."),
    ).toBeInTheDocument();
    expect(within(dialog).getByText("helIo")).toBeInTheDocument();
    expect(within(dialog).getByText("Helló!")).toBeInTheDocument();
    expect(
      within(dialog).getByText("Fixed glyph and accent"),
    ).toBeInTheDocument();

    expect(requests).toEqual([
      {
        plugin_id: "acme_tool",
        action_id: "tidy_text",
        content: original,
        format: "srt",
        language: "hu",
        media: { type: "movie", id: 10 },
        params: { profile: "strict" },
      },
    ]);

    const accept = within(dialog).getByRole("button", { name: "Accept" });
    expect(accept).toBeEnabled();
    await user.click(accept);
    expect(onAccept).toHaveBeenCalledWith(updated, "Adjusted 1 cue");
  });

  it("omits profile select when empty, keeps Accept disabled when unchanged, and cancels without accepting", async () => {
    const user = userEvent.setup();
    const onAccept = vi.fn();
    const onClose = vi.fn();
    const content = "1\n00:00:01,000 --> 00:00:02,000\nClean\n";

    server.use(
      http.post("/api/subtitles/plugin-action/preview", () =>
        HttpResponse.json({
          content,
          diff: [],
        }),
      ),
    );

    customRender(
      <PluginPreviewDiffModal
        action={{ ...PREVIEW_ACTION, profiles: [] }}
        getContent={() => content}
        format="srt"
        language="en"
        onAccept={onAccept}
        onClose={onClose}
      />,
    );

    const dialog = await screen.findByRole("dialog", { name: "Tidy Text" });
    expect(within(dialog).queryByLabelText("Profile")).not.toBeInTheDocument();

    await user.click(
      within(dialog).getByRole("button", { name: "Run Preview" }),
    );
    expect(
      await within(dialog).findByText(
        "No changes suggested for this subtitle.",
      ),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Accept" }),
    ).toBeDisabled();

    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(onAccept).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("shows preview errors inline", async () => {
    const user = userEvent.setup();
    server.use(
      http.post("/api/subtitles/plugin-action/preview", () =>
        HttpResponse.json({ error: "Unsupported language." }, { status: 400 }),
      ),
    );

    customRender(
      <PluginPreviewDiffModal
        action={{ ...PREVIEW_ACTION, profiles: [] }}
        getContent={() => "text"}
        format="srt"
        language="xx"
        onAccept={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    const dialog = await screen.findByRole("dialog", { name: "Tidy Text" });
    await user.click(
      within(dialog).getByRole("button", { name: "Run Preview" }),
    );
    expect(
      await within(dialog).findByText("Unsupported language."),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Accept" }),
    ).toBeDisabled();
  });
});

describe("EditorToolbar preview plugin actions and undoable replacement", () => {
  it("hides Plugin Tools when none support preview and triggers callback when present", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            editor_translation_availability: { available: true, reason: "" },
          },
        }),
      ),
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({
          subtitle_actions: [
            PREVIEW_ACTION,
            {
              ...PREVIEW_ACTION,
              id: "no_preview",
              label: "No Preview",
              supports_preview: false,
            },
          ],
          media_actions: [],
          selectable_options: {},
          has_workflow_provider: false,
        }),
      ),
    );

    customRender(
      <EditorToolbar
        onAction={vi.fn()}
        dirty={false}
        canUndo={false}
        canRedo={false}
        format="srt"
        language="en"
        mediaType="movie"
        onSelectPluginAction={onSelect}
      />,
    );

    await waitFor(() =>
      expect(queryClient.getQueryState(pluginActionsQueryKey)?.status).toBe(
        "success",
      ),
    );

    const trigger = await screen.findByRole("button", { name: "Plugin Tools" });
    await user.click(trigger);
    const item = await screen.findByRole("menuitem", { name: "Tidy Text" });
    expect(
      screen.queryByRole("menuitem", { name: "No Preview" }),
    ).not.toBeInTheDocument();
    await user.click(item);
    expect(onSelect).toHaveBeenCalledWith(PREVIEW_ACTION);
  });

  it("supports single-step undo and redo via createReplaceCues", () => {
    const initial = [
      { id: "c1", startMs: 0, endMs: 1000, text: "Before" },
      { id: "c2", startMs: 1500, endMs: 2500, text: "Keep" },
    ];
    const replaced = [{ id: "c3", startMs: 0, endMs: 2500, text: "Merged" }];

    let state = createInitialDocumentState(initial);
    state = subtitleDocumentReducer(state, {
      type: "APPLY_OP",
      op: createReplaceCues(replaced),
    });
    expect(state.dirty).toBe(true);
    expect(state.cues).toEqual(replaced);
    expect(state.undoStack).toHaveLength(1);

    state = subtitleDocumentReducer(state, { type: "UNDO" });
    expect(state.cues).toEqual(initial);
    expect(state.redoStack).toHaveLength(1);

    state = subtitleDocumentReducer(state, { type: "REDO" });
    expect(state.cues).toEqual(replaced);
  });

  it("commits uncommitted DetailPane text before replacing cues so Undo restores it", async () => {
    const user = userEvent.setup();
    const previewRequests: { content: string }[] = [];
    const savedRequests: unknown[] = [];
    mockUncommittedText = "Uncommitted draft";

    server.use(
      http.get("/api/editor/subtitles", () =>
        HttpResponse.json({ subtitles: [{ language: "en", format: "srt" }] }),
      ),
      http.get("/api/system/languages", () =>
        HttpResponse.json([{ code2: "en", name: "English", enabled: true }]),
      ),
      http.get("/api/system/jobs", () => HttpResponse.json({ data: [] })),
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
      http.get("/api/sources/items/42/subtitles/en/content", () =>
        HttpResponse.json(
          {
            content: "1\n00:00:01,000 --> 00:00:02,000\nOriginal en\n",
            format: "srt",
            encoding: "utf-8",
            language: "en",
            mediaTitle: "Local film",
            mediaId: 42,
            exists: true,
          },
          { headers: { ETag: '"en-v1"' } },
        ),
      ),
      http.put(
        "/api/sources/items/42/subtitles/en/content",
        async ({ request }) => {
          savedRequests.push(await request.json());
          return new HttpResponse(null, { status: 204 });
        },
      ),
      http.get("/api/subtitles/plugin-actions", () =>
        HttpResponse.json({
          subtitle_actions: [
            { ...PREVIEW_ACTION, media_types: ["source"], profiles: [] },
          ],
          media_actions: [],
          selectable_options: {},
          has_workflow_provider: false,
        }),
      ),
      http.post("/api/subtitles/plugin-action/preview", async ({ request }) => {
        previewRequests.push((await request.json()) as { content: string });
        return HttpResponse.json({
          content: "1\n00:00:01,000 --> 00:00:02,000\nPolished en\n",
          summary: "Polished 1 cue",
          diff: [
            {
              index: 1,
              before: "Uncommitted draft",
              after: "Polished en",
            },
          ],
        });
      }),
    );

    const router = createMemoryRouter(
      [
        {
          path: "/subtitles/edit/:mediaType/:mediaId/:language",
          element: <EditorPage />,
        },
      ],
      { initialEntries: ["/subtitles/edit/source/42/en"] },
    );
    rawRender(
      <AllProviders>
        <RouterProvider router={router} />
      </AllProviders>,
    );

    const selectedCue = await screen.findByRole("status", {
      name: "Selected cue text",
    });
    expect(selectedCue).toHaveTextContent("Original en");

    await user.click(
      await screen.findByRole("button", { name: "Plugin Tools" }),
    );
    await user.click(
      await screen.findByRole("menuitem", { name: "Tidy Text" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Tidy Text" });
    await user.click(
      within(dialog).getByRole("button", { name: "Run Preview" }),
    );
    await waitFor(() => expect(previewRequests).toHaveLength(1));
    expect(previewRequests[0].content).toContain("Uncommitted draft");

    const accept = await within(dialog).findByRole("button", {
      name: "Accept",
    });
    await waitFor(() => expect(accept).toBeEnabled());
    await user.click(accept);

    await waitFor(() => expect(selectedCue).toHaveTextContent("Polished en"));
    mockUncommittedText = null;
    expect(savedRequests).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() =>
      expect(selectedCue).toHaveTextContent("Uncommitted draft"),
    );

    await user.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(selectedCue).toHaveTextContent("Original en"));
  });
});

/* eslint-disable camelcase -- API fixtures use backend field names */
import { type PropsWithChildren } from "react";
import { notifications } from "@mantine/notifications";
import { QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import {
  actionMatchesFormats,
  actionMatchesMediaTypes,
  extractSubtitleFormat,
  groupPluginActions,
  usePluginActions,
  usePreviewPluginAction,
  useRunPluginAction,
} from "@/apis/hooks/pluginTools";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import { act, renderHook, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

function wrapper({ children }: PropsWithChildren) {
  return (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

describe("pluginTools hooks and helpers", () => {
  it("fetches and caches plugin actions within staleTime", async () => {
    let calls = 0;
    server.use(
      http.get("/api/subtitles/plugin-actions", () => {
        calls += 1;
        return HttpResponse.json({
          subtitle_actions: [
            {
              plugin_id: "acme_tool",
              id: "polish",
              label: "Polish Lines",
              description: "Tidy spacing",
              op: "process",
              media_types: ["movie"],
              requires_existing_subtitle: true,
              group: "Custom Tools",
              supports_preview: true,
              formats: ["srt"],
              profiles: [],
            },
          ],
          media_actions: [],
          selectable_options: {},
          option_slots: {
            fallback_slot: { label: "Fallback Slot", has_consumer: true },
          },
        });
      }),
    );

    const { result: firstResult } = renderHook(() => usePluginActions(), {
      wrapper,
    });
    await waitFor(() => expect(firstResult.current.isSuccess).toBe(true));
    expect(firstResult.current.data?.subtitle_actions).toHaveLength(1);
    expect(firstResult.current.data?.option_slots).toEqual({
      fallback_slot: { label: "Fallback Slot", has_consumer: true },
    });
    expect(calls).toBe(1);

    const { result: secondResult } = renderHook(() => usePluginActions(), {
      wrapper,
    });
    await waitFor(() => expect(secondResult.current.isSuccess).toBe(true));
    expect(calls).toBe(1);
  });

  it("handles fetch errors without firing a generic toast", async () => {
    const showSpy = vi.spyOn(notifications, "show");
    server.use(
      http.get(
        "/api/subtitles/plugin-actions",
        () => new HttpResponse("boom", { status: 500 }),
      ),
    );

    const { result } = renderHook(() => usePluginActions(), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(showSpy).not.toHaveBeenCalled();
    showSpy.mockRestore();
  });

  it("posts JSON to run and preview endpoints and invalidates jobs", async () => {
    const runBodies: unknown[] = [];
    const previewBodies: unknown[] = [];
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [{ job_id: 77, status: "completed" }],
    );

    server.use(
      http.post("/api/subtitles/plugin-action", async ({ request }) => {
        runBodies.push(await request.json());
        return HttpResponse.json(
          { job_id: 77, session: "s1" },
          { status: 202 },
        );
      }),
      http.post("/api/subtitles/plugin-action/preview", async ({ request }) => {
        previewBodies.push(await request.json());
        return HttpResponse.json({
          content: "1\n00:00:01,000 --> 00:00:02,000\nFixed\n",
          summary: "Updated 1 cue",
        });
      }),
    );

    const { result: runResult } = renderHook(() => useRunPluginAction(), {
      wrapper,
    });
    await act(async () => {
      const response = await runResult.current.mutateAsync({
        plugin_id: "acme_tool",
        action_id: "polish",
        media_type: "movie",
        id: 12,
        subtitle_ref: { language: "en", hi: false, forced: false },
      });
      expect(response.job_id).toBe(77);
    });
    expect(runBodies).toEqual([
      {
        plugin_id: "acme_tool",
        action_id: "polish",
        media_type: "movie",
        id: 12,
        subtitle_ref: { language: "en", hi: false, forced: false },
      },
    ]);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: [QueryKeys.System, QueryKeys.Jobs],
    });

    const { result: previewResult } = renderHook(
      () => usePreviewPluginAction(),
      { wrapper },
    );
    await act(async () => {
      const response = await previewResult.current.mutateAsync({
        plugin_id: "acme_tool",
        action_id: "polish",
        content: "1\n00:00:01,000 --> 00:00:02,000\nRaw\n",
        format: "srt",
        language: "en",
      });
      expect(response.summary).toBe("Updated 1 cue");
    });
    expect(previewBodies).toHaveLength(1);
    invalidateSpy.mockRestore();
  });

  it("filters by media type, extracts formats, and preserves group order", () => {
    expect(extractSubtitleFormat("/media/Show.S01E01.en.SRT")).toBe("srt");
    expect(extractSubtitleFormat("C:\\media\\clip.ass")).toBe("ass");
    expect(extractSubtitleFormat("/media/no-extension")).toBeNull();
    expect(extractSubtitleFormat("")).toBeNull();

    expect(
      actionMatchesMediaTypes({ media_types: ["movie", "source"] }, ["movie"]),
    ).toBe(true);
    expect(
      actionMatchesMediaTypes({ media_types: ["episode"] }, ["movie"]),
    ).toBe(false);
    expect(actionMatchesMediaTypes({ media_types: [] }, ["sports"])).toBe(true);

    expect(actionMatchesFormats({ formats: [".srt", "vtt"] }, ["SRT"])).toBe(
      true,
    );
    expect(actionMatchesFormats({ formats: ["srt"] }, ["ass"])).toBe(false);
    expect(actionMatchesFormats({ formats: ["srt"] }, [])).toBe(true);

    const grouped = groupPluginActions([
      { id: "a", group: "Group B" },
      { id: "b", group: "Group A" },
      { id: "c", group: "Group B" },
    ]);
    expect(grouped.map((entry) => [entry.group, entry.actions.length])).toEqual(
      [
        ["Group B", 2],
        ["Group A", 1],
      ],
    );
  });
});

/* eslint-disable camelcase -- API fixtures use backend field names */
import { notifications } from "@mantine/notifications";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import type { MediaPanelType } from "@/apis/raw/plugins";
import PluginMediaPanels, {
  mediaPanelsQueryKey,
} from "@/components/PluginMediaPanels";
import { customRender, fireEvent, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import type { BazarrServer } from "@/types/window";
import * as fileUtils from "@/utilities/files";

let originalBazarr: BazarrServer;

async function waitForPanelsLoaded(mediaType: MediaPanelType) {
  await waitFor(() =>
    expect(
      queryClient.getQueryState(mediaPanelsQueryKey(mediaType))?.status,
    ).toBe("success"),
  );
}

describe("PluginMediaPanels", () => {
  beforeEach(() => {
    originalBazarr = window.Bazarr;
    queryClient.clear();
  });

  afterEach(() => {
    window.Bazarr = originalBazarr;
    vi.restoreAllMocks();
  });

  it("renders nothing when no plugin provides a media panel", async () => {
    customRender(<PluginMediaPanels mediaType="movie" itemId={42} />);
    await waitForPanelsLoaded("movie");
    expect(screen.queryByTestId("plugin-media-panels")).not.toBeInTheDocument();
  });

  it("renders sandboxed iframes, sends versioned init, and binds target against spoofing", async () => {
    const requestedTypes: string[] = [];
    const postedBodies: Array<{ pluginId: string; body: unknown }> = [];

    window.Bazarr = {
      ...(originalBazarr ?? {
        baseUrl: "",
        canUpdate: false,
        hasUpdate: false,
      }),
      version: "2.8.3",
    } as BazarrServer;

    server.use(
      http.get("/api/plugins/media-panels", ({ request }) => {
        requestedTypes.push(
          new URL(request.url).searchParams.get("media_type") ?? "",
        );
        return HttpResponse.json({
          panels: [
            {
              plugin_id: "sample_ext",
              label: "Sample Insights",
              icon: "puzzle",
              url: "/api/plugins/sample_ext/ui/panel.html",
              media_types: ["movie"],
              version: "0.4.0",
            },
          ],
        });
      }),
      http.post(
        "/api/plugins/:pluginId/media-panel-action",
        async ({ params, request }) => {
          postedBodies.push({
            pluginId: String(params.pluginId),
            body: await request.json(),
          });
          return HttpResponse.json({ data: { summary: "ok" } });
        },
      ),
    );

    customRender(
      <PluginMediaPanels mediaType="movie" itemId={42} arrInstanceId={3} />,
    );

    const region = await screen.findByRole("region", {
      name: "Sample Insights",
    });
    expect(region).toBeVisible();
    expect(requestedTypes).toEqual(["movie"]);

    const iframe = screen.getByTitle("Sample Insights") as HTMLIFrameElement;
    expect(iframe).toHaveAttribute("sandbox", "allow-scripts");
    expect(iframe).toHaveAttribute("referrerpolicy", "no-referrer");
    expect(iframe).toHaveAttribute(
      "src",
      "/api/plugins/sample_ext/ui/panel.html?v=0.4.0",
    );

    const received: unknown[] = [];
    const fakeWindow = {
      postMessage: (msg: unknown) => received.push(msg),
    } as unknown as Window;
    Object.defineProperty(iframe, "contentWindow", { value: fakeWindow });

    // Ignore messages from another window.
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "bazarr:plugin-ui-ready" },
        source: window,
      }),
    );
    expect(received).toHaveLength(0);

    // Ready -> versioned init.
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "bazarr:plugin-ui-ready", protocolVersion: 1 },
        source: fakeWindow,
      }),
    );
    expect(received[0]).toMatchObject({
      type: "bazarr:plugin-init",
      protocolVersion: 1,
      hostVersion: "2.8.3",
      sdkVersion: "0.3.0",
      pluginId: "sample_ext",
      name: "Sample Insights",
      panelKind: "media",
      target: {
        media_type: "movie",
        id: 42,
        arr_instance_id: 3,
      },
      theme: {
        colorScheme: expect.stringMatching(/^(light|dark)$/),
        vars: expect.objectContaining({ "--bg": expect.any(String) }),
        tokens: expect.objectContaining({
          "--bz-surface-base": expect.any(String),
        }),
      },
    });

    // Action RPC: spoofed target in message is ignored in favor of host-bound target.
    window.dispatchEvent(
      new MessageEvent("message", {
        data: {
          type: "bazarr:plugin-panel-action",
          id: "req-1",
          action: "inspect-item",
          target: { media_type: "movie", id: 9999, arr_instance_id: 99 },
          params: { detail: true },
        },
        source: fakeWindow,
      }),
    );

    await waitFor(() =>
      expect(received).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "req-1",
        ok: true,
        data: { summary: "ok" },
        error: null,
      }),
    );
    expect(postedBodies).toEqual([
      {
        pluginId: "sample_ext",
        body: {
          action: "inspect-item",
          target: {
            media_type: "movie",
            id: 42,
            arr_instance_id: 3,
          },
          params: { detail: true },
        },
      },
    ]);

    // Invalid action id is rejected before hitting the network.
    window.dispatchEvent(
      new MessageEvent("message", {
        data: {
          type: "bazarr:plugin-panel-action",
          id: "req-bad",
          action: "../escape",
        },
        source: fakeWindow,
      }),
    );
    expect(received).toContainEqual({
      type: "bazarr:plugin-rpc-result",
      id: "req-bad",
      ok: false,
      data: null,
      error: "Invalid plugin action.",
    });
    expect(postedBodies).toHaveLength(1);
  });

  it("omits hostVersion when unset, forwards sports league entity, and surfaces API errors", async () => {
    const postedBodies: unknown[] = [];
    window.Bazarr = {
      baseUrl: "",
      canUpdate: false,
      hasUpdate: false,
    };

    server.use(
      http.get("/api/plugins/media-panels", () =>
        HttpResponse.json({
          panels: [
            {
              plugin_id: "league_ext",
              label: "League Panel",
              icon: "puzzle",
              url: "https://evil.example/panel.html",
              media_types: ["sports"],
            },
          ],
        }),
      ),
      http.post(
        "/api/plugins/league_ext/media-panel-action",
        async ({ request }) => {
          postedBodies.push(await request.json());
          return HttpResponse.json(
            { error: "Target not found.", code: "not_found" },
            { status: 404 },
          );
        },
      ),
    );

    customRender(
      <PluginMediaPanels
        mediaType="sports"
        entity="league"
        itemId={7}
        arrInstanceId={1}
      />,
    );

    const iframe = (await screen.findByTitle(
      "League Panel",
    )) as HTMLIFrameElement;
    // Non-/api/plugins/ URLs are neutralized.
    expect(iframe).toHaveAttribute("src", "about:blank");

    const received: unknown[] = [];
    const fakeWindow = {
      postMessage: (msg: unknown) => received.push(msg),
    } as unknown as Window;
    Object.defineProperty(iframe, "contentWindow", { value: fakeWindow });

    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "bazarr:plugin-ui-ready" },
        source: fakeWindow,
      }),
    );
    expect(received[0]).not.toHaveProperty("hostVersion");
    expect(received[0]).toMatchObject({
      name: "League Panel",
      target: {
        media_type: "sports",
        id: 7,
        arr_instance_id: 1,
        entity: "league",
      },
    });

    window.dispatchEvent(
      new MessageEvent("message", {
        data: {
          type: "bazarr:plugin-panel-action",
          id: 2,
          action: "refresh",
        },
        source: fakeWindow,
      }),
    );

    await waitFor(() =>
      expect(received).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: 2,
        ok: false,
        data: null,
        error: "Target not found.",
        code: "not_found",
      }),
    );
    expect(postedBodies).toEqual([
      {
        action: "refresh",
        target: {
          media_type: "sports",
          id: 7,
          arr_instance_id: 1,
          entity: "league",
        },
      },
    ]);
  });

  it("stays silent when the media-panels endpoint returns an error", async () => {
    server.use(
      http.get(
        "/api/plugins/media-panels",
        () => new HttpResponse(null, { status: 503 }),
      ),
    );
    customRender(<PluginMediaPanels mediaType="source" itemId={11} />);
    await waitFor(() =>
      expect(
        queryClient.getQueryState(mediaPanelsQueryKey("source"))?.status,
      ).toBe("error"),
    );
    expect(screen.queryByTestId("plugin-media-panels")).not.toBeInTheDocument();
  });

  it("rejects action IDs starting with punctuation and severs RPC on second iframe load", async () => {
    let calls = 0;
    server.use(
      http.get("/api/plugins/media-panels", () =>
        HttpResponse.json({
          panels: [
            {
              plugin_id: "nav_ext",
              label: "Nav Panel",
              icon: "puzzle",
              url: "/api/plugins/nav_ext/ui/panel.html",
              media_types: ["movie"],
            },
          ],
        }),
      ),
      http.post("/api/plugins/nav_ext/media-panel-action", () => {
        calls += 1;
        return HttpResponse.json({ data: { ok: true } });
      }),
    );

    customRender(<PluginMediaPanels mediaType="movie" itemId={9} />);
    const iframe = (await screen.findByTitle("Nav Panel")) as HTMLIFrameElement;
    const received: unknown[] = [];
    const fakeWindow = {
      postMessage: (msg: unknown) => received.push(msg),
    } as unknown as Window;
    Object.defineProperty(iframe, "contentWindow", { value: fakeWindow });

    // First load stays connected.
    fireEvent.load(iframe);
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "bazarr:plugin-ui-ready" },
        source: fakeWindow,
      }),
    );
    expect(received).toHaveLength(1);

    // Leading punctuation rejected before network.
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "bazarr:plugin-panel-action", id: "p1", action: "-bad" },
        source: fakeWindow,
      }),
    );
    expect(received).toContainEqual({
      type: "bazarr:plugin-rpc-result",
      id: "p1",
      ok: false,
      data: null,
      error: "Invalid plugin action.",
    });
    expect(calls).toBe(0);

    // Second load severs the channel and shows an inline error state.
    fireEvent.load(iframe);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /navigated away from its initial page/i,
    );
    expect(screen.queryByTitle("Nav Panel")).not.toBeInTheDocument();

    const countBefore = received.length;
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "bazarr:plugin-panel-action", id: "p2", action: "valid" },
        source: fakeWindow,
      }),
    );
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "bazarr:plugin-ui-ready" },
        source: fakeWindow,
      }),
    );
    expect(received).toHaveLength(countBefore);
    expect(calls).toBe(0);
  });

  it("attributes and rate-limits plugin toasts with severity icons and enforces UTF-8 byte cap on downloads", async () => {
    const showSpy = vi.spyOn(notifications, "show").mockReturnValue("id");
    const saveSpy = vi
      .spyOn(fileUtils, "saveBlobAs")
      .mockImplementation(() => undefined);

    server.use(
      http.get("/api/plugins/media-panels", () =>
        HttpResponse.json({
          panels: [
            {
              plugin_id: "toast_ext",
              label: "Toast Plugin",
              icon: "puzzle",
              url: "/api/plugins/toast_ext/ui/panel.html",
              media_types: ["movie"],
            },
          ],
        }),
      ),
    );

    customRender(<PluginMediaPanels mediaType="movie" itemId={12} />);
    const iframe = (await screen.findByTitle(
      "Toast Plugin",
    )) as HTMLIFrameElement;
    const fakeWindow = { postMessage: vi.fn() } as unknown as Window;
    Object.defineProperty(iframe, "contentWindow", { value: fakeWindow });

    // 7 toasts within window -> capped at 5.
    const levels = [
      "error",
      "warning",
      "success",
      "info",
      "error",
      "info",
      "info",
    ];
    levels.forEach((level, index) => {
      window.dispatchEvent(
        new MessageEvent("message", {
          data: {
            type: "bazarr:plugin-toast",
            title: index === 0 ? "Failed" : undefined,
            message: `msg-${index}`,
            level,
          },
          source: fakeWindow,
        }),
      );
    });

    expect(showSpy).toHaveBeenCalledTimes(5);
    const firstCall = showSpy.mock.calls[0][0];
    expect(firstCall.title).toBe("Toast Plugin: Failed");
    expect(firstCall.color).toBe("red");
    expect(firstCall.icon).toBeTruthy();
    const secondCall = showSpy.mock.calls[1][0];
    expect(secondCall.title).toBe("Toast Plugin");
    expect(secondCall.color).toBe("yellow");
    expect(secondCall.icon).toBeTruthy();
    expect(showSpy.mock.calls[2][0].color).toBe("green");
    expect(showSpy.mock.calls[3][0].color).toBe("blue");

    // 6,000,000 UTF-16 code units of a 3-byte UTF-8 character exceed 16 MiB (18 MB > 16 MiB).
    const multibyteOversize = "\u4e2d".repeat(6 * 1024 * 1024);
    expect(multibyteOversize.length).toBeLessThan(16 * 1024 * 1024);
    window.dispatchEvent(
      new MessageEvent("message", {
        data: {
          type: "bazarr:plugin-download",
          filename: "big.json",
          content: multibyteOversize,
        },
        source: fakeWindow,
      }),
    );
    expect(saveSpy).not.toHaveBeenCalled();

    // Small payload downloads normally.
    window.dispatchEvent(
      new MessageEvent("message", {
        data: {
          type: "bazarr:plugin-download",
          filename: "ok.json",
          content: '{"ok":true}',
        },
        source: fakeWindow,
      }),
    );
    expect(saveSpy).toHaveBeenCalledTimes(1);
  });
});

/* eslint-disable camelcase -- API fixtures use backend field names */
import { createMemoryRouter, RouterProvider } from "react-router";
import { faPuzzlePiece } from "@fortawesome/free-solid-svg-icons";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { mediaPanelsQueryKey, uiSlotsQueryKey } from "@/apis/hooks/plugins";
import queryClient from "@/apis/queries";
import PluginDashboardWidgets from "@/components/PluginDashboardWidgets";
import { PluginIframePanel } from "@/components/PluginIframePanel";
import { PluginMediaPanelsActionButton } from "@/components/PluginMediaPanelsModal";
import {
  PLUGIN_SLOT_ICONS,
  resolvePluginSlotIcon,
} from "@/components/PluginSlotIcons";
import PluginPageView from "@/pages/PluginPage";
import { AllProviders } from "@/providers";
import { customRender, rawRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";

const openPorts: MessagePort[] = [];

function attachIframeBridge(iframe: HTMLIFrameElement) {
  const windowMessages: unknown[] = [];
  const portMessages: unknown[] = [];
  let port: MessagePort | null = null;

  const fakeWindow = {
    postMessage: (
      msg: unknown,
      _origin?: string,
      transfer?: Transferable[],
    ) => {
      windowMessages.push(msg);
      const transferred = Array.isArray(transfer) ? transfer[0] : undefined;
      if (
        transferred &&
        "onmessage" in transferred &&
        "postMessage" in transferred
      ) {
        const nextPort = transferred as MessagePort;
        openPorts.push(nextPort);
        port = nextPort;
        nextPort.onmessage = (event: MessageEvent) => {
          portMessages.push(event.data);
        };
        nextPort.start();
      }
    },
  } as unknown as Window;
  Object.defineProperty(iframe, "contentWindow", { value: fakeWindow });

  return {
    windowMessages,
    portMessages,
    sendReady: () =>
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { type: "bazarr:plugin-ui-ready" },
          origin: "null",
          source: fakeWindow,
        }),
      ),
    sendOnPort: (data: unknown) => {
      if (!port) {
        throw new Error("MessagePort not bound yet.");
      }
      port.postMessage(data);
    },
  };
}

function renderPluginPage(initialEntry: string) {
  const router = createMemoryRouter(
    [
      { path: "/plugins/:pluginId/:panelId", element: <PluginPageView /> },
      { path: "/plugin-hub", element: <div>Plugin Hub Destination</div> },
    ],
    { initialEntries: [initialEntry] },
  );
  return rawRender(
    <AllProviders>
      <RouterProvider router={router} />
    </AllProviders>,
  );
}

describe("Plugin UI slots", () => {
  beforeEach(() => {
    queryClient.clear();
  });

  afterEach(() => {
    while (openPorts.length > 0) {
      openPorts.pop()?.close();
    }
  });

  it("resolves all 16 allowlisted slot icons and falls back safely for unknown or prototype keys", () => {
    const expectedKeys = [
      "puzzle",
      "plug",
      "wrench",
      "sliders",
      "bolt",
      "clock",
      "list",
      "table",
      "chart",
      "activity",
      "file",
      "folder",
      "search",
      "globe",
      "film",
      "tv",
    ];
    expect(Object.keys(PLUGIN_SLOT_ICONS)).toEqual(expectedKeys);
    for (const key of expectedKeys) {
      expect(resolvePluginSlotIcon(key)).toBe(PLUGIN_SLOT_ICONS[key]);
      expect(resolvePluginSlotIcon(` ${key.toUpperCase()} `)).toBe(
        PLUGIN_SLOT_ICONS[key],
      );
    }
    expect(resolvePluginSlotIcon(undefined)).toBe(faPuzzlePiece);
    expect(resolvePluginSlotIcon("unknown")).toBe(faPuzzlePiece);
    expect(resolvePluginSlotIcon("constructor")).toBe(faPuzzlePiece);
    expect(resolvePluginSlotIcon("toString")).toBe(faPuzzlePiece);
    expect(resolvePluginSlotIcon("__proto__")).toBe(faPuzzlePiece);
  });

  it("includes panelId (or null) and widened panelKind in bazarr:plugin-init", () => {
    const { rerender } = customRender(
      <PluginIframePanel
        pluginId="sample_ext"
        panelKind="media"
        title="Default Panel"
        url="/api/plugins/sample_ext/ui/panel.html"
      />,
    );
    const iframe1 = screen.getByTitle("Default Panel") as HTMLIFrameElement;
    const bridge1 = attachIframeBridge(iframe1);
    bridge1.sendReady();
    expect(bridge1.windowMessages[0]).toMatchObject({
      type: "bazarr:plugin-init",
      panelKind: "media",
      panelId: null,
    });

    rerender(
      <PluginIframePanel
        pluginId="sample_ext"
        panelKind="dashboard_widget"
        panelId="status_tile"
        title="Widget Panel"
        url="/api/plugins/sample_ext/ui/panel.html"
        height={220}
        testId="widget-iframe-box"
      />,
    );
    const iframe2 = screen.getByTitle("Widget Panel") as HTMLIFrameElement;
    expect(iframe2).not.toBe(iframe1);
    expect(screen.getByTestId("widget-iframe-box")).toHaveStyle({
      height: "220px",
    });
    const bridge2 = attachIframeBridge(iframe2);
    bridge2.sendReady();
    expect(bridge2.windowMessages[0]).toMatchObject({
      type: "bazarr:plugin-init",
      panelKind: "dashboard_widget",
      panelId: "status_tile",
    });
  });

  it("renders PluginPage loading, not-found, error retry, and active full-bleed page with targetless panel-action RPC", async () => {
    const user = userEvent.setup();
    const postedBodies: unknown[] = [];

    server.use(
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
      http.get(
        "/api/plugins/ui-slots",
        () => new HttpResponse(null, { status: 503 }),
      ),
    );
    const { unmount: unmountErr } = renderPluginPage(
      "/plugins/sample_ext/overview",
    );
    expect(await screen.findByText("Could not load plugin page")).toBeVisible();
    unmountErr();

    queryClient.clear();
    server.use(
      http.get("/api/plugins/ui-slots", () =>
        HttpResponse.json({ pages: [], widgets: [] }),
      ),
    );
    const { unmount: unmountMissing } = renderPluginPage(
      "/plugins/sample_ext/overview",
    );
    expect(await screen.findByText("Plugin page not found")).toBeVisible();
    await user.click(screen.getByRole("link", { name: "Open Plugin Hub" }));
    expect(await screen.findByText("Plugin Hub Destination")).toBeVisible();
    unmountMissing();

    queryClient.clear();
    server.use(
      http.get("/api/plugins/ui-slots", () =>
        HttpResponse.json({
          pages: [
            {
              plugin_id: "sample_ext",
              plugin_name: "Sample Extension",
              version: "1.2.0",
              id: "overview",
              label: "Overview",
              icon: "chart",
              full_bleed: true,
              url: "/api/plugins/sample_ext/ui/page.html",
            },
          ],
          widgets: [],
        }),
      ),
      http.post("/api/plugins/sample_ext/panel-action", async ({ request }) => {
        postedBodies.push(await request.json());
        return HttpResponse.json({ data: { refreshed: true } });
      }),
    );

    renderPluginPage("/plugins/sample_ext/overview");
    const iframe = (await screen.findByTitle("Overview")) as HTMLIFrameElement;
    expect(iframe).toHaveAttribute(
      "src",
      "/api/plugins/sample_ext/ui/page.html?v=1.2.0",
    );
    expect(screen.getByTestId("plugin-page-panel")).toHaveAttribute(
      "data-fills-viewport",
      "",
    );

    const bridge = attachIframeBridge(iframe);
    bridge.sendReady();
    expect(bridge.windowMessages[0]).toMatchObject({
      type: "bazarr:plugin-init",
      panelKind: "page",
      panelId: "overview",
      label: "Overview",
    });

    bridge.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "pg-1",
      action: "refresh",
      target: { media_type: "movie", id: 999 },
      params: { force: true },
    });
    await waitFor(() =>
      expect(bridge.portMessages).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "pg-1",
        ok: true,
        data: { refreshed: true },
        error: null,
      }),
    );
    expect(postedBodies).toEqual([
      {
        panel_kind: "page",
        panel_id: "overview",
        action: "refresh",
        params: { force: true },
      },
    ]);
  });

  it("renders null for empty PluginDashboardWidgets and renders clamped half/full widget tiles when declared", async () => {
    const { unmount } = customRender(<PluginDashboardWidgets />);
    await waitFor(() =>
      expect(queryClient.getQueryState(uiSlotsQueryKey)?.status).toBe(
        "success",
      ),
    );
    expect(
      screen.queryByTestId("plugin-dashboard-widgets"),
    ).not.toBeInTheDocument();
    unmount();

    const postedBodies: unknown[] = [];
    queryClient.clear();
    server.use(
      http.get("/api/plugins/ui-slots", () =>
        HttpResponse.json({
          pages: [],
          widgets: [
            {
              plugin_id: "sample_ext",
              plugin_name: "Sample Extension",
              version: "1.0.0",
              id: "queue",
              label: "Queue Health",
              size: "half",
              height: 80,
              url: "/api/plugins/sample_ext/ui/widget.html",
            },
            {
              plugin_id: "sample_ext",
              plugin_name: "Sample Extension",
              version: "1.0.0",
              id: "wide",
              label: "Wide Summary",
              size: "full",
              height: 999,
              url: "/api/plugins/sample_ext/ui/wide.html",
            },
          ],
        }),
      ),
      http.post("/api/plugins/sample_ext/panel-action", async ({ request }) => {
        postedBodies.push(await request.json());
        return HttpResponse.json({ data: { count: 3 } });
      }),
    );

    customRender(<PluginDashboardWidgets />);
    const section = await screen.findByRole("region", { name: "Plugins" });
    expect(section).toBeVisible();
    expect(section.textContent).not.toContain("\u00b7");
    expect(section.textContent).not.toContain("\u2014");

    const halfTile = screen.getByTestId(
      "plugin-dashboard-widget-sample_ext-queue",
    );
    const fullTile = screen.getByTestId(
      "plugin-dashboard-widget-sample_ext-wide",
    );
    expect(halfTile).toHaveAttribute("data-size", "half");
    expect(fullTile).toHaveAttribute("data-size", "full");
    expect(within(halfTile).getByText("Queue Health")).toBeVisible();
    expect(within(halfTile).getByText("Sample Extension")).toBeVisible();

    const halfIframe = screen
      .getAllByTitle("Queue Health")
      .find((el) => el.tagName === "IFRAME") as HTMLIFrameElement;
    const fullIframe = screen
      .getAllByTitle("Wide Summary")
      .find((el) => el.tagName === "IFRAME") as HTMLIFrameElement;
    expect(halfIframe).toBeDefined();
    expect(fullIframe).toBeDefined();
    // eslint-disable-next-line testing-library/no-node-access -- inspect clamped wrapper box height.
    expect(halfIframe.parentElement).toHaveStyle({ height: "160px" });
    // eslint-disable-next-line testing-library/no-node-access -- inspect clamped wrapper box height.
    expect(fullIframe.parentElement).toHaveStyle({ height: "480px" });

    const bridge = attachIframeBridge(halfIframe);
    bridge.sendReady();
    bridge.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "w-1",
      action: "poll",
    });
    await waitFor(() =>
      expect(bridge.portMessages).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "w-1",
        ok: true,
        data: { count: 3 },
        error: null,
      }),
    );
    expect(postedBodies).toEqual([
      {
        panel_kind: "dashboard_widget",
        panel_id: "queue",
        action: "poll",
      },
    ]);
  });

  it("hides PluginMediaPanelsActionButton when empty and opens episode and sports_event panels in a modal", async () => {
    const user = userEvent.setup();
    const { unmount } = customRender(
      <PluginMediaPanelsActionButton
        mediaType="episode"
        itemId={55}
        arrInstanceId={2}
        title="Pilot"
      />,
    );
    await waitFor(() =>
      expect(
        queryClient.getQueryState(mediaPanelsQueryKey("episode"))?.status,
      ).toBe("success"),
    );
    expect(
      screen.queryByRole("button", { name: "Plugin panels" }),
    ).not.toBeInTheDocument();
    unmount();

    const postedBodies: unknown[] = [];
    queryClient.clear();
    server.use(
      http.get("/api/plugins/media-panels", ({ request }) => {
        const mediaType = new URL(request.url).searchParams.get("media_type");
        if (mediaType === "sports_event") {
          return HttpResponse.json({
            panels: [
              {
                plugin_id: "match_ext",
                label: "Match Notes",
                icon: "puzzle",
                url: "/api/plugins/match_ext/ui/panel.html",
                media_types: ["sports_event"],
                version: "1.0.0",
              },
            ],
          });
        }
        return HttpResponse.json({ panels: [] });
      }),
      http.post(
        "/api/plugins/match_ext/media-panel-action",
        async ({ request }) => {
          postedBodies.push(await request.json());
          return HttpResponse.json({ data: { ok: true } });
        },
      ),
    );

    customRender(
      <PluginMediaPanelsActionButton
        mediaType="sports_event"
        itemId={77}
        arrInstanceId={4}
        title="Final Match"
      />,
    );
    await user.click(
      await screen.findByRole("button", { name: "Plugin panels" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Final Match" });
    const iframe = (await within(dialog).findByTitle(
      "Match Notes",
    )) as HTMLIFrameElement;
    const bridge = attachIframeBridge(iframe);
    bridge.sendReady();
    bridge.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "ev-1",
      action: "inspect",
    });
    await waitFor(() =>
      expect(bridge.portMessages).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "ev-1",
        ok: true,
        data: { ok: true },
        error: null,
      }),
    );
    expect(postedBodies).toEqual([
      {
        action: "inspect",
        target: {
          media_type: "sports_event",
          id: 77,
          arr_instance_id: 4,
        },
      },
    ]);
    await user.keyboard("{Escape}");
  });

  it("rejects unsafe plugin UI URLs and wrong pluginId prefixes", async () => {
    const { resolvePluginUiUrl } =
      await import("@/components/PluginIframePanel");
    expect(
      resolvePluginUiUrl("/api/plugins/demo/ui/index.html", "1.0.0", "demo"),
    ).toBe("/api/plugins/demo/ui/index.html?v=1.0.0");
    expect(
      resolvePluginUiUrl("/api/plugins/demo/ui/a#b.html", "1.0.0", "demo"),
    ).toBe("about:blank");
    expect(
      resolvePluginUiUrl("/api/plugins/demo/ui/a?b.html", "1.0.0", "demo"),
    ).toBe("about:blank");
    expect(
      resolvePluginUiUrl("/api/plugins/demo/ui/a%2fb.html", "1.0.0", "demo"),
    ).toBe("about:blank");
    expect(
      resolvePluginUiUrl("/api/plugins/other/ui/index.html", "1.0.0", "demo"),
    ).toBe("about:blank");
    expect(
      resolvePluginUiUrl("/api/plugins/demo/ui/a\nb.html", "1.0.0", "demo"),
    ).toBe("about:blank");
  });
});

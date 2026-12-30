/* eslint-disable camelcase -- API fixtures use backend field names */
import { notifications } from "@mantine/notifications";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import type { MediaPanelType } from "@/apis/raw/plugins";
import {
  type PluginIframeMessageContext,
  PluginIframePanel,
} from "@/components/PluginIframePanel";
import PluginMediaPanels, {
  mediaPanelsQueryKey,
} from "@/components/PluginMediaPanels";
import {
  PluginMediaPanelsActionButton,
  PluginMediaPanelsModal,
} from "@/components/PluginMediaPanelsModal";
import { customRender, fireEvent, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import type { BazarrServer } from "@/types/window";
import * as fileUtils from "@/utilities/files";

let originalBazarr: BazarrServer;
const openPorts: MessagePort[] = [];

interface IframeBridgeHarness {
  fakeWindow: Window;
  windowMessages: unknown[];
  portMessages: unknown[];
  getPort: () => MessagePort | null;
  sendOnWindow: (data: unknown, origin?: string) => void;
  sendReady: (extra?: Record<string, unknown>) => void;
  sendOnPort: (data: unknown) => void;
}

function attachIframeBridge(iframe: HTMLIFrameElement): IframeBridgeHarness {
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

  const sendOnWindow = (data: unknown, origin = "null") => {
    window.dispatchEvent(
      new MessageEvent("message", { data, origin, source: fakeWindow }),
    );
  };

  return {
    fakeWindow,
    windowMessages,
    portMessages,
    getPort: () => port,
    sendOnWindow,
    sendReady: (extra = {}) =>
      sendOnWindow({ type: "bazarr:plugin-ui-ready", ...extra }),
    sendOnPort: (data: unknown) => {
      if (!port) {
        throw new Error("MessagePort not bound yet.");
      }
      port.postMessage(data);
    },
  };
}

async function flushPort() {
  await new Promise((resolve) => setTimeout(resolve, 25));
}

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
    while (openPorts.length > 0) {
      openPorts.pop()?.close();
    }
    window.Bazarr = originalBazarr;
    vi.restoreAllMocks();
  });

  it("renders nothing when no plugin provides a media panel", async () => {
    customRender(<PluginMediaPanels mediaType="movie" itemId={42} />);
    await waitForPanelsLoaded("movie");
    expect(screen.queryByTestId("plugin-media-panels")).not.toBeInTheDocument();
  });

  it("starts collapsed by default without mounting iframe until expanded, and collapses cleanly", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/plugins/media-panels", () =>
        HttpResponse.json({
          panels: [
            {
              plugin_id: "context_memory",
              label: "Context Memory",
              icon: "database",
              url: "/api/plugins/context_memory/ui/index.html",
              media_types: ["movie"],
              version: "1.0.0",
            },
          ],
        }),
      ),
    );

    customRender(<PluginMediaPanels mediaType="movie" itemId={42} />);

    const toggle = await screen.findByRole("button", {
      name: /Context Memory/i,
    });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("Expand");
    expect(screen.queryByTitle("Context Memory")).not.toBeInTheDocument();

    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveTextContent("Collapse");
    expect(screen.getByTitle("Context Memory")).toBeInTheDocument();

    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTitle("Context Memory")).not.toBeInTheDocument();
  });

  it("opens expanded by default inside PluginMediaPanelsModal", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/plugins/media-panels", () =>
        HttpResponse.json({
          panels: [
            {
              plugin_id: "context_memory",
              label: "Context Memory",
              icon: "database",
              url: "/api/plugins/context_memory/ui/index.html",
              media_types: ["episode"],
              version: "1.0.0",
            },
          ],
        }),
      ),
    );

    customRender(
      <PluginMediaPanelsActionButton
        mediaType="episode"
        itemId={99}
        title="Episode Panels"
      />,
    );

    const openBtn = await screen.findByRole("button", {
      name: "Plugin panels",
    });
    await user.click(openBtn);

    const iframe = await screen.findByTitle("Context Memory");
    expect(iframe).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Context Memory/i }),
    ).not.toBeInTheDocument();
    expect(PluginMediaPanelsModal.settings?.size).toBe("calc(100dvw - 4rem)");
    expect(PluginMediaPanelsModal.settings?.xOffset).toBe("2rem");
    expect(PluginMediaPanelsModal.settings?.yOffset).toBe("2rem");
    expect(PluginMediaPanelsModal.settings?.padding).toBe(0);
    expect(PluginMediaPanelsModal.settings?.styles).toMatchObject({
      content: { background: "var(--bz-surface-base)" },
      header: { background: "var(--bz-surface-overlay)" },
      body: { background: "var(--bz-surface-base)", padding: 0 },
    });
    const dialog = await screen.findByRole("dialog", {
      name: "Episode Panels",
    });
    expect(dialog).toHaveStyle({ background: "var(--bz-surface-base)" });
    expect(
      screen.getByTestId("plugin-media-modal-frame-context_memory"),
    ).toBeInTheDocument();
  });

  it("renders horizontal tabs inside PluginMediaPanelsModal when multiple plugins declare media panels", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/plugins/media-panels", () =>
        HttpResponse.json({
          panels: [
            {
              plugin_id: "context_memory",
              label: "Context Memory",
              icon: "database",
              url: "/api/plugins/context_memory/ui/index.html",
              media_types: ["episode"],
              version: "1.0.0",
            },
            {
              plugin_id: "subtitle_audit",
              label: "Subtitle Audit",
              icon: "list",
              url: "/api/plugins/subtitle_audit/ui/index.html",
              media_types: ["episode"],
              version: "0.2.0",
            },
          ],
        }),
      ),
    );

    customRender(
      <PluginMediaPanelsActionButton
        mediaType="episode"
        itemId={99}
        title="Tape 7, Side A"
      />,
    );

    await user.click(
      await screen.findByRole("button", { name: "Plugin panels" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Tape 7, Side A",
    });

    const tablist = within(dialog).getByRole("tablist", {
      name: "Plugin panels",
    });
    const tabs = within(tablist).getAllByRole("tab");
    expect(tabs).toHaveLength(2);
    expect(tabs[0]).toHaveAccessibleName("Context Memory");
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    expect(tabs[1]).toHaveAccessibleName("Subtitle Audit");
    expect(tabs[1]).toHaveAttribute("aria-selected", "false");
    expect(within(dialog).getByTitle("Context Memory")).toBeInTheDocument();
    expect(
      within(dialog).queryByTitle("Subtitle Audit"),
    ).not.toBeInTheDocument();

    // Switching tabs swaps the active full-height panel without rendering accordions.
    await user.click(tabs[1]);
    expect(tabs[1]).toHaveAttribute("aria-selected", "true");
    expect(tabs[0]).toHaveAttribute("aria-selected", "false");
    expect(within(dialog).getByTitle("Subtitle Audit")).toBeInTheDocument();
    expect(
      within(dialog).queryByTitle("Context Memory"),
    ).not.toBeInTheDocument();
    expect(
      within(dialog).getByTestId("plugin-media-modal-frame-subtitle_audit"),
    ).toBeInTheDocument();

    // Every tab references the mounted tabpanel id cleanly.
    const tabpanel = within(dialog).getByRole("tabpanel", {
      name: "Subtitle Audit",
    });
    expect(tabs[0]).toHaveAttribute("aria-controls", tabpanel.id);
    expect(tabs[1]).toHaveAttribute("aria-controls", tabpanel.id);

    // Keyboard navigation moves selection and focus across tabs, including wrap-around.
    tabs[1].focus();
    await user.keyboard("{ArrowRight}");
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    expect(tabs[0]).toHaveFocus();
    expect(within(dialog).getByTitle("Context Memory")).toBeInTheDocument();

    await user.keyboard("{ArrowLeft}");
    expect(tabs[1]).toHaveAttribute("aria-selected", "true");
    expect(tabs[1]).toHaveFocus();
    expect(within(dialog).getByTitle("Subtitle Audit")).toBeInTheDocument();

    await user.keyboard("{ArrowLeft}");
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    expect(tabs[0]).toHaveFocus();

    await user.keyboard("{End}");
    expect(tabs[1]).toHaveAttribute("aria-selected", "true");
    expect(tabs[1]).toHaveFocus();

    await user.keyboard("{Home}");
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    expect(tabs[0]).toHaveFocus();
  });

  it("falls back cleanly to the remaining panel when the selected tab disappears", async () => {
    const user = userEvent.setup();
    let currentPanels = [
      {
        plugin_id: "context_memory",
        label: "Context Memory",
        icon: "database",
        url: "/api/plugins/context_memory/ui/index.html",
        media_types: ["episode"],
        version: "1.0.0",
      },
      {
        plugin_id: "subtitle_audit",
        label: "Subtitle Audit",
        icon: "list",
        url: "/api/plugins/subtitle_audit/ui/index.html",
        media_types: ["episode"],
        version: "0.2.0",
      },
      {
        plugin_id: "mkv_remux",
        label: "MKV Remux",
        icon: "puzzle",
        url: "/api/plugins/mkv_remux/ui/index.html",
        media_types: ["episode"],
        version: "0.1.0",
      },
    ];
    server.use(
      http.get("/api/plugins/media-panels", () =>
        HttpResponse.json({ panels: currentPanels }),
      ),
    );

    customRender(
      <PluginMediaPanels
        mediaType="episode"
        itemId={99}
        defaultExpanded
        inModal
      />,
    );

    const tabs = await screen.findAllByRole("tab");
    expect(tabs).toHaveLength(3);
    await user.click(tabs[2]);
    expect(screen.getByTitle("MKV Remux")).toBeInTheDocument();

    // Remove the active plugin from the panel list and refresh the query.
    currentPanels = currentPanels.slice(0, 2);
    await queryClient.invalidateQueries({
      queryKey: mediaPanelsQueryKey("episode"),
    });

    await waitFor(() => expect(screen.getAllByRole("tab")).toHaveLength(2));
    expect(screen.getByTitle("Context Memory")).toBeInTheDocument();
    expect(screen.queryByTitle("MKV Remux")).not.toBeInTheDocument();
    expect(screen.getAllByRole("tab")[0]).toHaveAttribute(
      "aria-selected",
      "true",
    );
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
      <PluginMediaPanels
        mediaType="movie"
        itemId={42}
        arrInstanceId={3}
        defaultExpanded
      />,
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

    const bridge = attachIframeBridge(iframe);

    // Ignore messages from another window.
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "bazarr:plugin-ui-ready" },
        origin: "null",
        source: window,
      }),
    );
    expect(bridge.windowMessages).toHaveLength(0);

    // Ignore messages from the iframe window when origin is not opaque "null".
    bridge.sendOnWindow({ type: "bazarr:plugin-ui-ready" }, "");
    bridge.sendOnWindow(
      { type: "bazarr:plugin-ui-ready" },
      window.location.origin,
    );
    bridge.sendOnWindow(
      { type: "bazarr:plugin-ui-ready" },
      "https://evil.example",
    );
    expect(bridge.windowMessages).toHaveLength(0);
    expect(bridge.getPort()).toBeNull();

    // Ignore privileged RPC and toast sent over window before handshake.
    const showSpy = vi.spyOn(notifications, "show").mockReturnValue("id");
    bridge.sendOnWindow({
      type: "bazarr:plugin-panel-action",
      id: "pre-1",
      action: "inspect-item",
    });
    bridge.sendOnWindow({
      type: "bazarr:plugin-toast",
      message: "too early",
    });
    await flushPort();
    expect(postedBodies).toHaveLength(0);
    expect(showSpy).not.toHaveBeenCalled();

    // Ready -> versioned init with transferred MessagePort.
    bridge.sendReady({ protocolVersion: 1 });
    expect(bridge.windowMessages[0]).toMatchObject({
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
    expect(bridge.getPort()).not.toBeNull();

    // Privileged RPC sent over window after handshake is still ignored.
    bridge.sendOnWindow({
      type: "bazarr:plugin-panel-action",
      id: "win-1",
      action: "inspect-item",
    });
    bridge.sendOnWindow({
      type: "bazarr:plugin-toast",
      message: "wrong channel",
    });
    await flushPort();
    expect(postedBodies).toHaveLength(0);
    expect(bridge.portMessages).toHaveLength(0);
    expect(showSpy).not.toHaveBeenCalled();

    // Action RPC over MessagePort: spoofed target is ignored in favor of host-bound target.
    bridge.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "req-1",
      action: "inspect-item",
      target: { media_type: "movie", id: 9999, arr_instance_id: 99 },
      params: { detail: true },
    });

    await waitFor(() =>
      expect(bridge.portMessages).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "req-1",
        ok: true,
        data: { summary: "ok" },
        error: null,
      }),
    );
    expect(bridge.windowMessages).toHaveLength(1);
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

    // Invalid action id is rejected over the port before hitting the network.
    bridge.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "req-bad",
      action: "../escape",
    });
    await waitFor(() =>
      expect(bridge.portMessages).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "req-bad",
        ok: false,
        data: null,
        error: "Invalid plugin action.",
      }),
    );
    expect(postedBodies).toHaveLength(1);
  });

  it("neutralizes unsafe URLs, omits hostVersion when unset, forwards sports league entity, and surfaces API errors", async () => {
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
              plugin_id: "evil_ext",
              label: "Unsafe Panel",
              icon: "puzzle",
              url: "https://evil.example/panel.html",
              media_types: ["sports"],
            },
            {
              plugin_id: "league_ext",
              label: "League Panel",
              icon: "puzzle",
              url: "/api/plugins/league_ext/ui/panel.html",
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
        defaultExpanded
      />,
    );

    const unsafeIframe = (await screen.findByTitle(
      "Unsafe Panel",
    )) as HTMLIFrameElement;
    // Non-/api/plugins/ URLs are neutralized and never handed a MessagePort.
    expect(unsafeIframe).toHaveAttribute("src", "about:blank");
    const unsafeBridge = attachIframeBridge(unsafeIframe);
    unsafeBridge.sendReady();
    expect(unsafeBridge.windowMessages).toHaveLength(0);
    expect(unsafeBridge.getPort()).toBeNull();

    const iframe = screen.getByTitle("League Panel") as HTMLIFrameElement;
    const bridge = attachIframeBridge(iframe);
    bridge.sendReady();
    expect(bridge.windowMessages[0]).not.toHaveProperty("hostVersion");
    expect(bridge.windowMessages[0]).toMatchObject({
      name: "League Panel",
      target: {
        media_type: "sports",
        id: 7,
        arr_instance_id: 1,
        entity: "league",
      },
    });

    bridge.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: 2,
      action: "refresh",
    });

    await waitFor(() =>
      expect(bridge.portMessages).toContainEqual({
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

  it("rejects action IDs starting with punctuation, severs RPC on second load, and reloads with a fresh port", async () => {
    const user = userEvent.setup();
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
        return HttpResponse.json({ data: { ok: true, calls } });
      }),
    );

    customRender(
      <PluginMediaPanels mediaType="movie" itemId={9} defaultExpanded />,
    );
    const iframe = (await screen.findByTitle("Nav Panel")) as HTMLIFrameElement;
    const bridge1 = attachIframeBridge(iframe);

    // First load stays connected.
    fireEvent.load(iframe);
    bridge1.sendReady();
    expect(bridge1.windowMessages).toHaveLength(1);

    // Leading punctuation rejected before network.
    bridge1.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "p1",
      action: "-bad",
    });
    await waitFor(() =>
      expect(bridge1.portMessages).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "p1",
        ok: false,
        data: null,
        error: "Invalid plugin action.",
      }),
    );
    expect(calls).toBe(0);

    // Second load severs the channel and shows an inline error state.
    fireEvent.load(iframe);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /navigated away from its initial page/i,
    );
    expect(screen.queryByTitle("Nav Panel")).not.toBeInTheDocument();

    const portCountBefore = bridge1.portMessages.length;
    bridge1.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "p2",
      action: "valid",
    });
    bridge1.sendReady();
    await flushPort();
    expect(bridge1.portMessages).toHaveLength(portCountBefore);
    expect(bridge1.windowMessages).toHaveLength(1);
    expect(calls).toBe(0);

    // Reload panel remounts a fresh iframe and establishes a new MessagePort.
    await user.click(screen.getByRole("button", { name: "Reload panel" }));
    const reloadedIframe = (await screen.findByTitle(
      "Nav Panel",
    )) as HTMLIFrameElement;
    expect(reloadedIframe).not.toBe(iframe);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    const bridge2 = attachIframeBridge(reloadedIframe);
    fireEvent.load(reloadedIframe);
    bridge2.sendReady();
    expect(bridge2.windowMessages).toHaveLength(1);
    expect(bridge2.getPort()).not.toBeNull();
    expect(bridge2.getPort()).not.toBe(bridge1.getPort());

    // Old port remains ignored after reload.
    bridge1.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "stale",
      action: "valid",
    });
    await flushPort();
    expect(calls).toBe(0);

    bridge2.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "p3",
      action: "valid",
    });
    await waitFor(() =>
      expect(bridge2.portMessages).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "p3",
        ok: true,
        data: { ok: true, calls: 1 },
        error: null,
      }),
    );
    expect(calls).toBe(1);
  });

  it("severs the channel immediately on duplicate bazarr:plugin-ui-ready", async () => {
    const onMessage = vi.fn();
    customRender(
      <PluginIframePanel
        pluginId="dup_ext"
        panelKind="media"
        title="Dup Panel"
        url="/api/plugins/dup_ext/ui/panel.html"
        onMessage={onMessage}
      />,
    );

    const iframe = screen.getByTitle("Dup Panel") as HTMLIFrameElement;
    const bridge = attachIframeBridge(iframe);
    bridge.sendReady();
    expect(bridge.windowMessages).toHaveLength(1);

    // Duplicate ready before any second load event must sever immediately.
    bridge.sendReady();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /navigated away from its initial page/i,
    );
    expect(screen.queryByTitle("Dup Panel")).not.toBeInTheDocument();
    expect(bridge.windowMessages).toHaveLength(1);

    bridge.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "after-dup",
      action: "ping",
    });
    await flushPort();
    expect(onMessage).not.toHaveBeenCalled();
  });

  it("remounts iframe when resolved src changes and discards stale in-flight replies", async () => {
    const pending: PluginIframeMessageContext[] = [];
    const onMessage = (ctx: PluginIframeMessageContext) => {
      pending.push(ctx);
    };
    const { rerender } = customRender(
      <PluginIframePanel
        pluginId="ver_ext"
        panelKind="media"
        title="Versioned Panel"
        url="/api/plugins/ver_ext/ui/panel.html"
        version="1.0.0"
        onMessage={onMessage}
      />,
    );

    const iframe1 = screen.getByTitle("Versioned Panel") as HTMLIFrameElement;
    expect(iframe1).toHaveAttribute(
      "src",
      "/api/plugins/ver_ext/ui/panel.html?v=1.0.0",
    );
    const bridge1 = attachIframeBridge(iframe1);
    bridge1.sendReady();
    bridge1.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "old-req",
      action: "slow",
    });
    await waitFor(() => expect(pending).toHaveLength(1));

    rerender(
      <PluginIframePanel
        pluginId="ver_ext"
        panelKind="media"
        title="Versioned Panel"
        url="/api/plugins/ver_ext/ui/panel.html"
        version="2.0.0"
        onMessage={onMessage}
      />,
    );

    const iframe2 = screen.getByTitle("Versioned Panel") as HTMLIFrameElement;
    expect(iframe2).not.toBe(iframe1);
    expect(iframe2).toHaveAttribute(
      "src",
      "/api/plugins/ver_ext/ui/panel.html?v=2.0.0",
    );
    const bridge2 = attachIframeBridge(iframe2);
    bridge2.sendReady();

    // Resolving the prior generation's reply must not reach either port.
    pending[0].reply("old-req", true, { stale: true }, null);
    await flushPort();
    expect(bridge1.portMessages).toHaveLength(0);
    expect(bridge2.portMessages).toHaveLength(0);

    // New generation continues working cleanly.
    bridge2.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "new-req",
      action: "fresh",
    });
    await waitFor(() => expect(pending).toHaveLength(2));
    pending[1].reply("new-req", true, { fresh: true }, null);
    await waitFor(() =>
      expect(bridge2.portMessages).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "new-req",
        ok: true,
        data: { fresh: true },
        error: null,
      }),
    );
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

    customRender(
      <PluginMediaPanels mediaType="movie" itemId={12} defaultExpanded />,
    );
    const iframe = (await screen.findByTitle(
      "Toast Plugin",
    )) as HTMLIFrameElement;
    const bridge = attachIframeBridge(iframe);
    bridge.sendReady();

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
      bridge.sendOnPort({
        type: "bazarr:plugin-toast",
        title: index === 0 ? "Failed" : undefined,
        message: `msg-${index}`,
        level,
      });
    });

    await waitFor(() => expect(showSpy).toHaveBeenCalledTimes(5));
    await flushPort();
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
    bridge.sendOnPort({
      type: "bazarr:plugin-download",
      filename: "big.json",
      content: multibyteOversize,
    });
    await flushPort();
    expect(saveSpy).not.toHaveBeenCalled();

    // Small payload downloads normally.
    bridge.sendOnPort({
      type: "bazarr:plugin-download",
      filename: "ok.json",
      content: '{"ok":true}',
    });
    await waitFor(() => expect(saveSpy).toHaveBeenCalledTimes(1));
  });

  it("rate-limits bazarr:plugin-download bursts per plugin window", async () => {
    const saveSpy = vi
      .spyOn(fileUtils, "saveBlobAs")
      .mockImplementation(() => undefined);
    let now = 1_000_000;
    vi.spyOn(Date, "now").mockImplementation(() => now);

    customRender(
      <PluginIframePanel
        pluginId="dl_ext"
        panelKind="media"
        title="Download Plugin"
        url="/api/plugins/dl_ext/ui/panel.html"
      />,
    );
    const iframe = screen.getByTitle("Download Plugin") as HTMLIFrameElement;
    const bridge = attachIframeBridge(iframe);
    bridge.sendReady();

    // 5 downloads in one window -> capped at 3.
    for (let i = 0; i < 5; i += 1) {
      bridge.sendOnPort({
        type: "bazarr:plugin-download",
        filename: `export-${i}.json`,
        content: `{"i":${i}}`,
      });
    }
    await waitFor(() => expect(saveSpy).toHaveBeenCalledTimes(3));
    await flushPort();
    expect(saveSpy).toHaveBeenCalledTimes(3);

    // After the 30s window elapses, downloads succeed again.
    now += 31_000;
    bridge.sendOnPort({
      type: "bazarr:plugin-download",
      filename: "after-window.json",
      content: '{"ok":true}',
    });
    await waitFor(() => expect(saveSpy).toHaveBeenCalledTimes(4));
  });

  it("forwards entity='group' for local media source group panels", async () => {
    const postedBodies: unknown[] = [];
    server.use(
      http.get("/api/plugins/media-panels", () =>
        HttpResponse.json({
          panels: [
            {
              plugin_id: "group_ext",
              label: "Group Panel",
              icon: "puzzle",
              url: "/api/plugins/group_ext/ui/panel.html",
              media_types: ["source"],
            },
          ],
        }),
      ),
      http.post(
        "/api/plugins/group_ext/media-panel-action",
        async ({ request }) => {
          postedBodies.push(await request.json());
          return HttpResponse.json({ data: { ok: true } });
        },
      ),
    );

    customRender(
      <PluginMediaPanels
        mediaType="source"
        entity="group"
        itemId={15}
        defaultExpanded
      />,
    );

    const iframe = (await screen.findByTitle(
      "Group Panel",
    )) as HTMLIFrameElement;
    const bridge = attachIframeBridge(iframe);
    bridge.sendReady();
    expect(bridge.windowMessages[0]).toMatchObject({
      name: "Group Panel",
      target: {
        media_type: "source",
        id: 15,
        arr_instance_id: null,
        entity: "group",
      },
    });

    bridge.sendOnPort({
      type: "bazarr:plugin-panel-action",
      id: "grp-1",
      action: "inspect",
    });

    await waitFor(() =>
      expect(bridge.portMessages).toContainEqual({
        type: "bazarr:plugin-rpc-result",
        id: "grp-1",
        ok: true,
        data: { ok: true },
        error: null,
      }),
    );
    expect(postedBodies).toEqual([
      {
        action: "inspect",
        target: {
          media_type: "source",
          id: 15,
          arr_instance_id: null,
          entity: "group",
        },
      },
    ]);
  });
});

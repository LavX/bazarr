/* eslint-disable camelcase -- API fixtures retain transport field names. */
import { createMemoryRouter, RouterProvider } from "react-router";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { latestWhatsNewVersion } from "@/data/whatsNew";
import SettingsUIView from "@/pages/Settings/UI";
import { AllProviders } from "@/providers";
import { customRender, rawRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import { setAuthenticated } from "@/utilities/event";
import { WHATS_NEW_SEEN_KEY } from "@/utilities/whatsNew";
import App from ".";

vi.mock("@/Router", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/Router")>();
  return { ...original, useRouteItems: original.useRoutes };
});

let mobile = false;
let badgesPayload: Record<string, number | string> = {
  sonarr_signalr: "OFF",
  radarr_signalr: "OFF",
  episodes: 0,
  movies: 0,
};

function renderShell(path = "/discover") {
  const router = createMemoryRouter(
    [
      {
        path: "/",
        element: <App />,
        children: [{ path: "*", element: <h1>Page content</h1> }],
      },
    ],
    { initialEntries: [path] },
  );
  rawRender(
    <AllProviders>
      <RouterProvider router={router} />
    </AllProviders>,
  );
  return { router, user: userEvent.setup() };
}

beforeEach(() => {
  vi.restoreAllMocks();
  mobile = false;
  badgesPayload = {
    sonarr_signalr: "OFF",
    radarr_signalr: "OFF",
    episodes: 0,
    movies: 0,
  };
  vi.mocked(window.matchMedia).mockImplementation((query) => ({
    matches: mobile && query === "(max-width: 47.99em)",
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(
    new DOMRect(100, 100, 100, 40),
  );
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1024);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(768);
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(100);
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(40);
  setAuthenticated(true);
  localStorage.setItem(WHATS_NEW_SEEN_KEY, latestWhatsNewVersion);
  server.use(
    http.get("/api/system/settings", () =>
      HttpResponse.json({
        general: {
          theme: "dark",
          setup_complete: true,
          use_sonarr: true,
          use_radarr: true,
          use_sportarr: false,
        },
        auth: { type: "form" },
      }),
    ),
    http.get("/api/system/arr-instances", () =>
      HttpResponse.json([
        {
          id: 1,
          kind: "sonarr",
          name: "Sonarr",
          enabled: true,
          is_default: true,
        },
        {
          id: 2,
          kind: "radarr",
          name: "Radarr",
          enabled: true,
          is_default: true,
        },
      ]),
    ),
    http.get("/api/discover/metadata/status", () =>
      HttpResponse.json({ data: {} }),
    ),
    http.get("/api/badges", () => HttpResponse.json(badgesPayload)),
    http.get("/api/system/status", () =>
      HttpResponse.json({ data: { bazarr_version: "test" } }),
    ),
    http.get("/api/system/jobs", () => HttpResponse.json({ data: [] })),
    http.get("/api/system/searches", () => HttpResponse.json([])),
  );
});

describe("SignalR OFF badge", () => {
  it("renders OFF as a connection status dot in the desktop navigation rail", async () => {
    renderShell();
    const seriesLink = await screen.findByRole("link", { name: "Series" });
    const moviesLink = await screen.findByRole("link", { name: "Movies" });

    await waitFor(() =>
      expect(seriesLink).toHaveAttribute("aria-description", "Connection off"),
    );
    expect(moviesLink).toHaveAttribute("aria-description", "Connection off");
    expect(within(seriesLink).queryByText("OFF")).not.toBeInTheDocument();
    expect(within(moviesLink).queryByText("OFF")).not.toBeInTheDocument();
  });

  it("renders the OFF badge on Series and Movies in the mobile navigation drawer", async () => {
    mobile = true;
    const { user } = renderShell();
    const menu = await screen.findByRole("button", { name: "Open navigation" });
    await user.click(menu);
    const drawer = await screen.findByRole("dialog", { name: "Navigation" });

    const seriesLink = await within(drawer).findByRole("link", {
      name: /Series/i,
    });
    const moviesLink = await within(drawer).findByRole("link", {
      name: /Movies/i,
    });

    await waitFor(() =>
      expect(within(seriesLink).getByText("OFF")).toBeInTheDocument(),
    );
    expect(within(moviesLink).getByText("OFF")).toBeInTheDocument();
  });

  it("describes LIVE, DOWN, and OFF badges in Interface settings", async () => {
    customRender(<SettingsUIView />);

    expect(
      await screen.findByText(
        /the "OFF" badge \(real-time updates disabled\)/i,
      ),
    ).toBeInTheDocument();
  });
});

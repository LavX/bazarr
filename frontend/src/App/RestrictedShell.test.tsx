import { createMemoryRouter, RouterProvider } from "react-router";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import { latestWhatsNewVersion } from "@/data/whatsNew";
import AccountView from "@/pages/Account";
import NotFound from "@/pages/errors/NotFound";
import { AllProviders } from "@/providers";
import { RouterItemContext, UnfilteredRouterItemContext } from "@/Router";
import { pruneRoutes } from "@/Router/permissions";
import { RouterNames } from "@/Router/RouterNames";
import type { CustomRouteObject } from "@/Router/type";
import { rawRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import { useSessionFixture } from "@/tests/session";
import { hasPermission } from "@/utilities/permissions";
import { WHATS_NEW_SEEN_KEY } from "@/utilities/whatsNew";
import App from ".";

function buildTestRoutes(): CustomRouteObject[] {
  return [
    {
      path: "/",
      element: <App />,
      children: [
        {
          path: "discover",
          name: "Discover",
          permission: "discover.search",
          element: <h1>Discover page</h1>,
        },
        {
          path: "series",
          name: "My series",
          permission: "library.read",
          children: [{ index: true, element: <h1>Series page</h1> }],
        },
        {
          path: "settings",
          name: "Settings",
          permission: "admin",
          children: [
            {
              path: "general",
              name: "General",
              element: <h1>General settings</h1>,
            },
          ],
        },
        {
          path: "account",
          hidden: true,
          element: <AccountView />,
        },
        {
          path: "*",
          hidden: true,
          element: <NotFound />,
        },
      ],
    },
    {
      path: RouterNames.Auth,
      element: <h1>Login page</h1>,
    },
  ];
}

function renderRestrictedShell(
  path: string,
  permissions: ("discover.search" | "library.read" | "admin")[],
) {
  const unfiltered = buildTestRoutes();
  const pruned = pruneRoutes(unfiltered, (p) => hasPermission(permissions, p));
  const router = createMemoryRouter(pruned, { initialEntries: [path] });
  rawRender(
    <AllProviders>
      <UnfilteredRouterItemContext.Provider value={unfiltered}>
        <RouterItemContext.Provider value={pruned}>
          <RouterProvider router={router} />
        </RouterItemContext.Provider>
      </UnfilteredRouterItemContext.Provider>
    </AllProviders>,
  );
  return { router, user: userEvent.setup() };
}

describe("RestrictedShell", () => {
  beforeEach(() => {
    window.localStorage.setItem(WHATS_NEW_SEEN_KEY, latestWhatsNewVersion);
  });

  it("shows Discover only in navigation, hides Jobs/Restart/Shutdown, and fires no forbidden queries for a Searcher", async () => {
    useSessionFixture(["discover.search"], {
      user: { id: 2, username: "searcher1" },
      role: { id: 2, slug: "searcher", name: "Searcher", builtin: false },
      auth: { type: "form" },
    });

    const requestedPaths: string[] = [];
    const listener = ({ request }: { request: Request }) => {
      requestedPaths.push(new URL(request.url).pathname);
    };
    server.events.on("request:start", listener);

    try {
      const { user } = renderRestrictedShell("/discover", ["discover.search"]);

      expect(
        await screen.findByRole("heading", { name: "Discover page" }),
      ).toBeInTheDocument();
      expect(
        screen.getAllByRole("link", { name: "Discover" }).length,
      ).toBeGreaterThan(0);
      expect(screen.queryByRole("link", { name: /series/i })).toBeNull();
      expect(screen.queryByRole("button", { name: /settings/i })).toBeNull();
      expect(
        screen.queryByRole("button", { name: /jobs manager/i }),
      ).toBeNull();

      // Open Controls menu and verify user/role label, Account item, Logout, and absence of Restart/Shutdown.
      const controlsButtons = screen.getAllByRole("button", {
        name: "App controls",
      });
      await user.click(controlsButtons[0]);

      expect(
        await screen.findByText(/searcher1, Searcher/),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("menuitem", { name: "Account" }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("menuitem", { name: "Logout" }),
      ).toBeInTheDocument();
      expect(screen.queryByRole("menuitem", { name: "Restart" })).toBeNull();
      expect(screen.queryByRole("menuitem", { name: "Shutdown" })).toBeNull();

      await new Promise((resolve) => setTimeout(resolve, 50));

      expect(requestedPaths).not.toContain("/api/system/settings");
      expect(requestedPaths).not.toContain("/api/badges");
      expect(requestedPaths).not.toContain("/api/system/jobs");
      expect(requestedPaths).not.toContain("/api/system/arr-instances");
    } finally {
      server.events.removeListener("request:start", listener);
    }
  });

  it("renders the no-access view naming library.read when a Searcher visits /series", async () => {
    useSessionFixture(["discover.search"], {
      user: { id: 2, username: "searcher1" },
      role: { id: 2, slug: "searcher", name: "Searcher", builtin: false },
    });

    renderRestrictedShell("/series", ["discover.search"]);

    await waitFor(() => {
      expect(
        screen.getByRole("heading", {
          name: /you do not have access to this page/i,
        }),
      ).toBeInTheDocument();
    });
    expect(screen.getByText("library.read")).toBeInTheDocument();
    expect(screen.getByText(/Searcher/)).toBeInTheDocument();
  });

  it("renders Account page with explanation and Sign out for a user with no permissions", async () => {
    useSessionFixture([], {
      user: { id: 3, username: "emptyuser" },
      role: { id: 9, slug: "guest", name: "Guest", builtin: false },
      auth: { type: "form" },
    });

    renderRestrictedShell("/account", []);

    expect(
      await screen.findByRole("heading", { name: "Account", level: 2 }),
    ).toBeInTheDocument();
    expect(screen.getByText(/emptyuser \(Guest\)/)).toBeInTheDocument();
    expect(
      screen.getByText(/does not grant access to any application sections/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /sign out/i }),
    ).toBeInTheDocument();
  });

  it("redirects immediately to /login when the injected session is signed out under form auth", async () => {
    window.Bazarr = {
      baseUrl: "",
      canUpdate: false,
      hasUpdate: false,
      session: { authenticated: false, authType: "form" },
    };

    renderRestrictedShell("/", []);

    expect(
      await screen.findByRole("heading", { name: "Login page" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/bazarr\+ is starting up/i)).toBeNull();
  });
});

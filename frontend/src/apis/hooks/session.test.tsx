import { PropsWithChildren } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import server from "@/tests/mocks/node";
import { useSessionFixture } from "@/tests/session";
import { SESSION_QUERY_KEY, usePermissions, useSession } from "./session";
import { useBadges, useSystemSettings, useUiSettings } from "./system";

function Wrapper({ children }: PropsWithChildren) {
  return (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

describe("session and UI settings hooks", () => {
  it("reads injected session synchronously and refetches on invalidation", async () => {
    const updated = useSessionFixture(["discover.search"], {
      user: { id: 7, username: "searcher1" },
      role: { id: 2, slug: "searcher", name: "Searcher", builtin: false },
    });

    const { result } = renderHook(() => useSession(), {
      wrapper: Wrapper,
    });

    expect(result.current.data?.user.username).toBe("searcher1");
    expect(result.current.isLoading).toBe(false);

    server.use(
      http.get("/api/system/session", () =>
        HttpResponse.json({
          ...updated,
          permissions: ["discover.search", "library.read"],
        }),
      ),
    );

    await queryClient.invalidateQueries({ queryKey: SESSION_QUERY_KEY });

    await waitFor(() => {
      expect(result.current.data?.permissions).toContain("library.read");
    });
  });

  it("returns UI settings for a Searcher without requesting /api/system/settings or /api/badges", async () => {
    useSessionFixture(["discover.search"], {
      ui: {
        general: {
          theme: "dark",
          instance_name: "Household Bazarr",
          setup_complete: true,
        },
        discover: {
          tmdb_configured: true,
          locale: "en-US",
        },
      },
    });

    const requestedUrls: string[] = [];
    const listener = ({ request }: { request: Request }) => {
      requestedUrls.push(new URL(request.url).pathname);
    };
    server.events.on("request:start", listener);

    try {
      const { result } = renderHook(
        () => ({
          ui: useUiSettings(),
          settings: useSystemSettings(),
          badges: useBadges(),
          perms: usePermissions(),
        }),
        { wrapper: Wrapper },
      );

      expect(result.current.ui.data?.general?.instance_name).toBe(
        "Household Bazarr",
      );
      expect(result.current.perms.can("discover.search")).toBe(true);
      expect(result.current.perms.can("admin")).toBe(false);
      expect(result.current.settings.data).toBeUndefined();

      await new Promise((resolve) => setTimeout(resolve, 50));

      expect(requestedUrls).not.toContain("/api/system/settings");
      expect(requestedUrls).not.toContain("/api/badges");
    } finally {
      server.events.removeListener("request:start", listener);
    }
  });
});

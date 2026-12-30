/* eslint-disable camelcase -- Session API fixtures retain transport field names. */
import { http, HttpResponse } from "msw";
import queryClient from "@/apis/queries";
import server from "@/tests/mocks/node";
import { Permission, PERMISSIONS, SessionInfo } from "@/types/session";
import { SESSION_QUERY_KEY } from "@/utilities/permissions";

export function buildSessionFixture(
  permissions: readonly Permission[] = PERMISSIONS,
  overrides: Partial<SessionInfo> = {},
): SessionInfo {
  const isAdmin = permissions.includes("admin");
  const defaultRole = isAdmin
    ? { id: 1, slug: "administrator", name: "Administrator", builtin: true }
    : permissions.includes("library.read")
      ? { id: 3, slug: "viewer", name: "Viewer", builtin: false }
      : permissions.includes("discover.search")
        ? { id: 2, slug: "searcher", name: "Searcher", builtin: false }
        : { id: 9, slug: "none", name: "No access", builtin: false };

  return {
    authenticated: true,
    user: overrides.user ?? {
      id: 1,
      username: isAdmin ? "admin" : "user1",
      is_bootstrap: isAdmin,
    },
    role: overrides.role ?? defaultRole,
    permissions: [...permissions],
    auth: overrides.auth ?? { type: "form", password_min_length: 8 },
    ui: {
      general: {
        theme: "auto",
        instance_name: "Bazarr+",
        base_url: "",
        page_size: 50,
        use_sonarr: false,
        use_radarr: false,
        use_sportarr: false,
        enabled_providers: [],
        setup_complete: true,
        ...(overrides.ui?.general ?? {}),
      },
      discover: {
        tmdb_configured: true,
        metadata_revision: "1",
        locale: "en-US",
        ...(overrides.ui?.discover ?? {}),
      },
      languages: {
        enabled: [],
        ...(overrides.ui?.languages ?? {}),
      },
      subsync: {
        ...(overrides.ui?.subsync ?? {}),
      },
    },
    version: overrides.version ?? "2.9.0",
    instance_name: overrides.instance_name ?? "Bazarr+",
  };
}

export function useSessionFixture(
  permissions: readonly Permission[] = PERMISSIONS,
  overrides: Partial<SessionInfo> = {},
): SessionInfo {
  const fixture = buildSessionFixture(permissions, overrides);
  const prev = window.Bazarr as Partial<typeof window.Bazarr> | undefined;
  window.Bazarr = {
    baseUrl: prev?.baseUrl ?? "",
    apiKey: prev?.apiKey ?? "test-api-key",
    canUpdate: prev?.canUpdate ?? false,
    hasUpdate: prev?.hasUpdate ?? false,
    session: fixture,
  };
  queryClient.setQueryData(SESSION_QUERY_KEY, fixture);
  server.use(http.get("/api/system/session", () => HttpResponse.json(fixture)));
  return fixture;
}

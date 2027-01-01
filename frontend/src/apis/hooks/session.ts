import { useCallback, useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import api from "@/apis/raw";
import {
  isAuthenticatedSession,
  Permission,
  SessionInfo,
} from "@/types/session";
import { Environment } from "@/utilities/env";
import { hasPermission, SESSION_QUERY_KEY } from "@/utilities/permissions";

export { SESSION_QUERY_KEY };

function readInitialSession(): SessionInfo | undefined {
  const injected = Environment.session;
  return isAuthenticatedSession(injected) ? injected : undefined;
}

function isExplicitlySignedOut(): boolean {
  return (
    typeof Environment.session === "object" &&
    Environment.session !== null &&
    (Environment.session as { authenticated?: unknown }).authenticated === false
  );
}

export function markSignedOut(): void {
  if (typeof window === "undefined") {
    return;
  }
  const existing = window.Bazarr;
  if (existing) {
    delete existing.apiKey;
    existing.session = { authenticated: false, authType: "form" };
  } else {
    window.Bazarr = {
      baseUrl: Environment.baseUrl,
      canUpdate: false,
      hasUpdate: false,
      session: { authenticated: false, authType: "form" },
    };
  }
}

export function useSession() {
  const initialData = readInitialSession();
  const signedOut = isExplicitlySignedOut();

  return useQuery<SessionInfo>({
    queryKey: SESSION_QUERY_KEY,
    queryFn: () => api.system.session(),
    initialData,
    enabled: !signedOut,
    staleTime: Infinity,
  });
}

export function usePermissions() {
  const query = useSession();
  const signedOut = isExplicitlySignedOut();
  const permissions = useMemo(
    () => query.data?.permissions ?? [],
    [query.data?.permissions],
  );
  const loaded = query.data !== undefined;

  const can = useCallback(
    (required: Permission) => hasPermission(permissions, required),
    [permissions],
  );

  return {
    can,
    permissions,
    loaded,
    signedOut,
    session: query.data,
    query,
  };
}

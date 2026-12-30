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

export function useSession() {
  const initialData = readInitialSession();
  const isExplicitlySignedOut =
    typeof Environment.session === "object" &&
    Environment.session !== null &&
    (Environment.session as { authenticated?: unknown }).authenticated ===
      false;

  return useQuery<SessionInfo>({
    queryKey: SESSION_QUERY_KEY,
    queryFn: () => api.system.session(),
    initialData,
    enabled: !isExplicitlySignedOut,
    staleTime: Infinity,
  });
}

export function usePermissions() {
  const query = useSession();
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
    session: query.data,
    query,
  };
}

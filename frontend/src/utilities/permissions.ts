import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import {
  isAuthenticatedSession,
  Permission,
  SessionInfo,
} from "@/types/session";
import { Environment } from "@/utilities/env";

export const SESSION_QUERY_KEY = [QueryKeys.System, "session"] as const;

export function hasPermission(
  permissions: readonly Permission[] | undefined,
  required: Permission,
): boolean {
  if (!permissions || permissions.length === 0) {
    return false;
  }
  if (permissions.includes("admin")) {
    return true;
  }
  return permissions.includes(required);
}

export function readSession(): SessionInfo | undefined {
  const cached = queryClient.getQueryData<SessionInfo>(SESSION_QUERY_KEY);
  if (isAuthenticatedSession(cached)) {
    return cached;
  }
  const injected = Environment.session;
  if (isAuthenticatedSession(injected)) {
    return injected;
  }
  return undefined;
}

export function readPermissions(): Permission[] {
  return readSession()?.permissions ?? [];
}

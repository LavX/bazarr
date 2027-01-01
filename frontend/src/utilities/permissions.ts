import { QueryKeys } from "@/apis/queries/keys";
import { Permission } from "@/types/session";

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

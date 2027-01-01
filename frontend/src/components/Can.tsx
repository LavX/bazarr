import { ReactNode } from "react";
import { usePermissions } from "@/apis/hooks/session";
import type { Permission } from "@/types/session";

export interface CanProps {
  permission: Permission | readonly Permission[];
  /** When an array is passed, require any listed permission instead of all. */
  any?: boolean;
  fallback?: ReactNode;
  children: ReactNode;
}

function Can({ permission, any = false, fallback = null, children }: CanProps) {
  const { can } = usePermissions();
  const allowed = Array.isArray(permission)
    ? any
      ? permission.some((p) => can(p))
      : permission.every((p) => can(p))
    : can(permission as Permission);
  return allowed ? <>{children}</> : <>{fallback}</>;
}

export default Can;

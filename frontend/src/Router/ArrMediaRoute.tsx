import type { PropsWithChildren } from "react";
import {
  isArrMediaRouteEnabled,
  useArrInstances,
} from "@/apis/hooks/arrInstances";
import { usePermissions } from "@/apis/hooks/session";
import { useSystemSettings, useUiSettings } from "@/apis/hooks/system";
import FolderMediaNotice from "@/pages/views/FolderMediaNotice";

export default function ArrMediaRoute({
  kind,
  children,
  sourceBrowsable = false,
}: PropsWithChildren<{
  kind: "sonarr" | "radarr";
  sourceBrowsable?: boolean;
}>) {
  const { can } = usePermissions();
  const isAdmin = can("admin");
  const { data: uiData } = useUiSettings();
  const { data: adminData, isLoading: adminLoading } = useSystemSettings();
  const data = isAdmin ? (adminData ?? uiData) : uiData;
  const master = data?.general?.[`use_${kind}`] === true;
  const instances = useArrInstances(isAdmin && master);
  if (!data || (isAdmin && adminLoading)) return null;
  if (sourceBrowsable) return children;
  if (!isAdmin) return master ? children : <FolderMediaNotice />;
  if (master && instances.isLoading) return null;

  return isArrMediaRouteEnabled(kind, data, instances.data) ? (
    children
  ) : (
    <FolderMediaNotice />
  );
}

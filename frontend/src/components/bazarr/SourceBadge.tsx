import { Badge } from "@mantine/core";
import { faFolder, faServer } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import InstanceBadge from "./InstanceBadge";

interface Props {
  row: ArrRowOwner | MediaSourceOwner;
  labels: Map<MediaSourceKey, string>;
  arrNames: Map<number, string>;
  defaultArr: number | null;
  preferSnapshot?: boolean;
}

export default function SourceBadge({
  row,
  labels,
  arrNames,
  defaultArr,
  preferSnapshot = false,
}: Props) {
  if (row.origin !== "source") {
    return (
      <InstanceBadge
        instanceId={row.arr_instance_id}
        defaultId={defaultArr}
        nameById={arrNames}
      />
    );
  }

  const removed = row.source_key === "source:removed";
  const name =
    (removed || preferSnapshot
      ? row.source_name
      : (labels.get(row.source_key) ?? row.source_name)) ?? "Media source";
  const label = removed ? `${name} (removed)` : name;
  return (
    <Badge
      size="sm"
      variant="light"
      color={removed ? "gray" : "blue"}
      title={label}
      leftSection={
        <FontAwesomeIcon
          icon={
            !row.source_kind || row.source_kind === "folder"
              ? faFolder
              : faServer
          }
          aria-hidden
        />
      }
    >
      {label}
    </Badge>
  );
}

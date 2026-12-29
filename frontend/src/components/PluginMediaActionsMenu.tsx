import { Fragment, FunctionComponent, useMemo } from "react";
import { Button, Menu, Text } from "@mantine/core";
import { faPlug } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  actionMatchesMediaTypes,
  groupPluginActions,
  usePluginActions,
} from "@/apis/hooks/pluginTools";
import type { PluginMediaType } from "@/apis/raw/pluginTools";
import Action from "@/components/inputs/Action";
import {
  PluginActionModal,
  type PluginActionTarget,
} from "@/components/modals/PluginActionModal";
import { useModals } from "@/modules/modals";

export interface PluginMediaTargetItem {
  id: number;
  arrInstanceId?: number | null;
  label?: string;
}

interface PluginMediaActionsMenuProps {
  mediaType: PluginMediaType;
  id?: number;
  arrInstanceId?: number | null;
  targets?: PluginMediaTargetItem[];
  itemLabel?: string;
  scopeLabel?: string;
  variant?: "toolbox" | "action";
  disabled?: boolean;
  className?: string;
}

const PluginMediaActionsMenu: FunctionComponent<
  PluginMediaActionsMenuProps
> = ({
  mediaType,
  id,
  arrInstanceId,
  targets,
  itemLabel,
  scopeLabel,
  variant = "toolbox",
  disabled = false,
  className,
}) => {
  const { data } = usePluginActions();
  const modals = useModals();

  const grouped = useMemo(() => {
    const mediaActions = data?.media_actions ?? [];
    const matching = mediaActions.filter(
      (action) =>
        action.requires_existing_subtitle === false &&
        actionMatchesMediaTypes(action, [mediaType]),
    );
    return groupPluginActions(matching);
  }, [data, mediaType]);

  const resolvedTargets = useMemo<PluginActionTarget[]>(() => {
    if (targets) {
      return targets.map((target) => ({
        mediaType,
        id: target.id,
        arrInstanceId: target.arrInstanceId,
        label: target.label,
      }));
    }
    if (id !== undefined) {
      return [
        {
          mediaType,
          id,
          arrInstanceId,
          label: itemLabel,
        },
      ];
    }
    return [];
  }, [arrInstanceId, id, itemLabel, mediaType, targets]);

  if (grouped.length === 0) {
    return null;
  }

  const isDisabled = disabled || resolvedTargets.length === 0;
  const triggerLabel = itemLabel
    ? `Plugin Actions: ${itemLabel}`
    : "Plugin Actions";

  return (
    <Menu shadow="md" width={240} position="bottom-end" withinPortal>
      <Menu.Target>
        {variant === "toolbox" ? (
          <Button
            color="dark"
            variant="subtle"
            disabled={isDisabled}
            aria-label={triggerLabel}
            leftSection={<FontAwesomeIcon icon={faPlug} />}
            className={className}
          >
            <Text size="xs">Plugin Actions</Text>
          </Button>
        ) : (
          <Action
            icon={faPlug}
            label={triggerLabel}
            disabled={isDisabled}
            className={className}
          />
        )}
      </Menu.Target>
      <Menu.Dropdown>
        {grouped.map((bucket, index) => (
          <Fragment key={bucket.group}>
            {index > 0 && <Menu.Divider />}
            <Menu.Label>{bucket.group}</Menu.Label>
            {bucket.actions.map((action) => (
              <Menu.Item
                key={`${action.plugin_id}:${action.id}`}
                leftSection={<FontAwesomeIcon icon={faPlug} />}
                onClick={() => {
                  modals.openContextModal(
                    PluginActionModal,
                    {
                      action,
                      targets: resolvedTargets,
                      subjectLabel: itemLabel,
                      scopeLabel,
                    },
                    { title: action.label },
                  );
                }}
              >
                {action.label}
              </Menu.Item>
            ))}
          </Fragment>
        ))}
      </Menu.Dropdown>
    </Menu>
  );
};

export default PluginMediaActionsMenu;

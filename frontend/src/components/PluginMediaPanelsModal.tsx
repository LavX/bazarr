import { FunctionComponent } from "react";
import { faPuzzlePiece } from "@fortawesome/free-solid-svg-icons";
import { usePluginMediaPanels } from "@/apis/hooks/plugins";
import type { MediaPanelType } from "@/apis/raw/plugins";
import Action from "@/components/inputs/Action";
import PluginMediaPanels from "@/components/PluginMediaPanels";
import { useModals, withModal } from "@/modules/modals";
import styles from "./PluginMediaPanelsModal.module.scss";

interface PluginMediaPanelsModalProps {
  mediaType: MediaPanelType;
  itemId: number;
  arrInstanceId?: number | null;
}

const PluginMediaPanelsModalBody: FunctionComponent<
  PluginMediaPanelsModalProps
> = ({ mediaType, itemId, arrInstanceId }) => (
  <PluginMediaPanels
    mediaType={mediaType}
    itemId={itemId}
    arrInstanceId={arrInstanceId}
    defaultExpanded
    inModal
  />
);

/** Shared full-width workspace modal host for per-row episode and sports event plugin media panels. */
export const PluginMediaPanelsModal = withModal(
  PluginMediaPanelsModalBody,
  "plugin-media-panels",
  {
    title: "Plugin Panels",
    size: "calc(100dvw - 4rem)",
    xOffset: "2rem",
    yOffset: "2rem",
    padding: 0,
    classNames: {
      inner: styles.modalInner,
      content: styles.modalContent,
      header: styles.modalHeader,
      title: styles.modalTitle,
      body: styles.modalBody,
    },
    styles: {
      content: {
        background: "var(--bz-surface-base)",
      },
      header: {
        background: "var(--bz-surface-overlay)",
        zIndex: 1000,
      },
      body: {
        background: "var(--bz-surface-base)",
        padding: 0,
      },
      overlay: {
        background: "rgba(0, 0, 0, 0.6)",
      },
    },
  },
);

interface PluginMediaPanelsActionButtonProps {
  mediaType: MediaPanelType;
  itemId: number;
  arrInstanceId?: number | null;
  title: string;
  label?: string;
  disabled?: boolean;
  className?: string;
}

/** Row action button that opens plugin media panels, or renders null when none are declared. */
export const PluginMediaPanelsActionButton: FunctionComponent<
  PluginMediaPanelsActionButtonProps
> = ({
  mediaType,
  itemId,
  arrInstanceId,
  title,
  label = "Plugin panels",
  disabled = false,
  className,
}) => {
  const modals = useModals();
  const { data: panels } = usePluginMediaPanels(mediaType);

  if (!panels || panels.length === 0) {
    return null;
  }

  return (
    <Action
      label={label}
      icon={faPuzzlePiece}
      disabled={disabled}
      className={className}
      onClick={() =>
        modals.openContextModal(
          PluginMediaPanelsModal,
          { mediaType, itemId, arrInstanceId },
          { title },
        )
      }
    />
  );
};

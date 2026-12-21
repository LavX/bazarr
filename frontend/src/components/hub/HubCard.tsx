import { FunctionComponent, ReactNode } from "react";
import { Group } from "@mantine/core";
import type { IconDefinition } from "@fortawesome/fontawesome-svg-core";
import { faPuzzlePiece } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import styles from "@/components/hub/hub.module.scss";

interface HubCardProps {
  /** Optional icon inside the top-left badge tile (defaults to puzzle piece). */
  icon?: IconDefinition;
  name: ReactNode;
  /** The line under the name: version, creator, kind, or source. */
  meta: ReactNode;
  /** The actions menu at the top right, when the card has one. */
  menu?: ReactNode;
  description?: ReactNode;
  /** A note about the card's state, read as one by assistive technology. */
  note?: ReactNode;
  /** Anything that sits between the description and the links/chips. */
  extra?: ReactNode;
  chips?: ReactNode;
  /** Optional compact links / details row above the footer. */
  links?: ReactNode;
  /** The status and trust pills at the bottom left. */
  pills: ReactNode;
  /** The call to action at the bottom right. */
  action: ReactNode;
}

/**
 * The frame every hub card shares, the Subtitle Hub's and the Plugin Hub's: an icon tile, the name and
 * where it comes from, a description, then the status pills and the one action. A card puts its own
 * facts in the slots, so a change to the frame is made once.
 */
export const HubCard: FunctionComponent<HubCardProps> = ({
  icon = faPuzzlePiece,
  name,
  meta,
  menu,
  description,
  note,
  extra,
  chips,
  links,
  pills,
  action,
}) => (
  <div className={styles.hubCard}>
    <div className={styles.hubCardHeader}>
      <div
        style={{
          display: "flex",
          gap: 12,
          alignItems: "flex-start",
          minWidth: 0,
        }}
      >
        <div
          aria-hidden="true"
          style={{
            width: 38,
            height: 38,
            borderRadius: 10,
            background: "var(--bz-hover-bg)",
            color: "var(--bz-text-secondary)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            flex: "0 0 auto",
            fontSize: 16,
          }}
        >
          <FontAwesomeIcon icon={icon} />
        </div>
        <div style={{ minWidth: 0 }}>
          <div className={styles.hubCardTitle}>{name}</div>
          <div className={styles.hubCardMeta}>{meta}</div>
        </div>
      </div>
      {menu}
    </div>
    {description && (
      <div className={styles.hubCardDescription}>{description}</div>
    )}
    {note && (
      <div className={styles.hubCardNote} role="note">
        {note}
      </div>
    )}
    {extra}
    {chips && <div className={styles.hubCardChips}>{chips}</div>}
    <div className={styles.hubCardBottom}>
      {links}
      <div className={styles.hubCardFooter}>
        <Group gap={6} className={styles.hubCardPills}>
          {pills}
        </Group>
        <div className={styles.hubCardAction}>{action}</div>
      </div>
    </div>
  </div>
);

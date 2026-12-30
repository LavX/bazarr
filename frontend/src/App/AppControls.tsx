import { useState } from "react";
import { NavLink } from "react-router";
import {
  Menu,
  Text,
  Tooltip,
  useComputedColorScheme,
  useMantineColorScheme,
} from "@mantine/core";
import {
  faGift,
  faMoon,
  faSliders,
  faSun,
  faUser,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { usePermissions, useSession } from "@/apis/hooks";
import {
  hasWhatsNew,
  useOpenWhatsNew,
} from "@/components/modals/useWhatsNewAutoOpen";
import SystemActions from "./SystemActions";
import styles from "./AppShell.module.scss";

export default function AppControls({
  expanded = false,
}: {
  expanded?: boolean;
}) {
  const [opened, setOpened] = useState(false);
  const { toggleColorScheme } = useMantineColorScheme();
  const dark = useComputedColorScheme("light") === "dark";
  const { data: session } = useSession();
  const { can } = usePermissions();
  const openWhatsNew = useOpenWhatsNew();

  const username = session?.user?.username ?? "Administrator";
  const roleName = session?.role?.name;
  const version =
    session?.version && session.version !== "unknown" ? session.version : "";
  const hasSystemActions = can("admin") || session?.auth?.type === "form";

  return (
    <Menu
      opened={opened}
      onChange={setOpened}
      position={expanded ? "top-start" : "right-end"}
      offset={expanded ? 8 : 12}
      withinPortal={!expanded}
      floatingStrategy={expanded ? undefined : "fixed"}
      transitionProps={{ duration: 0 }}
      zIndex={10002}
      width={240}
      classNames={{ dropdown: styles.navigationMenu }}
    >
      <Tooltip
        label="Appearance and account controls"
        position={expanded ? "top" : "right"}
        openDelay={500}
        disabled={opened}
      >
        <Menu.Target>
          <button
            type="button"
            className={expanded ? styles.expandedControls : styles.railLink}
            aria-label="App controls"
          >
            <span className={styles.railIcon}>
              <FontAwesomeIcon icon={faSliders} />
            </span>
            <span>Controls</span>
          </button>
        </Menu.Target>
      </Tooltip>
      <Menu.Dropdown>
        <Menu.Label>
          <Text size="xs" fw={600} c="var(--bz-text-primary)">
            {username}
            {roleName ? `, ${roleName}` : ""}
          </Text>
          <Text size="xs" c="var(--bz-text-tertiary)">
            Bazarr+{version ? ` ${version}` : ""}
          </Text>
        </Menu.Label>
        <Menu.Item
          component={NavLink}
          to="/account"
          leftSection={<FontAwesomeIcon icon={faUser} />}
        >
          Account
        </Menu.Item>
        <Menu.Item
          leftSection={<FontAwesomeIcon icon={dark ? faSun : faMoon} />}
          onClick={() => toggleColorScheme()}
        >
          {dark ? "Switch to light appearance" : "Switch to dark appearance"}
        </Menu.Item>
        {hasWhatsNew() && (
          <Menu.Item
            leftSection={<FontAwesomeIcon icon={faGift} />}
            onClick={openWhatsNew}
          >
            What's new
          </Menu.Item>
        )}
        {hasSystemActions && (
          <>
            <Menu.Divider />
            <SystemActions />
          </>
        )}
      </Menu.Dropdown>
    </Menu>
  );
}

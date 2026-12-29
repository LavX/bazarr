import { createContext, FunctionComponent, ReactNode, useContext } from "react";
import {
  Drawer,
  getDefaultZIndex,
  Menu,
  MenuDropdownProps,
  MenuProps,
  MenuSubProps,
  ModalBaseCloseButtonProps,
} from "@mantine/core";
import { useMediaQuery, useUncontrolled } from "@mantine/hooks";
import styles from "./ResponsiveMenu.module.scss";

/** Same breakpoint as the app shell's phone layout (below Mantine's `sm`). */
export const PHONE_QUERY = "(max-width: 47.99em)";

interface SheetContext {
  isPhone: boolean;
  opened: boolean;
  close: () => void;
  title?: ReactNode;
}

const ResponsiveMenuContext = createContext<SheetContext | null>(null);

export interface ResponsiveMenuProps extends MenuProps {
  /** Heading of the bottom sheet on phones. */
  sheetTitle?: ReactNode;
}

/**
 * A Mantine Menu that opens as a bottom sheet on phones.
 *
 * A long popover menu is taller than a phone screen and has no scroll of its
 * own, and it re-anchors to its button while the page scrolls, so it jumps
 * under the finger. On phones the same items open in a bottom sheet instead.
 * The items stay Menu.Items: they only need the menu's context, which reaches
 * through the sheet's portal, so one list serves both layouts.
 *
 * Use it like Menu, with ResponsiveMenu.Dropdown in place of Menu.Dropdown.
 */
const ResponsiveMenu = ({
  sheetTitle,
  opened,
  defaultOpened,
  onChange,
  onClose,
  closeOnClickOutside,
  closeOnEscape,
  classNames,
  children,
  ...others
}: ResponsiveMenuProps) => {
  const isPhone = useMediaQuery(PHONE_QUERY) ?? false;
  const [_opened, setOpened] = useUncontrolled({
    value: opened,
    defaultValue: defaultOpened,
    finalValue: false,
    onChange,
  });

  // The sheet closing itself (overlay, Esc, close button) is not the menu
  // closing, so report it the way the menu would.
  const close = () => {
    setOpened(false);
    onClose?.();
  };

  return (
    <ResponsiveMenuContext.Provider
      value={{ isPhone, opened: _opened, close, title: sheetTitle }}
    >
      <Menu
        {...others}
        opened={_opened}
        onChange={setOpened}
        onClose={onClose}
        // The sheet is outside the menu's dropdown, so a tap in it must not
        // count as a click outside; the sheet closes itself on overlay and Esc.
        closeOnClickOutside={isPhone ? false : closeOnClickOutside}
        closeOnEscape={isPhone ? false : closeOnEscape}
        classNames={isPhone ? { item: styles.sheetItem } : classNames}
      >
        {children}
      </Menu>
    </ResponsiveMenuContext.Provider>
  );
};

const ResponsiveMenuDropdown: FunctionComponent<MenuDropdownProps> = ({
  children,
  ...others
}) => {
  const ctx = useContext(ResponsiveMenuContext);
  if (!ctx?.isPhone) {
    return <Menu.Dropdown {...others}>{children}</Menu.Dropdown>;
  }
  return (
    <Drawer
      opened={ctx.opened}
      onClose={ctx.close}
      position="bottom"
      size="auto"
      // Drawers default to the modal layer, which put the sheet under a modal
      // it was opened from (Subtitle Tools). A menu sits on the popover
      // layer, above modals, so the sheet does too.
      zIndex={getDefaultZIndex("popover")}
      title={ctx.title ?? "Actions"}
      classNames={{ content: styles.sheet, body: styles.sheetBody }}
      // Esc must close the sheet and nothing under it. Mantine modals and
      // drawers each close on any Esc at window level unless the focused
      // element carries data-mantine-stop-propagation, which Menu.Items do. So
      // a modal the sheet was opened from (Subtitle Tools) closed with it, and
      // the sheet ignored Esc while an item had focus. The sheet closes itself
      // instead, and its close button carries the marker like the items.
      closeOnEscape={false}
      closeButtonProps={
        // Data attributes reach the button; the props type just omits them.
        { "data-mantine-stop-propagation": true } as ModalBaseCloseButtonProps
      }
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          ctx.close();
        }
      }}
    >
      {children}
    </Drawer>
  );
};

export interface ResponsiveMenuSubProps {
  label: ReactNode;
  leftSection?: ReactNode;
  disabled?: boolean;
  children: ReactNode;
  subProps?: Omit<MenuSubProps, "children">;
}

const ResponsiveMenuSub: FunctionComponent<ResponsiveMenuSubProps> = ({
  label,
  leftSection,
  disabled,
  children,
  subProps,
}) => {
  const ctx = useContext(ResponsiveMenuContext);
  if (ctx?.isPhone) {
    return (
      <>
        <Menu.Label>{label}</Menu.Label>
        {children}
      </>
    );
  }
  return (
    <Menu.Sub
      position="left-start"
      offset={4}
      openDelay={60}
      closeDelay={120}
      middlewares={{ flip: true, shift: { padding: 8 } }}
      {...subProps}
    >
      <Menu.Sub.Target>
        <Menu.Sub.Item leftSection={leftSection} disabled={disabled}>
          {label}
        </Menu.Sub.Item>
      </Menu.Sub.Target>
      <Menu.Sub.Dropdown
        style={{ maxHeight: "min(65vh, 420px)", overflowY: "auto" }}
      >
        {children}
      </Menu.Sub.Dropdown>
    </Menu.Sub>
  );
};

ResponsiveMenu.Dropdown = ResponsiveMenuDropdown;
ResponsiveMenu.Sub = ResponsiveMenuSub;

export default ResponsiveMenu;

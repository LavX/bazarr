import { Button, Menu, Modal } from "@mantine/core";
import { userEvent } from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { customRender, screen, waitFor } from "@/tests";
import ResponsiveMenu, { PHONE_QUERY } from "./ResponsiveMenu";

let phone = false;

beforeEach(() => {
  phone = false;
  vi.mocked(window.matchMedia).mockImplementation((query) => ({
    matches: phone && query === PHONE_QUERY,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
});

const renderMenu = (onItem = vi.fn(), onClose = vi.fn()) => {
  customRender(
    <ResponsiveMenu sheetTitle="Episode 1" onClose={onClose}>
      <Menu.Target>
        <Button>Open</Button>
      </Menu.Target>
      <ResponsiveMenu.Dropdown>
        <Menu.Label>Group</Menu.Label>
        <Menu.Item onClick={onItem}>Sync...</Menu.Item>
      </ResponsiveMenu.Dropdown>
    </ResponsiveMenu>,
  );
  return { onItem, onClose };
};

describe("ResponsiveMenu", () => {
  it("opens a popover menu on wider screens", async () => {
    renderMenu();
    await userEvent.click(await screen.findByRole("button", { name: "Open" }));

    expect(await screen.findByRole("menu")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("opens the same items in a bottom sheet on phones", async () => {
    phone = true;
    const { onItem, onClose } = renderMenu();
    await userEvent.click(await screen.findByRole("button", { name: "Open" }));

    const sheet = await screen.findByRole("dialog");
    expect(sheet).toHaveTextContent("Episode 1");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("menuitem", { name: "Sync..." }));
    expect(onItem).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("closes only the sheet on Esc when opened from a modal", async () => {
    phone = true;
    const onModalClose = vi.fn();
    customRender(
      <Modal opened onClose={onModalClose} title="Subtitle Tools">
        <ResponsiveMenu sheetTitle="Episode 1">
          <Menu.Target>
            <Button>Open</Button>
          </Menu.Target>
          <ResponsiveMenu.Dropdown>
            <Menu.Item>Sync...</Menu.Item>
          </ResponsiveMenu.Dropdown>
        </ResponsiveMenu>
      </Modal>,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Open" }));
    expect(await screen.findByText("Episode 1")).toBeInTheDocument();

    await userEvent.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByText("Episode 1")).not.toBeInTheDocument(),
    );
    expect(onModalClose).not.toHaveBeenCalled();
  });

  it("reports a close when the sheet is dismissed", async () => {
    phone = true;
    const { onItem, onClose } = renderMenu();
    await userEvent.click(await screen.findByRole("button", { name: "Open" }));
    await screen.findByRole("dialog");

    await userEvent.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onItem).not.toHaveBeenCalled();
  });

  it("flattens ResponsiveMenu.Sub into labeled items on phones", async () => {
    phone = true;
    const onSubItem = vi.fn();
    customRender(
      <ResponsiveMenu sheetTitle="Subtitle Tools">
        <Menu.Target>
          <Button>Open</Button>
        </Menu.Target>
        <ResponsiveMenu.Dropdown>
          <ResponsiveMenu.Sub label="Cleanup & Style">
            <Menu.Item onClick={onSubItem}>Remove HI Tags</Menu.Item>
          </ResponsiveMenu.Sub>
        </ResponsiveMenu.Dropdown>
      </ResponsiveMenu>,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Open" }));

    const sheet = await screen.findByRole("dialog");
    expect(sheet).toHaveTextContent("Cleanup & Style");
    await userEvent.click(
      screen.getByRole("menuitem", { name: "Remove HI Tags" }),
    );
    expect(onSubItem).toHaveBeenCalledTimes(1);
  });
});

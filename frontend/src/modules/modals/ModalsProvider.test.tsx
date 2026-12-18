import { FunctionComponent } from "react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { useModals } from "@/modules/modals";
import { customRender, screen, within } from "@/tests";

const ModalTrigger: FunctionComponent = () => {
  const modals = useModals();
  return (
    <button
      type="button"
      onClick={() =>
        modals.openModal({
          title: "Scrollable settings",
          children: <div>Modal body content</div>,
        })
      }
    >
      Open modal
    </button>
  );
};

describe("ModalsProvider", () => {
  it("gives the sticky modal header the same opaque overlay surface as modal content", async () => {
    const user = userEvent.setup();
    customRender(<ModalTrigger />);

    await user.click(screen.getByRole("button", { name: "Open modal" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Scrollable settings",
    });
    expect(within(dialog).getByText("Modal body content")).toBeVisible();

    // eslint-disable-next-line testing-library/no-node-access -- header has no implicit ARIA role inside role="dialog".
    const header = dialog.querySelector<HTMLElement>(".mantine-Modal-header");
    expect(header).not.toBeNull();
    expect(header?.style.background).toBe("var(--bz-surface-overlay)");
    expect(header?.style.background).toBe(dialog.style.background);
    expect(header?.style.zIndex).toBe("1000");

    await user.keyboard("{Escape}");
  });
});

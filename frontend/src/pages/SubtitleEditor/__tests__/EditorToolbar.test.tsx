/* eslint-disable camelcase -- the status fixture uses the server's field name. */
/**
 * The toolbar's AI icon reads the editor's own gate answer. A natively
 * disabled button never fires the pointer events a tooltip needs, so the
 * closed gate travels as data-disabled with a guarded click: the reason has
 * to still show, and the click has to do nothing.
 */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import {
  stateLoaded,
  translatorStatus,
} from "@/components/forms/__tests__/pickFixtures";
import EditorToolbar from "@/pages/SubtitleEditor/EditorToolbar";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

function status(availability: { available: boolean; reason: string }) {
  server.use(
    http.get("/api/system/status", () =>
      HttpResponse.json({
        data: { editor_translation_availability: availability },
      }),
    ),
  );
}

async function renderToolbar(onAction: (action: string) => void) {
  customRender(
    <EditorToolbar
      onAction={onAction}
      dirty={false}
      canUndo={false}
      canRedo={false}
      format="srt"
      language="en"
    />,
  );
  // The hook treats an unanswered status as available, so the answer has to
  // be in the cache before the icon's state says anything.
  await waitFor(() =>
    expect(
      queryClient.getQueryData([QueryKeys.System, "status"]),
    ).toBeDefined(),
  );
}

describe("EditorToolbar and the translation gate", () => {
  it("keeps the translate icon working when the gate is open", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    status({ available: true, reason: "" });
    await renderToolbar(onAction);

    await user.click(screen.getByRole("button", { name: "AI Translate" }));

    expect(onAction).toHaveBeenCalledWith("translate");
  });

  it("shows the reason and refuses the click when the gate is closed", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    status({ available: false, reason: "No translator is configured" });
    await renderToolbar(onAction);

    const icon = screen.getByRole("button", { name: "AI Translate" });
    expect(icon).toHaveAttribute("data-disabled");

    await user.hover(icon);
    expect(
      await screen.findByText("No translator is configured"),
    ).toBeInTheDocument();

    await user.click(icon);
    expect(onAction).not.toHaveBeenCalled();
  });

  it("opens the panel while a back end can be picked, though the gate for the selected engine is closed", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    translatorStatus(true, {
      available: false,
      reason: "No translator is configured",
    });
    await renderToolbar(onAction);
    await stateLoaded();
    const icon = screen.getByRole("button", { name: "AI Translate" });
    await waitFor(() => expect(icon).not.toHaveAttribute("data-disabled"));

    await user.click(icon);

    expect(onAction).toHaveBeenCalledWith("translate");
    // The reason is for what cannot be done, and a pick can.
    await user.hover(icon);
    expect(await screen.findByText("AI Translate (Alt+T)")).toBeInTheDocument();
    expect(
      screen.queryByText("No translator is configured"),
    ).not.toBeInTheDocument();
  });

  it("keeps the icon closed when the gate is closed and nothing can be picked", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    translatorStatus(
      true,
      { available: false, reason: "No translator is configured" },
      { enabled: true, engine: null, fallback_engine: null, instances: [] },
    );
    await renderToolbar(onAction);
    await stateLoaded();

    const icon = screen.getByRole("button", { name: "AI Translate" });
    expect(icon).toHaveAttribute("data-disabled");
    await user.click(icon);
    expect(onAction).not.toHaveBeenCalled();
  });

  it("uses roving tabindex with arrow keys across toolbar buttons", async () => {
    const user = userEvent.setup();
    status({ available: true, reason: "" });
    await renderToolbar(vi.fn());

    const saveBtn = screen.getByRole("button", { name: "Save" });
    const uploadBtn = screen.getByRole("button", { name: "Upload" });

    expect(saveBtn).toHaveAttribute("tabindex", "0");
    expect(uploadBtn).toHaveAttribute("tabindex", "-1");

    saveBtn.focus();
    await user.keyboard("{ArrowRight}");
    expect(uploadBtn).toHaveFocus();
    expect(uploadBtn).toHaveAttribute("tabindex", "0");
    expect(saveBtn).toHaveAttribute("tabindex", "-1");

    await user.keyboard("{Home}");
    expect(saveBtn).toHaveFocus();
    expect(saveBtn).toHaveAttribute("tabindex", "0");
  });
});

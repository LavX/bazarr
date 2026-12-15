import { useState } from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import axe from "axe-core";
import { describe, expect, it, vi } from "vitest";
import CueTable from "@/pages/SubtitleEditor/CueTable";
import { DEFAULT_QC_PRESET } from "@/pages/SubtitleEditor/document";
import EditableCueTable from "@/pages/SubtitleEditor/EditableCueTable";
import QCPanel from "@/pages/SubtitleEditor/QCPanel";
import ShortcutSheet from "@/pages/SubtitleEditor/ShortcutSheet";
import TimingToolsPanel from "@/pages/SubtitleEditor/TimingToolsPanel";
import type { Cue } from "@/pages/SubtitleEditor/types";

const sampleCues: Cue[] = [
  {
    id: "cue-1",
    startMs: 0,
    endMs: 2000,
    text: "This is a very long subtitle line that exceeds normal reading speed limits easily",
  },
  {
    id: "cue-2",
    startMs: 1500,
    endMs: 3000,
    text: "Overlapping second cue",
  },
];

describe("SubtitleEditor panel accessibility", () => {
  it("renders QCPanel violation counters as native buttons and passes axe", async () => {
    const user = userEvent.setup();
    const onNavigate = vi.fn();
    const { container } = render(
      <QCPanel
        cues={sampleCues}
        preset={DEFAULT_QC_PRESET}
        onPresetChange={vi.fn()}
        onApplyFixes={vi.fn()}
        onNavigate={onNavigate}
        open
        onClose={vi.fn()}
      />,
    );

    const errorButton = screen.getByRole("button", { name: /error/i });
    await user.click(errorButton);
    expect(onNavigate).toHaveBeenCalledWith(1);

    const results = await axe.run(container);
    expect(results.violations).toEqual([]);
  });

  it("renders ShortcutSheet as an accessible dialog and closes on Escape", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const { container } = render(<ShortcutSheet open onClose={onClose} />);

    const dialog = screen.getByRole("dialog", { name: "Keyboard Shortcuts" });
    expect(dialog).toBeInTheDocument();

    const results = await axe.run(container);
    expect(results.violations).toEqual([]);

    await user.click(dialog);
    expect(onClose).not.toHaveBeenCalled();

    await user.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("renders TimingToolsPanel as a labeled region and closes on Escape", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const { container } = render(
      <TimingToolsPanel
        open
        cues={sampleCues}
        selectedIndices={new Set([0])}
        onApplyBatch={vi.fn()}
        onGetContent={() => null}
        onApplySyncedContent={vi.fn()}
        onClose={onClose}
      />,
    );

    expect(
      screen.getByRole("region", { name: "Timing Tools" }),
    ).toBeInTheDocument();

    const closeBtn = screen.getByTitle("Close (Escape)");
    closeBtn.focus();
    await user.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalledTimes(1);

    const results = await axe.run(container);
    expect(results.violations).toEqual([]);
  });

  it("renders CueTable and EditableCueTable without axe violations", async () => {
    const { container: cueContainer } = render(<CueTable cues={sampleCues} />);
    expect(
      screen.getByRole("grid", { name: "Subtitle cues" }),
    ).toBeInTheDocument();
    const cueResults = await axe.run(cueContainer);
    expect(cueResults.violations).toEqual([]);

    const { container: editableContainer } = render(
      <EditableCueTable
        cues={sampleCues}
        selectedIndex={-1}
        multiSelect={new Set()}
        modifiedCueIds={new Set()}
        bookmarkedIds={new Set(["cue-1"])}
        warnings={new Map()}
        ghostCues={[]}
        onSelect={vi.fn()}
        onMultiSelect={vi.fn()}
        onActivate={vi.fn()}
        onToggleBookmark={vi.fn()}
        onCreateFromGap={vi.fn()}
      />,
    );
    const editableResults = await axe.run(editableContainer);
    expect(editableResults.violations).toEqual([]);
  });

  it("keeps EditableCueTable focus in sync with ArrowDown so Enter activates the newly selected cue", async () => {
    const user = userEvent.setup();
    const onActivate = vi.fn();
    const originalOffsetHeight = Object.getOwnPropertyDescriptor(
      HTMLElement.prototype,
      "offsetHeight",
    );
    const originalOffsetWidth = Object.getOwnPropertyDescriptor(
      HTMLElement.prototype,
      "offsetWidth",
    );
    Object.defineProperty(HTMLElement.prototype, "offsetHeight", {
      configurable: true,
      value: 400,
    });
    Object.defineProperty(HTMLElement.prototype, "offsetWidth", {
      configurable: true,
      value: 800,
    });

    function ControlledTable() {
      const [selectedIndex, setSelectedIndex] = useState(-1);
      const [multiSelect, setMultiSelect] = useState<Set<number>>(new Set());
      return (
        <EditableCueTable
          cues={sampleCues}
          selectedIndex={selectedIndex}
          multiSelect={multiSelect}
          modifiedCueIds={new Set()}
          bookmarkedIds={new Set()}
          warnings={new Map()}
          ghostCues={[]}
          onSelect={setSelectedIndex}
          onMultiSelect={setMultiSelect}
          onActivate={onActivate}
          onToggleBookmark={vi.fn()}
          onCreateFromGap={vi.fn()}
        />
      );
    }

    try {
      render(<ControlledTable />);
      const firstCueText = screen.getByText(sampleCues[0].text);
      await user.click(firstCueText);
      await user.keyboard("{ArrowDown}{Enter}");

      expect(onActivate).toHaveBeenCalledTimes(1);
      expect(onActivate).toHaveBeenCalledWith(1);
    } finally {
      if (originalOffsetHeight) {
        Object.defineProperty(
          HTMLElement.prototype,
          "offsetHeight",
          originalOffsetHeight,
        );
      }
      if (originalOffsetWidth) {
        Object.defineProperty(
          HTMLElement.prototype,
          "offsetWidth",
          originalOffsetWidth,
        );
      }
    }
  });
});

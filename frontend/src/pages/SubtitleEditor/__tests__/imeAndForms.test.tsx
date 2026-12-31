import { fireEvent } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import KeyListField from "@/components/plugin-settings/KeyListField";
import KeyEditorModal from "@/pages/DistributionHub/KeyEditorModal";
import DetailPane from "@/pages/SubtitleEditor/DetailPane";
import JumpToCue from "@/pages/SubtitleEditor/JumpToCue";
import SearchReplace from "@/pages/SubtitleEditor/SearchReplace";
import TimingToolsPanel from "@/pages/SubtitleEditor/TimingToolsPanel";
import { customRender, screen } from "@/tests";

function fireComposingEnter(
  element: HTMLElement,
  mode: "isComposing" | "keyCode229",
) {
  const event = new KeyboardEvent("keydown", {
    key: "Enter",
    bubbles: true,
    cancelable: true,
    isComposing: mode === "isComposing",
  });
  if (mode === "keyCode229") {
    Object.defineProperty(event, "keyCode", { value: 229 });
  }
  fireEvent(element, event);
}

describe("IME-safe Enter handlers and accessible form controls", () => {
  it("ignores composing Enter in DetailPane textarea", () => {
    const onAdvance = vi.fn();
    const onTextChange = vi.fn();
    customRender(
      <DetailPane
        cue={{ id: "1", startMs: 0, endMs: 1000, text: "Hello" }}
        cueIndex={0}
        onTextChange={onTextChange}
        onTimingChange={vi.fn()}
        onAdvance={onAdvance}
      />,
    );
    const textarea = screen.getByLabelText("Cue #1 Text");
    fireComposingEnter(textarea, "isComposing");
    fireComposingEnter(textarea, "keyCode229");
    expect(onAdvance).not.toHaveBeenCalled();

    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(onAdvance).toHaveBeenCalledTimes(1);
  });

  it("ignores composing Enter in JumpToCue and associates its label", () => {
    const onJump = vi.fn();
    const onClose = vi.fn();
    customRender(
      <JumpToCue open cueCount={10} onJump={onJump} onClose={onClose} />,
    );
    const input = screen.getByLabelText("Go to cue #");
    fireEvent.change(input, { target: { value: "5" } });
    fireComposingEnter(input, "isComposing");
    fireComposingEnter(input, "keyCode229");
    expect(onJump).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter" });
    expect(onJump).toHaveBeenCalledWith(4);
  });

  it("ignores composing Enter in SearchReplace and exposes accessible labels and aria-pressed", () => {
    const onSelectMatch = vi.fn();
    customRender(
      <SearchReplace
        open
        cues={[
          { id: "1", text: "alpha" },
          { id: "2", text: "alpha" },
        ]}
        onClose={vi.fn()}
        onNavigate={onSelectMatch}
        onReplace={vi.fn()}
        onReplaceAll={vi.fn()}
      />,
    );
    const searchInput = screen.getByLabelText("Search subtitles");
    expect(screen.getByLabelText("Replace text")).toBeInTheDocument();
    const regexBtn = screen.getByRole("button", {
      name: "Toggle regular expression",
    });
    expect(regexBtn).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(regexBtn);
    expect(regexBtn).toHaveAttribute("aria-pressed", "true");

    fireEvent.change(searchInput, { target: { value: "alpha" } });
    onSelectMatch.mockClear();
    fireComposingEnter(searchInput, "isComposing");
    fireComposingEnter(searchInput, "keyCode229");
    expect(onSelectMatch).not.toHaveBeenCalled();

    fireEvent.keyDown(searchInput, { key: "Enter" });
    expect(onSelectMatch).toHaveBeenCalledTimes(1);
  });

  it("ignores composing Enter in KeyListField", () => {
    const onChange = vi.fn();
    customRender(
      <KeyListField label="API Keys" value={[]} onChange={onChange} />,
    );
    const input = screen.getByLabelText("Add to API Keys");
    fireEvent.change(input, { target: { value: "secret-1" } });
    fireComposingEnter(input, "isComposing");
    fireComposingEnter(input, "keyCode229");
    expect(onChange).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter" });
    expect(onChange).toHaveBeenCalledWith(["secret-1"]);
  });

  it("ignores composing Enter in TimingToolsPanel offset input", () => {
    const onApplyBatch = vi.fn();
    customRender(
      <TimingToolsPanel
        open
        cues={[{ id: "1", startMs: 1000, endMs: 2000, text: "Hi" }]}
        selectedIndices={new Set([0])}
        onApplyBatch={onApplyBatch}
        onGetContent={() => null}
        onApplySyncedContent={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    const input = screen.getByLabelText("Offset");
    fireEvent.change(input, { target: { value: "500" } });
    fireComposingEnter(input, "isComposing");
    fireComposingEnter(input, "keyCode229");
    expect(onApplyBatch).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter" });
    expect(onApplyBatch).toHaveBeenCalledTimes(1);
  });

  it("submits KeyEditorModal via form and shows post-interaction required error", () => {
    const onSubmit = vi.fn();
    customRender(
      <KeyEditorModal
        opened
        editing={null}
        tiers={undefined}
        providers={[]}
        saving={false}
        onClose={vi.fn()}
        onSubmit={onSubmit}
      />,
    );
    const submitBtn = screen.getByRole("button", { name: "Create key" });
    expect(submitBtn).not.toBeDisabled();
    fireEvent.click(submitBtn);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText("Name is required")).toBeInTheDocument();
  });
});

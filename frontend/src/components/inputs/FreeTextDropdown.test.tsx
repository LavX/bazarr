import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { customRender, screen } from "@/tests";
import { FreeTextDropdown } from "./FreeTextDropdown";

const SAMPLE_OPTIONS = [
  { value: "large-v3-turbo-q5_0", label: "Large v3 Turbo (547 MB)" },
  { value: "medium", label: "Medium (1.5 GB)" },
  { value: "small", label: "Small (466 MB)" },
];

function Harness({
  initial = "",
  options = SAMPLE_OPTIONS,
  disabled = false,
  loading = false,
  emptyMessage,
  limit,
  onValueChange,
}: {
  initial?: string;
  options?: typeof SAMPLE_OPTIONS;
  disabled?: boolean;
  loading?: boolean;
  emptyMessage?: string;
  limit?: number;
  onValueChange?: (value: string) => void;
}) {
  const [value, setValue] = useState(initial);
  return (
    <FreeTextDropdown
      label="Model"
      placeholder="Select or type a model"
      options={options}
      value={value}
      onChange={(next) => {
        setValue(next);
        onValueChange?.(next);
      }}
      disabled={disabled}
      loading={loading}
      emptyMessage={emptyMessage}
      limit={limit}
    />
  );
}

describe("FreeTextDropdown", () => {
  it("renders a combobox with a dropdown chevron and shows all options on open even when a value is already selected", async () => {
    const user = userEvent.setup();
    customRender(<Harness initial="large-v3-turbo-q5_0" />);

    const input = screen.getByRole("combobox", { name: "Model" });
    expect(input).toHaveAttribute("placeholder", "Select or type a model");
    expect(input).toHaveValue("large-v3-turbo-q5_0");
    // Renders Mantine's Combobox.Chevron SVG inside the right section.
    expect(
      screen.getByTestId("free-text-dropdown-chevron"),
    ).toBeInTheDocument();

    await user.click(input);
    const listbox = await screen.findByRole("listbox", { name: "Model" });
    expect(listbox).toBeVisible();
    const activeOption = screen.getByRole("option", {
      name: "Large v3 Turbo (547 MB)",
    });
    expect(activeOption).toBeVisible();
    expect(activeOption).toHaveAttribute("aria-selected", "true");
    const mediumOption = screen.getByRole("option", {
      name: "Medium (1.5 GB)",
    });
    expect(mediumOption).toBeVisible();
    expect(mediumOption).toHaveAttribute("aria-selected", "false");
    expect(
      screen.getByRole("option", { name: "Small (466 MB)" }),
    ).toBeVisible();

    await user.click(mediumOption);
    expect(input).toHaveValue("medium");
  });

  it("filters by both label and value while typing and accepts arbitrary custom values", async () => {
    const user = userEvent.setup();
    customRender(<Harness />);

    const input = screen.getByRole("combobox", { name: "Model" });
    await user.click(input);
    await user.type(input, "turbo");

    expect(
      screen.getByRole("option", { name: "Large v3 Turbo (547 MB)" }),
    ).toBeVisible();
    expect(
      screen.queryByRole("option", { name: "Medium (1.5 GB)" }),
    ).not.toBeInTheDocument();

    await user.clear(input);
    await user.type(input, "custom/whisper-finetune");
    expect(
      screen.getByText(
        /No matching suggestions\. Your custom value will be used\./i,
      ),
    ).toBeVisible();
    await user.tab();
    expect(input).toHaveValue("custom/whisper-finetune");
  });

  it("shows emptyMessage when no options are loaded and shows a loader while loading", async () => {
    const user = userEvent.setup();
    const { rerender } = customRender(
      <Harness
        options={[]}
        emptyMessage="No options loaded yet. Click Fetch or type a value."
      />,
    );

    const input = screen.getByRole("combobox", { name: "Model" });
    await user.click(input);
    expect(
      await screen.findByText(
        "No options loaded yet. Click Fetch or type a value.",
      ),
    ).toBeVisible();

    rerender(<Harness options={[]} loading />);
    expect(screen.getByLabelText("Loading options")).toBeInTheDocument();
  });

  it("supports keyboard ArrowDown selection, Escape close, and disabled mode", async () => {
    const user = userEvent.setup();
    const { rerender } = customRender(<Harness />);

    const input = screen.getByRole("combobox", { name: "Model" });
    await user.click(input);
    expect(
      await screen.findByRole("option", { name: "Large v3 Turbo (547 MB)" }),
    ).toBeVisible();

    await user.keyboard("{ArrowDown}{Enter}");
    expect(input).toHaveValue("large-v3-turbo-q5_0");

    await user.click(input);
    expect(
      await screen.findByRole("option", { name: "Medium (1.5 GB)" }),
    ).toBeVisible();
    await user.keyboard("{Escape}");
    expect(
      screen.queryByRole("option", { name: "Medium (1.5 GB)" }),
    ).not.toBeInTheDocument();

    rerender(<Harness disabled />);
    const disabledInput = screen.getByRole("combobox", { name: "Model" });
    expect(disabledInput).toBeDisabled();
  });

  it("closes an open dropdown when disabled turns true and stays closed if re-enabled", async () => {
    const user = userEvent.setup();
    const { rerender } = customRender(<Harness />);

    const input = screen.getByRole("combobox", { name: "Model" });
    await user.click(input);
    expect(input).toHaveAttribute("aria-expanded", "true");
    expect(
      await screen.findByRole("option", { name: "Medium (1.5 GB)" }),
    ).toBeVisible();

    rerender(<Harness disabled />);
    expect(input).toBeDisabled();
    expect(input).toHaveAttribute("aria-expanded", "false");

    rerender(<Harness disabled={false} />);
    expect(input).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.queryByRole("option", { name: "Medium (1.5 GB)" }),
    ).not.toBeInTheDocument();
  });

  it("does not emit redundant onChange when re-selecting the already-active option", async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    customRender(<Harness initial="medium" onValueChange={onValueChange} />);

    const input = screen.getByRole("combobox", { name: "Model" });
    await user.click(input);
    await user.click(
      await screen.findByRole("option", { name: "Medium (1.5 GB)" }),
    );
    expect(onValueChange).not.toHaveBeenCalled();

    await user.click(input);
    await user.keyboard("{Enter}");
    expect(onValueChange).not.toHaveBeenCalled();
  });

  it("deduplicates repeated option values and enforces limit while still matching filtered items past limit", async () => {
    const user = userEvent.setup();
    const options = [
      { value: "alpha", label: "Alpha First" },
      { value: "alpha", label: "Alpha Duplicate" },
      { value: "beta", label: "Beta" },
      { value: "gamma", label: "Gamma Special" },
    ];
    customRender(<Harness options={options} limit={2} />);

    const input = screen.getByRole("combobox", { name: "Model" });
    await user.click(input);

    const initialOptions = await screen.findAllByRole("option");
    expect(initialOptions).toHaveLength(2);
    expect(initialOptions[0]).toHaveTextContent("Alpha First");
    expect(initialOptions[1]).toHaveTextContent("Beta");
    expect(
      screen.queryByRole("option", { name: "Alpha Duplicate" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "Gamma Special" }),
    ).not.toBeInTheDocument();

    await user.type(input, "gamma");
    expect(
      await screen.findByRole("option", { name: "Gamma Special" }),
    ).toBeVisible();
  });
});

import userEvent from "@testing-library/user-event";
import { describe, expect, it, vitest } from "vitest";
import { customRender, screen } from "@/tests";
import ChipInput from "./ChipInput";

describe("ChipInput", () => {
  const existedValues = ["value_1", "value_2"];

  it("should work with default value", () => {
    customRender(<ChipInput defaultValue={existedValues}></ChipInput>);

    existedValues.forEach((value) => {
      expect(screen.getByText(value)).toBeInTheDocument();
    });
  });

  it("should work with value", () => {
    customRender(<ChipInput value={existedValues}></ChipInput>);

    existedValues.forEach((value) => {
      expect(screen.getByText(value)).toBeInTheDocument();
    });
  });

  it("should allow user to create a new value", async () => {
    const user = userEvent.setup();
    const typedValue = "value_3";
    const mockedFn = vitest.fn();

    customRender(
      <ChipInput
        label="Tags"
        value={existedValues}
        onChange={mockedFn}
      ></ChipInput>,
    );

    const element = screen.getByRole("combobox", { name: "Tags" });

    await user.type(element, `${typedValue}{Enter}`);

    expect(mockedFn).toHaveBeenCalledTimes(1);
    expect(mockedFn).toHaveBeenCalledWith([...existedValues, typedValue]);
  });
});

import { customRender, screen } from "@/tests";
import HistoryProvider from "./HistoryProvider";

it("marks provider MT and AI translations and exempts user-owned providers and action 6", () => {
  const view = customRender(
    <HistoryProvider provider="subdl" aiTranslated action={1} />,
  );
  expect(screen.getByText("subdl")).toBeInTheDocument();
  expect(screen.getByLabelText("AI-translated by provider")).toHaveTextContent(
    "AI",
  );

  // Third-party machine translation shows orange MT badge (beats AI if both set).
  view.rerender(
    <HistoryProvider
      provider="subtitlecat"
      aiTranslated
      machineTranslated
      action={1}
    />,
  );
  expect(
    screen.getByLabelText("Machine-translated by provider"),
  ).toHaveTextContent("MT");
  expect(screen.queryByText("AI")).not.toBeInTheDocument();

  // Plain human provider row shows neither badge.
  view.rerender(
    <HistoryProvider
      provider="subdl"
      aiTranslated={false}
      machineTranslated={false}
      action={1}
    />,
  );
  expect(screen.queryByText("AI")).not.toBeInTheDocument();
  expect(screen.queryByText("MT")).not.toBeInTheDocument();

  // Host translation action=6 never shows third-party AI/MT badges.
  view.rerender(
    <HistoryProvider
      provider="translator"
      aiTranslated
      machineTranslated
      action={6}
    />,
  );
  expect(screen.queryByText("AI")).not.toBeInTheDocument();
  expect(screen.queryByText("MT")).not.toBeInTheDocument();

  // User-owned autotranslate and whisperai never show third-party AI/MT badges.
  view.rerender(
    <HistoryProvider
      provider="autotranslate"
      aiTranslated
      machineTranslated
      action={1}
    />,
  );
  expect(screen.queryByText("AI")).not.toBeInTheDocument();
  expect(screen.queryByText("MT")).not.toBeInTheDocument();

  view.rerender(
    <HistoryProvider
      provider="whisperai"
      aiTranslated
      machineTranslated
      action={1}
    />,
  );
  expect(screen.queryByText("AI")).not.toBeInTheDocument();
  expect(screen.queryByText("MT")).not.toBeInTheDocument();
});

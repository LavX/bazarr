import { customRender, screen } from "@/tests";
import CriticalError from "./CriticalError";
import NotFound from "./NotFound";
import UIError from "./UIError";

describe("Not found page", () => {
  it("should display message", () => {
    customRender(<NotFound />);

    expect(screen.getByText("404")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Page not found. The page you requested does not exist.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Go to Home" }),
    ).toBeInTheDocument();
  });
});

describe("Critical error page", () => {
  it("should display error", () => {
    customRender(<CriticalError message="Test error"></CriticalError>);

    expect(screen.getByText("Something is wrong!")).toBeInTheDocument();
    expect(screen.getByText("Test error")).toBeInTheDocument();
  });
});

describe("UI error page", () => {
  it("should display error", () => {
    customRender(<UIError error={new Error("Test error")}></UIError>);

    expect(screen.getByText("Oops! UI is crashed!")).toBeInTheDocument();
    expect(screen.getByText(/Test error/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Reload Page" }),
    ).toBeInTheDocument();
  });
});

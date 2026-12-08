import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ErrorBoundary from "@/components/ErrorBoundary";
import { customRender, screen } from "@/tests";
import * as chunkReload from "@/utilities/chunkReload";

function ThrowingChild({ error }: { error: Error }): never {
  throw error;
}

describe("ErrorBoundary", () => {
  beforeEach(() => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("triggers chunk reload without showing UI crash when recovery succeeds", () => {
    const spy = vi
      .spyOn(chunkReload, "tryRecoverChunkError")
      .mockReturnValue(true);

    customRender(
      <ErrorBoundary>
        <ThrowingChild
          error={
            new TypeError(
              "Failed to fetch dynamically imported module: http://host/assets/SubtitleEditor-old.js",
            )
          }
        />
      </ErrorBoundary>,
    );

    expect(spy).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Oops! UI is crashed!")).not.toBeInTheDocument();
  });

  it("renders UI crash when chunk recovery is suppressed by cooldown or for non-chunk errors", () => {
    vi.spyOn(chunkReload, "tryRecoverChunkError").mockReturnValue(false);

    customRender(
      <ErrorBoundary>
        <ThrowingChild
          error={
            new TypeError(
              "Failed to fetch dynamically imported module: http://host/assets/SubtitleEditor-old.js",
            )
          }
        />
      </ErrorBoundary>,
    );

    expect(screen.getByText("Oops! UI is crashed!")).toBeInTheDocument();

    customRender(
      <ErrorBoundary>
        <ThrowingChild error={new Error("Unexpected render error")} />
      </ErrorBoundary>,
    );

    expect(
      screen.getAllByText("Oops! UI is crashed!").length,
    ).toBeGreaterThanOrEqual(1);
  });
});

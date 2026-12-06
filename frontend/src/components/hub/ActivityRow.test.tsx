import { describe, expect, it } from "vitest";
import type { ProviderHubJob } from "@/apis/raw/providerHub";
import { ActivityRow } from "@/components/hub/ActivityRow";
import { customRender, screen } from "@/tests";

function makeJob(overrides: Partial<ProviderHubJob> = {}): ProviderHubJob {
  return {
    id: "job-1",
    action: "install",
    state: "completed",
    target_kind: "provider",
    target_id: "demo",
    target_name: "Demo Provider",
    ...overrides,
  };
}

describe("ActivityRow", () => {
  it("renders a hyphen fallback instead of an em dash when timestamps are absent", () => {
    const { container } = customRender(
      <ActivityRow job={makeJob({ created_at: null, updated_at: null })} />,
    );
    expect(screen.getByText("-")).toBeInTheDocument();
    expect(container.textContent).not.toContain("\u2014");
  });

  it("renders relative time when a timestamp is present", () => {
    const recent = new Date(Date.now() - 30_000).toISOString();
    customRender(<ActivityRow job={makeJob({ updated_at: recent })} />);
    expect(screen.queryByText("-")).not.toBeInTheDocument();
  });
});

import { ReactNode } from "react";
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ProviderHubCatalog,
  ProviderHubCatalogEntry,
  ProviderHubInstallation,
} from "@/apis/raw/providerHub";
import type { PluginConsentProps } from "@/components/plugin-consent/PluginConsent";
import { NOTHING_WRITTEN } from "@/pages/Setup/steps/types";
import { StepBusyProvider } from "@/pages/Setup/useStepBusy";
import PluginsStep from "./PluginsStep";

const mockCatalog = vi.fn<
  () => {
    data?: ProviderHubCatalog;
    isPending: boolean;
    isError: boolean;
    isFetching: boolean;
    error?: unknown;
    refetch: ReturnType<typeof vi.fn>;
  }
>();

const mockInstallations = vi.fn<
  () => {
    data?: ProviderHubInstallation[];
    isPending: boolean;
  }
>();

const mockRefreshMutate = vi.fn();

vi.mock("@/apis/hooks/plugins", () => ({
  usePluginCatalog: () => mockCatalog(),
  usePluginInstallations: () => mockInstallations(),
  usePluginRefreshCatalog: () => ({
    mutate: mockRefreshMutate,
    isPending: false,
  }),
}));

vi.mock("@/components/plugin-consent/PluginConsent", () => ({
  default: ({
    target,
    stepLabel,
    hasMoreInQueue,
    onDone,
    onClose,
    onError,
    onStopQueue,
  }: PluginConsentProps) => {
    if (!target) {
      return null;
    }
    const verb =
      target.action === "install" && target.wording === "update"
        ? "Update"
        : "Install";
    return (
      <div role="dialog" aria-label={`Consent for ${target.pluginId}`}>
        <h2>
          {verb} {target.name ?? target.pluginId}?
          {stepLabel ? ` (${stepLabel})` : ""}
        </h2>
        {target.action === "install" && <span>version:{target.version}</span>}
        <button
          type="button"
          onClick={() => {
            onDone?.(target);
            onClose();
          }}
        >
          Confirm install
        </button>
        <button
          type="button"
          onClick={() => {
            onError?.(target, "Network timeout during install");
            onClose();
          }}
        >
          Fail install
        </button>
        {hasMoreInQueue && onStopQueue && (
          <button
            type="button"
            onClick={() => {
              onError?.(target, "Stopped on error");
              onStopQueue();
            }}
          >
            Stop remaining
          </button>
        )}
        <button type="button" onClick={onClose}>
          Decline consent
        </button>
      </div>
    );
  },
}));

function makeEntry(
  providerId: string,
  name: string,
  kind: string,
  description = `${name} description`,
  blockedReason?: string,
  version = "1.0.0",
): ProviderHubCatalogEntry {
  return {
    // eslint-disable-next-line camelcase -- API transport field.
    provider_id: providerId,
    name,
    version,
    source: "official_plugins",
    trusted: true,
    // eslint-disable-next-line camelcase -- API transport field.
    ...(blockedReason ? { blocked_reason: blockedReason } : {}),
    manifest: { kind, description },
  };
}

function renderStep(ui: ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MantineProvider>
      <QueryClientProvider client={client}>
        <StepBusyProvider>{ui}</StepBusyProvider>
      </QueryClientProvider>
    </MantineProvider>,
  );
}

const SAMPLE_CATALOG: ProviderHubCatalog = {
  sources: [],
  entries: [
    makeEntry("ai_repair", "AI Subtitle Repair", "post_processor"),
    makeEntry("context_memory", "Per-Title Context Memory", "extension"),
    makeEntry("context_sources", "External Context Sources", "extension"),
    makeEntry("workflow", "Subtitle Workflows", "automation"),
    makeEntry("ai_translator", "AI Subtitle Translator", "translator"),
    makeEntry("whisper", "WhisperAI", "transcription"),
  ],
};

describe("PluginsStep", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockCatalog.mockReturnValue({
      data: SAMPLE_CATALOG,
      isPending: false,
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    });
    mockInstallations.mockReturnValue({
      data: [],
      isPending: false,
    });
  });

  it("renders Recommended and More plugins, excludes translators, and marks installed plugins disabled", () => {
    mockInstallations.mockReturnValue({
      data: [
        {
          // eslint-disable-next-line camelcase -- API transport field.
          provider_id: "ai_repair",
          name: "AI Subtitle Repair",
          state: "active",
        },
      ],
      isPending: false,
    });

    renderStep(<PluginsStep onNext={vi.fn()} />);

    expect(
      screen.getByRole("heading", { name: "Recommended" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "More plugins" }),
    ).toBeInTheDocument();

    expect(screen.getByText("AI Subtitle Repair")).toBeInTheDocument();
    expect(screen.getByText("Per-Title Context Memory")).toBeInTheDocument();
    expect(screen.getByText("WhisperAI")).toBeInTheDocument();
    expect(
      screen.queryByText("AI Subtitle Translator"),
    ).not.toBeInTheDocument();

    const repairBox = screen.getByRole("checkbox", {
      name: "AI Subtitle Repair",
    });
    expect(repairBox).toBeDisabled();
    expect(repairBox).toBeChecked();
    expect(screen.getByText("Installed")).toBeInTheDocument();
  });

  it("selects recommended plugins and runs sequential consent queue with install, decline, and error states", async () => {
    const user = userEvent.setup();
    const onNext = vi.fn();
    const onWritten = vi.fn();

    renderStep(<PluginsStep onNext={onNext} onWritten={onWritten} />);

    await user.click(
      screen.getByRole("button", { name: "Select recommended" }),
    );
    expect(
      screen.getByRole("button", { name: "Install selected (4)" }),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Install selected (4)" }),
    );

    // 1 of 4: ai_repair -> Confirm install
    expect(
      screen.getByRole("heading", {
        name: "Install AI Subtitle Repair? (1 of 4)",
      }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Confirm install" }));

    // 2 of 4: context_memory -> Decline consent
    expect(
      await screen.findByRole("heading", {
        name: "Install Per-Title Context Memory? (2 of 4)",
      }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Decline consent" }));

    // 3 of 4: context_sources -> Fail install
    expect(
      await screen.findByRole("heading", {
        name: "Install External Context Sources? (3 of 4)",
      }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Fail install" }));

    // 4 of 4: workflow -> Confirm install
    expect(
      await screen.findByRole("heading", {
        name: "Install Subtitle Workflows? (4 of 4)",
      }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Confirm install" }));

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    expect(onWritten).toHaveBeenCalledTimes(2);
    expect(screen.getAllByText("Installed")).toHaveLength(2);
    expect(screen.getByText("Skipped")).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(
      screen.getByText("Network timeout during install"),
    ).toBeInTheDocument();

    // Since at least one plugin installed, Continue advances as answered.
    await user.click(screen.getByRole("button", { name: "Continue" }));
    expect(onNext).toHaveBeenCalledWith();
  });

  it("advances with NOTHING_WRITTEN when nothing was installed", async () => {
    const user = userEvent.setup();
    const onNext = vi.fn();

    renderStep(<PluginsStep onNext={onNext} />);

    await user.click(screen.getByRole("button", { name: "Continue" }));
    expect(onNext).toHaveBeenCalledWith(NOTHING_WRITTEN);
  });

  it("shows an inline alert and keeps Continue enabled when catalog loading fails", async () => {
    const user = userEvent.setup();
    const onNext = vi.fn();
    const refetch = vi.fn();
    mockCatalog.mockReturnValue({
      data: undefined,
      isPending: false,
      isError: true,
      isFetching: false,
      error: new Error("Catalog offline"),
      refetch,
    });

    renderStep(<PluginsStep onNext={onNext} />);

    expect(
      screen.getByText("Could not load the plugin catalog"),
    ).toBeInTheDocument();
    expect(screen.getByText("Catalog offline")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Continue" }));
    expect(onNext).toHaveBeenCalledWith(NOTHING_WRITTEN);
  });

  it("marks a plugin Failed (not Skipped) when consent loading fails and advances the queue", async () => {
    const user = userEvent.setup();
    const onWritten = vi.fn();

    renderStep(<PluginsStep onNext={vi.fn()} onWritten={onWritten} />);

    await user.click(
      screen.getByRole("checkbox", { name: "AI Subtitle Repair" }),
    );
    await user.click(
      screen.getByRole("checkbox", { name: "Per-Title Context Memory" }),
    );
    await user.click(
      screen.getByRole("button", { name: "Install selected (2)" }),
    );

    // 1 of 2: consent load fails -> closes with onError -> marked Failed, queue advances to 2 of 2.
    expect(
      screen.getByRole("heading", {
        name: "Install AI Subtitle Repair? (1 of 2)",
      }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Fail install" }));

    // 2 of 2: succeeds cleanly.
    expect(
      await screen.findByRole("heading", {
        name: "Install Per-Title Context Memory? (2 of 2)",
      }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Confirm install" }));

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    expect(onWritten).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.queryByText("Skipped")).not.toBeInTheDocument();
    expect(screen.getByText("Installed")).toBeInTheDocument();
    expect(
      screen.getByText("Network timeout during install"),
    ).toBeInTheDocument();
  });

  it("disables blocked OCI plugins before selection, shows Unavailable + guide link, and excludes them from Select recommended", async () => {
    const user = userEvent.setup();
    mockCatalog.mockReturnValue({
      data: {
        sources: [],
        entries: [
          makeEntry("ai_repair", "AI Subtitle Repair", "post_processor"),
          makeEntry(
            "context_memory",
            "Per-Title Context Memory",
            "extension",
            "Context memory",
            "Requires newer host version",
          ),
          makeEntry(
            "ai_harness",
            "AI Harness",
            "helper",
            "Managed CLI runner",
            "needs the oci daemon runtime, which this Bazarr+ does not provide",
          ),
        ],
      },
      isPending: false,
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    });

    renderStep(<PluginsStep onNext={vi.fn()} />);

    const harnessBox = screen.getByRole("checkbox", { name: "AI Harness" });
    expect(harnessBox).toBeDisabled();
    expect(harnessBox).not.toBeChecked();

    expect(screen.getAllByText("Unavailable")).toHaveLength(2);
    expect(screen.getByText("BAZARR_MANAGED_CONTAINERS=true")).toBeVisible();
    const guideLink = screen.getByRole("link", {
      name: "Managed container setup guide",
    });
    expect(guideLink).toHaveAttribute(
      "href",
      "https://lavx.github.io/bazarr/guides/managed-services.html",
    );
    expect(screen.getByText("Requires newer host version")).toBeVisible();

    await user.click(
      screen.getByRole("button", { name: "Select recommended" }),
    );
    // Only ai_repair is installable; context_memory is blocked.
    expect(
      screen.getByRole("button", { name: "Install selected (1)" }),
    ).toBeInTheDocument();
  });

  it("lets Stop remaining exit the entire sequential queue cleanly from inside the modal", async () => {
    const user = userEvent.setup();
    renderStep(<PluginsStep onNext={vi.fn()} />);

    await user.click(
      screen.getByRole("checkbox", { name: "AI Subtitle Repair" }),
    );
    await user.click(
      screen.getByRole("checkbox", { name: "Per-Title Context Memory" }),
    );
    await user.click(
      screen.getByRole("button", { name: "Install selected (2)" }),
    );

    expect(
      screen.getByRole("heading", {
        name: "Install AI Subtitle Repair? (1 of 2)",
      }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Stop remaining" }));

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.getByText("Stopped on error")).toBeInTheDocument();
    expect(screen.getByText("Skipped")).toBeInTheDocument();
  });

  it("refreshes catalog once on mount, installs the latest version, and offers updates for outdated installed plugins", async () => {
    const user = userEvent.setup();
    mockCatalog.mockReturnValue({
      data: {
        sources: [],
        entries: [
          makeEntry(
            "ai_repair",
            "AI Subtitle Repair",
            "post_processor",
            "Repair",
            undefined,
            "1.2.0",
          ),
          makeEntry(
            "ai_repair",
            "AI Subtitle Repair",
            "post_processor",
            "Repair",
            undefined,
            "1.10.0",
          ),
          makeEntry(
            "context_memory",
            "Per-Title Context Memory",
            "extension",
            "Memory",
            undefined,
            "1.0.0",
          ),
        ],
      },
      isPending: false,
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    });
    mockInstallations.mockReturnValue({
      data: [
        {
          // eslint-disable-next-line camelcase -- API transport field.
          provider_id: "ai_repair",
          name: "AI Subtitle Repair",
          // eslint-disable-next-line camelcase -- API transport field.
          active_version: "1.0.0",
          state: "active",
        },
        {
          // eslint-disable-next-line camelcase -- API transport field.
          provider_id: "context_memory",
          name: "Per-Title Context Memory",
          // eslint-disable-next-line camelcase -- API transport field.
          active_version: "1.0.0",
          state: "active",
        },
      ],
      isPending: false,
    });

    renderStep(<PluginsStep onNext={vi.fn()} onWritten={vi.fn()} />);

    expect(mockRefreshMutate).toHaveBeenCalledTimes(1);

    // context_memory is already at latest 1.0.0 -> Installed and disabled.
    const memoryBox = screen.getByRole("checkbox", {
      name: "Per-Title Context Memory",
    });
    expect(memoryBox).toBeDisabled();
    expect(memoryBox).toBeChecked();
    expect(screen.getByText("Installed")).toBeInTheDocument();

    // ai_repair is outdated (1.0.0 -> 1.10.0) -> Update available and selectable.
    const repairBox = screen.getByRole("checkbox", {
      name: "AI Subtitle Repair",
    });
    expect(repairBox).toBeEnabled();
    expect(screen.getByText("Update available")).toBeInTheDocument();
    expect(screen.getByText("v1.0.0 -> v1.10.0")).toBeInTheDocument();

    await user.click(repairBox);
    await user.click(
      screen.getByRole("button", { name: "Install selected (1)" }),
    );

    expect(
      screen.getByRole("heading", { name: "Update AI Subtitle Repair?" }),
    ).toBeInTheDocument();
    expect(screen.getByText("version:1.10.0")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Confirm install" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(screen.getAllByText("Installed")).toHaveLength(2);
  });
});

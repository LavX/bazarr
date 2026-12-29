/* eslint-disable camelcase -- API fixtures retain transport field names. */
import { createMemoryRouter, RouterProvider } from "react-router";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { AllProviders } from "@/providers";
import { rawRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import GeneralSettings from ".";

function renderGeneralSettings() {
  const router = createMemoryRouter(
    [
      { path: "/settings/general", element: <GeneralSettings /> },
      { path: "/system/status", element: <div>System Status Page</div> },
    ],
    { initialEntries: ["/settings/general"] },
  );
  rawRender(
    <AllProviders>
      <RouterProvider router={router} />
    </AllProviders>,
  );
  return router;
}

beforeEach(() => {
  queryClient.clear();
  server.use(
    http.get("/api/system/settings", () =>
      HttpResponse.json({
        general: {
          theme: "auto",
          provider_hub_sandbox: true,
        },
      }),
    ),
    http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
  );
});

describe("ProviderSandboxSetting in Settings > General > Security", () => {
  it("saves the subtitle provider sandbox switch and shows the notice when providers run without it", async () => {
    const submitted: FormData[] = [];
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            sandbox: {
              providers: {
                enabled: true,
                state: "unsandboxed",
                notice:
                  "Subtitle provider plugins run without the sandbox on this host: no Landlock.",
                unsandboxed: [],
              },
            },
          },
        }),
      ),
      http.post("/api/system/settings", async ({ request }) => {
        submitted.push(await request.formData());
        return new HttpResponse(null, { status: 204 });
      }),
    );

    renderGeneralSettings();
    const user = userEvent.setup();

    const toggle = await screen.findByRole("switch", {
      name: "Sandbox subtitle provider plugins",
    });
    await waitFor(() => expect(toggle).toBeChecked());

    // Placed inside Settings > General > Security, after Enable CORS headers and before Jobs Manager.
    const securityHeading = screen.getByRole("heading", { name: "Security" });
    const corsSwitch = screen.getByRole("switch", {
      name: "Enable CORS headers",
    });
    const jobsHeading = screen.getByRole("heading", { name: "Jobs Manager" });
    expect(
      securityHeading.compareDocumentPosition(corsSwitch) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      corsSwitch.compareDocumentPosition(toggle) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      toggle.compareDocumentPosition(jobsHeading) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    const alert = await screen.findByRole("alert");
    expect(alert).not.toHaveClass("mantine-Alert-root");
    expect(
      within(alert).getByText("Running without the sandbox"),
    ).toBeInTheDocument();
    expect(
      within(alert).getByText(
        /run without the sandbox on this host: no Landlock/,
      ),
    ).toBeInTheDocument();
    expect(
      within(alert).getByRole("link", { name: "System > Status" }),
    ).toHaveAttribute("href", "/system/status");

    await user.click(toggle);
    await user.click(
      await screen.findByRole("button", { name: /Save 1 pending change/ }),
    );
    await waitFor(() => expect(submitted).toHaveLength(1));
    expect(submitted[0].get("settings-general-provider_hub_sandbox")).toBe(
      "false",
    );
  });

  it("renders Sandbox with gaps in subtle banner markup rather than a Mantine Alert", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            sandbox: {
              providers: {
                enabled: true,
                state: "partial",
                notice:
                  "Subtitle provider plugins are sandboxed, and cannot read the configuration or the database. This kernel has Landlock ABI 3, which leaves gaps: network connections to Bazarr+ are not blocked.",
                unsandboxed: [],
              },
            },
          },
        }),
      ),
    );

    renderGeneralSettings();

    const alert = await screen.findByRole("alert");
    expect(alert).not.toHaveClass("mantine-Alert-root");
    expect(alert.className).toMatch(/banner-warning/);
    expect(within(alert).getByText("Sandbox with gaps")).toBeInTheDocument();
    expect(
      within(alert).getByText(/This kernel has Landlock ABI 3/),
    ).toBeInTheDocument();
    expect(
      within(alert).getByRole("link", { name: "System > Status" }),
    ).toHaveAttribute("href", "/system/status");
  });

  it("titles a refused provider start as not started with danger banner styling", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            sandbox: {
              providers: {
                enabled: true,
                state: "blocked",
                notice:
                  "The sandbox could not be applied to embeddedsubtitles, so it was not started.",
                unsandboxed: [],
                blocked: ["embeddedsubtitles"],
              },
            },
          },
        }),
      ),
    );

    renderGeneralSettings();

    const alert = await screen.findByRole("alert");
    expect(alert).not.toHaveClass("mantine-Alert-root");
    expect(alert.className).toMatch(/banner-danger/);
    expect(within(alert).getByText("Provider not started")).toBeInTheDocument();
    expect(screen.queryByText("Running without the sandbox")).toBeNull();
  });

  it("toggles the collapsible sandboxing details and links to System > Status", async () => {
    renderGeneralSettings();
    const user = userEvent.setup();

    const disclosure = await screen.findByRole("button", {
      name: "How provider sandboxing works",
    });
    expect(disclosure).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.queryByText(/On kernels before Landlock ABI 4/),
    ).not.toBeVisible();

    await user.click(disclosure);
    expect(disclosure).toHaveAttribute("aria-expanded", "true");
    await waitFor(() =>
      expect(
        screen.getByText(/On kernels before Landlock ABI 4/),
      ).toBeVisible(),
    );
    expect(
      screen.getByRole("link", { name: "System > Status" }),
    ).toHaveAttribute("href", "/system/status");

    await user.click(disclosure);
    expect(disclosure).toHaveAttribute("aria-expanded", "false");
    await waitFor(() =>
      expect(
        screen.queryByText(/On kernels before Landlock ABI 4/),
      ).not.toBeVisible(),
    );
  });

  it("shows the provider sandbox notice once the pending host check has answered", async () => {
    let answered = false;
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            sandbox: answered
              ? {
                  pending: false,
                  providers: {
                    enabled: true,
                    state: "unsandboxed",
                    notice:
                      "Subtitle provider plugins run without the sandbox on this host: no Landlock.",
                    unsandboxed: [],
                  },
                }
              : {
                  pending: true,
                  providers: {
                    enabled: true,
                    state: "pending",
                    notice: null,
                    unsandboxed: [],
                  },
                },
          },
        }),
      ),
    );

    renderGeneralSettings();

    await screen.findByRole("switch", {
      name: "Sandbox subtitle provider plugins",
    });
    expect(
      screen.queryByText(/run without the sandbox on this host/),
    ).toBeNull();
    answered = true;
    expect(
      await screen.findByText(
        /run without the sandbox on this host: no Landlock/,
        undefined,
        {
          timeout: 10000,
        },
      ),
    ).toBeInTheDocument();
  }, 20000);
});

/* eslint-disable camelcase */

import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import SettingsNotificationsView from "@/pages/Settings/Notifications";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

describe("SettingsNotificationsView", () => {
  let savedFormEntries: Array<[string, FormDataEntryValue]>;

  beforeEach(() => {
    savedFormEntries = [];
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: {
            theme: "auto",
            dont_notify_manual_actions: false,
            notify_if_nothing_is_missing_for_signalr_event: false,
            enhanced_notifications: false,
          },
          notifications: {
            providers: [],
          },
        }),
      ),
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
      http.post("/api/system/settings", async ({ request }) => {
        const formData = await request.formData();
        savedFormEntries = Array.from(formData.entries());
        return new HttpResponse(null, { status: 204 });
      }),
    );
  });

  it("renders the enhanced notifications toggle and compatibility warning", async () => {
    customRender(<SettingsNotificationsView />);

    const toggle = await screen.findByRole("switch", {
      name: "Enhanced notifications",
    });
    expect(toggle).toBeInTheDocument();
    expect(toggle).not.toBeChecked();
    expect(
      screen.getByText(/Form, XML and JSON providers keep the legacy payload/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /Third-party software that parses Bazarr notifications/i,
      ),
    ).toBeInTheDocument();
  });

  it("submits enhanced_notifications when toggled and saved", async () => {
    const user = userEvent.setup();
    customRender(<SettingsNotificationsView />);

    const toggle = await screen.findByRole("switch", {
      name: "Enhanced notifications",
    });
    await user.click(toggle);
    expect(toggle).toBeChecked();

    await user.click(
      await screen.findByRole("button", { name: "Save 1 pending change" }),
    );

    await waitFor(() => {
      expect(savedFormEntries).toContainEqual([
        "settings-general-enhanced_notifications",
        "true",
      ]);
    });
  });
});

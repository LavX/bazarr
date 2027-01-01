/* eslint-disable camelcase */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import apiClient from "@/apis/raw/client";
import AccountView from "@/pages/Account";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import { useSessionFixture } from "@/tests/session";

describe("Account page", () => {
  it("changes own password under form auth and reveals and rotates own API key", async () => {
    useSessionFixture(["discover.search", "library.read"], {
      user: { id: 5, username: "viewer1", is_bootstrap: false },
      role: { id: 3, slug: "viewer", name: "Viewer", builtin: false },
      auth: { type: "form", password_min_length: 8 },
    });

    let pwBody: Record<string, string> | null = null;
    server.use(
      http.post("/api/system/session/password", async ({ request }) => {
        pwBody = (await request.json()) as Record<string, string>;
        return new HttpResponse(null, { status: 204 });
      }),
      http.post("/api/system/session/api-key/rotate", () =>
        HttpResponse.json({
          api_key: "fresh-own-api-key-abcdef",
          api_key_prefix: "fres",
        }),
      ),
    );

    const reconnectSpy = vi.spyOn(apiClient, "reconnectSocket");
    const onReload = vi.fn();
    const user = userEvent.setup();
    customRender(<AccountView onReload={onReload} />);

    expect(
      await screen.findByText(/signed in as viewer1 \(viewer\)/i),
    ).toBeInTheDocument();
    expect(screen.getByText("library.read")).toBeInTheDocument();

    await user.type(
      screen.getByLabelText(/^current password/i),
      "old-pass-123",
    );
    await user.type(screen.getByLabelText(/^new password/i), "new-pass-456");
    await user.type(
      screen.getByLabelText(/^confirm new password/i),
      "new-pass-456",
    );
    await user.click(screen.getByRole("button", { name: /change password/i }));

    await waitFor(() => {
      expect(pwBody).toEqual({
        current_password: "old-pass-123",
        new_password: "new-pass-456",
      });
    });
    expect(reconnectSpy).toHaveBeenCalledTimes(1);

    // Reveal own key from Environment.apiKey.
    await user.click(screen.getByRole("button", { name: /reveal key/i }));
    expect(await screen.findByText("test-api-key")).toBeInTheDocument();

    // Rotate own key warns about webhooks and open tabs, shows new key once, and reloads on close.
    await user.click(screen.getByRole("button", { name: /rotate key/i }));
    expect(
      await screen.findByText(/other open browser tab/i),
    ).toBeInTheDocument();
    const confirmButtons = screen.getAllByRole("button", {
      name: /rotate key/i,
    });
    await user.click(confirmButtons[confirmButtons.length - 1]);

    expect(
      await screen.findByText("fresh-own-api-key-abcdef"),
    ).toBeInTheDocument();
    expect(reconnectSpy).toHaveBeenCalledTimes(2);
    reconnectSpy.mockRestore();
    await user.click(screen.getByRole("button", { name: /^done$/i }));
    expect(onReload).toHaveBeenCalledTimes(1);
  });

  it("disables password changes with a clear hint under no-login and basic auth", async () => {
    useSessionFixture(["admin"], {
      user: { id: 1, username: null, is_bootstrap: true },
      auth: { type: null, password_min_length: 8 },
    });
    const { unmount } = customRender(<AccountView />);
    expect(
      await screen.findByText(/sign-in is turned off for this installation/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /change password/i }),
    ).not.toBeInTheDocument();
    unmount();

    useSessionFixture(["discover.search"], {
      user: { id: 2, username: "basicuser", is_bootstrap: false },
      auth: { type: "basic", password_min_length: 8 },
    });
    customRender(<AccountView />);
    expect(
      await screen.findByText(/http basic authentication/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /change password/i }),
    ).not.toBeInTheDocument();
  });
});

/* eslint-disable camelcase */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import type { RoleItem, UserAccount } from "@/apis/raw/users";
import { forgetPasswordConfirmation } from "@/modules/passwordConfirm";
import RolesPanel from "@/pages/Settings/Users/RolesPanel";
import UsersPanel from "@/pages/Settings/Users/UsersPanel";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import { useSessionFixture } from "@/tests/session";
import { PERMISSIONS } from "@/types/session";

const ADMIN_ROLE: RoleItem = {
  id: 1,
  slug: "administrator",
  name: "Administrator",
  permissions: [...PERMISSIONS],
  builtin: true,
  user_count: 1,
};

const SEARCHER_ROLE: RoleItem = {
  id: 2,
  slug: "searcher",
  name: "Searcher",
  permissions: ["discover.search"],
  builtin: false,
  user_count: 1,
};

const VIEWER_ROLE: RoleItem = {
  id: 3,
  slug: "viewer",
  name: "Viewer",
  permissions: ["discover.search", "library.read"],
  builtin: false,
  user_count: 0,
};

const ADMIN_USER: UserAccount = {
  id: 1,
  username: "admin",
  role_id: 1,
  role_slug: "administrator",
  role_name: "Administrator",
  permissions: [...PERMISSIONS],
  enabled: true,
  is_bootstrap: true,
  has_password: true,
  api_key_prefix: "adm1",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  last_used_at: null,
  last_login_at: "2026-01-02T00:00:00Z",
};

const RECENT_USER: UserAccount = {
  id: 2,
  username: "user1",
  role_id: 2,
  role_slug: "searcher",
  role_name: "Searcher",
  permissions: ["discover.search"],
  enabled: true,
  is_bootstrap: false,
  has_password: true,
  api_key_prefix: "usr1",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  last_used_at: new Date(Date.now() - 30 * 60 * 1000).toISOString(),
  last_login_at: "2026-01-03T00:00:00Z",
};

function setupUsersHandlers(users = [ADMIN_USER, RECENT_USER]) {
  server.use(
    http.get("/api/system/users", () => HttpResponse.json({ data: users })),
    http.get("/api/system/roles", () =>
      HttpResponse.json({
        data: [ADMIN_ROLE, SEARCHER_ROLE, VIEWER_ROLE],
        permissions: [],
      }),
    ),
  );
}

describe("Settings > UsersPanel", () => {
  it("creates a user and reveals their API key once", async () => {
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: "admin", is_bootstrap: true },
      auth: { type: "form", password_min_length: 8 },
    });
    setupUsersHandlers();
    let createdPayload: Record<string, unknown> | null = null;
    server.use(
      http.post("/api/system/users", async ({ request }) => {
        createdPayload = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(
          {
            data: {
              ...RECENT_USER,
              id: 3,
              username: "user2",
              api_key_prefix: "newk",
            },
            api_key: "new-user-one-time-key-123456",
          },
          { status: 201 },
        );
      }),
    );

    const user = userEvent.setup();
    customRender(<UsersPanel />);

    expect(await screen.findByText("admin")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /add user/i }));

    await user.type(await screen.findByLabelText(/username/i), "user2");
    await user.type(
      screen.getByLabelText(/password/i, { selector: "input" }),
      "strongpass123",
    );
    await user.click(screen.getByRole("button", { name: /create user/i }));

    expect(
      await screen.findByText("new-user-one-time-key-123456"),
    ).toBeInTheDocument();
    expect(createdPayload).toMatchObject({
      username: "user2",
      password: "strongpass123",
    });
  });

  it("warns about recent key use before rotating and reveals the new key once", async () => {
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: "admin", is_bootstrap: true },
      auth: { type: "form", password_min_length: 8 },
    });
    setupUsersHandlers();
    server.use(
      http.post("/api/system/users/2/api-key/rotate", () =>
        HttpResponse.json({
          data: { ...RECENT_USER, api_key_prefix: "rot9" },
          api_key: "rotated-secret-key-987654",
        }),
      ),
    );

    const user = userEvent.setup();
    customRender(<UsersPanel />);

    expect(await screen.findByText("user1")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Actions for user1" }));
    await user.click(
      await screen.findByRole("menuitem", { name: /rotate api key/i }),
    );

    expect(
      await screen.findByText(/used within the last 24 hours/i),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^rotate key$/i }));
    expect(
      await screen.findByText("rotated-secret-key-987654"),
    ).toBeInTheDocument();
  });

  it("disables delete for self, bootstrap admin, and last administrator", async () => {
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: "admin", is_bootstrap: true },
      auth: { type: "form", password_min_length: 8 },
    });
    setupUsersHandlers();

    const user = userEvent.setup();
    customRender(<UsersPanel />);

    expect(await screen.findByText("admin")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Actions for admin" }));
    const deleteAdmin = await screen.findByRole("menuitem", {
      name: /delete user/i,
    });
    expect(deleteAdmin).toHaveAttribute("data-disabled", "true");
  });

  it("guides a no-login install through turning on sign-in and reloads", async () => {
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: null, is_bootstrap: true },
      auth: { type: null, password_min_length: 8 },
    });
    setupUsersHandlers([ADMIN_USER]);

    let receivedAction: string | null = null;
    let receivedPassword: FormDataEntryValue | null = null;
    server.use(
      http.post("/api/system/account", async ({ request }) => {
        const url = new URL(request.url);
        receivedAction = url.searchParams.get("action");
        const form = await request.formData();
        receivedPassword = form.get("password");
        return new HttpResponse(null, { status: 204 });
      }),
    );

    const onReload = vi.fn();
    const user = userEvent.setup();
    customRender(<UsersPanel onReload={onReload} />);

    expect(
      await screen.findByText(/sign-in is currently off/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /add user/i })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: /turn on sign-in/i }));
    await user.type(
      await screen.findByLabelText(/administrator password/i, {
        selector: "input",
      }),
      "new-admin-pass-123",
    );
    await user.click(screen.getByRole("button", { name: /enable sign-in/i }));

    await waitFor(() => {
      expect(onReload).toHaveBeenCalledTimes(1);
    });
    expect(receivedAction).toBe("enable_signin");
    expect(receivedPassword).toBe("new-admin-pass-123");
  });

  it("prompts for password confirmation before resetting another user's password", async () => {
    forgetPasswordConfirmation();
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: "admin", is_bootstrap: true },
      auth: { type: "form", password_min_length: 8 },
    });
    setupUsersHandlers();

    let confirmCount = 0;
    let patchedBody: Record<string, unknown> | null = null;
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: { theme: "auto" },
          auth: { type: "form", username: "admin", password: "***" },
        }),
      ),
      http.post("/api/system/account/confirm", () => {
        confirmCount += 1;
        return new HttpResponse(null, { status: 204 });
      }),
      http.patch("/api/system/users/2", async ({ request }) => {
        patchedBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ data: RECENT_USER });
      }),
    );

    const user = userEvent.setup();
    customRender(<UsersPanel />);

    expect(await screen.findByText("user1")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Actions for user1" }));
    await user.click(
      await screen.findByRole("menuitem", { name: /edit \/ reset password/i }),
    );

    await user.type(
      await screen.findByLabelText(/reset password/i, { selector: "input" }),
      "resetpass987",
    );
    await user.click(screen.getByRole("button", { name: /save changes/i }));

    expect(patchedBody).toBeNull();
    expect(
      await screen.findByText("Confirm your password"),
    ).toBeInTheDocument();

    await user.type(
      screen.getByPlaceholderText("Your password"),
      "admin-secret",
    );
    await user.click(screen.getByRole("button", { name: /^confirm$/i }));

    await waitFor(() => {
      expect(patchedBody).toMatchObject({ password: "resetpass987" });
    });
    expect(confirmCount).toBe(1);
  });

  it("reloads after closing TokenRevealModal when rotating the signed-in admin's own API key", async () => {
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: "admin", is_bootstrap: true },
      auth: { type: "form", password_min_length: 8 },
    });
    setupUsersHandlers();
    server.use(
      http.post("/api/system/users/1/api-key/rotate", () =>
        HttpResponse.json({
          data: { ...ADMIN_USER, api_key_prefix: "rot1" },
          api_key: "rotated-self-key-xyz",
        }),
      ),
    );

    const onReload = vi.fn();
    const user = userEvent.setup();
    customRender(<UsersPanel onReload={onReload} />);

    expect(await screen.findByText("admin")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Actions for admin" }));
    await user.click(
      await screen.findByRole("menuitem", { name: /rotate api key/i }),
    );
    await user.click(
      await screen.findByRole("button", { name: /^rotate key$/i }),
    );

    expect(await screen.findByText("rotated-self-key-xyz")).toBeInTheDocument();
    expect(onReload).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: /done/i }));
    expect(onReload).toHaveBeenCalledTimes(1);
  });
});

describe("Settings > RolesPanel", () => {
  it("locks Administrator, shows implied checkboxes locked, and surfaces 409 on deleting an in-use role", async () => {
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: "admin", is_bootstrap: true },
      auth: { type: "form", password_min_length: 8 },
    });
    setupUsersHandlers();
    server.use(
      http.delete("/api/system/roles/2", () =>
        HttpResponse.json(
          { message: "Role is still assigned to 1 user" },
          { status: 409 },
        ),
      ),
    );

    const user = userEvent.setup();
    customRender(<RolesPanel />);

    expect(await screen.findByText("Administrator")).toBeInTheDocument();
    expect(screen.getByText("Locked")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Edit role Administrator" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Delete role Administrator" }),
    ).toBeDisabled();

    // Deleting an in-use role surfaces the server's 409 error message.
    await user.click(
      screen.getByRole("button", { name: "Delete role Searcher" }),
    );
    await user.click(await screen.findByRole("button", { name: /^delete$/i }));
    expect(
      await screen.findByText("Role is still assigned to 1 user"),
    ).toBeInTheDocument();

    // Adding a role locks implied permissions when subtitles.write is checked.
    await user.click(screen.getByRole("button", { name: /add role/i }));
    const writeBox = await screen.findByRole("checkbox", {
      name: /^subtitles\.write/i,
    });
    await user.click(writeBox);
    const readBox = screen.getByRole("checkbox", {
      name: /library\.read \(included by subtitles\.write\)/i,
    });
    expect(readBox).toBeChecked();
    expect(readBox).toBeDisabled();
  });
});

import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import type { ProviderCredentialEntry } from "@/apis/raw/providers";
import { customRender, fireEvent, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import { CredentialPoolSection } from "./CredentialPoolSection";
import type { AvailableInput } from "./list";

const INPUTS: AvailableInput[] = [
  { type: "text", key: "username", name: "Username" },
  { type: "password", key: "password", name: "Password" },
  { type: "password", key: "apikey", name: "API Key" },
];

const SEED_ENTRIES: ProviderCredentialEntry[] = [
  {
    id: 1,
    provider_id: "opensubtitlescom",
    label: "Primary VIP",
    enabled: true,
    priority: 0,
    secrets_configured: { password: true, apikey: true },
    non_secret_overrides: { username: "vip_user" },
    state: "active",
    cooldown_until: null,
    cooldown_remaining_seconds: 0,
    daily_limit_observed: 1000,
    daily_used: 42,
    daily_reset_at: null,
    rate_limit_remaining: 958,
    rate_limit_reset_at: null,
    last_used_at: null,
    last_error_code: null,
    created_at: null,
    updated_at: null,
  },
  {
    id: 2,
    provider_id: "opensubtitlescom",
    label: "Backup Free",
    enabled: true,
    priority: 1,
    secrets_configured: { password: true },
    non_secret_overrides: { username: "free_user" },
    state: "throttled",
    cooldown_until: "2027-01-01T09:00:00+00:00",
    cooldown_remaining_seconds: 900,
    daily_limit_observed: 20,
    daily_used: 20,
    daily_reset_at: null,
    rate_limit_remaining: 0,
    rate_limit_reset_at: null,
    last_used_at: null,
    last_error_code: "rate_limited",
    created_at: null,
    updated_at: null,
  },
];

describe("CredentialPoolSection", () => {
  it("renders active and throttled entries, resets cooldown, and keeps edit secret inputs blank", async () => {
    let entries = [...SEED_ENTRIES];
    let lastPatchBody: Record<string, unknown> | null = null;

    server.use(
      http.get("/api/providers/opensubtitlescom/credentials", () =>
        HttpResponse.json({ data: entries }),
      ),
      http.patch(
        "/api/providers/opensubtitlescom/credentials/:entryId",
        async ({ params, request }) => {
          const id = Number(params.entryId);
          lastPatchBody = (await request.json()) as Record<string, unknown>;
          entries = entries.map((e) =>
            e.id === id
              ? {
                  ...e,
                  state: lastPatchBody?.reset_cooldown ? "active" : e.state,
                  cooldown_remaining_seconds: lastPatchBody?.reset_cooldown
                    ? 0
                    : e.cooldown_remaining_seconds,
                }
              : e,
          );
          const updated = entries.find((e) => e.id === id)!;
          return HttpResponse.json({ data: updated });
        },
      ),
    );

    customRender(
      <CredentialPoolSection providerId="opensubtitlescom" inputs={INPUTS} />,
    );

    expect(await screen.findByText("Primary VIP")).toBeInTheDocument();
    expect(screen.getByText("Backup Free")).toBeInTheDocument();
    expect(screen.getByText("Active")).toBeInTheDocument();
    expect(screen.getByText("Throttled")).toBeInTheDocument();
    expect(screen.getByText("42 / 1000 daily")).toBeInTheDocument();

    // Open Edit on Primary VIP and verify password inputs are empty (never prefilled).
    const editButtons = screen.getAllByRole("button", { name: "Edit" });
    fireEvent.click(editButtons[0]);
    const passwordInput = screen.getByLabelText("Password");
    expect(passwordInput).toHaveValue("");
    expect(passwordInput).toHaveAttribute("type", "password");
    expect(screen.getByLabelText("Username")).toHaveValue("vip_user");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    // Trigger Reset Cooldown on throttled entry.
    fireEvent.click(screen.getByRole("button", { name: "Reset Cooldown" }));
    await waitFor(() =>
      expect(lastPatchBody).toEqual({ reset_cooldown: true }),
    );
  });

  it("supports adding and deleting a credential entry", async () => {
    let entries: ProviderCredentialEntry[] = [];
    let deletedId: number | null = null;

    server.use(
      http.get("/api/providers/subdl/credentials", () =>
        HttpResponse.json({ data: entries }),
      ),
      http.post("/api/providers/subdl/credentials", async ({ request }) => {
        const body = (await request.json()) as {
          label: string;
          priority?: number;
        };
        const created: ProviderCredentialEntry = {
          ...SEED_ENTRIES[0],
          id: 10,
          provider_id: "subdl",
          label: body.label,
          priority: body.priority ?? 0,
          daily_limit_observed: null,
          daily_used: 0,
        };
        entries = [...entries, created];
        return HttpResponse.json({ data: created }, { status: 201 });
      }),
      http.delete("/api/providers/subdl/credentials/:entryId", ({ params }) => {
        deletedId = Number(params.entryId);
        entries = entries.filter((e) => e.id !== deletedId);
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(
      <CredentialPoolSection
        providerId="subdl"
        inputs={[{ type: "password", key: "api_key", name: "API Key" }]}
      />,
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "Add credential" }),
    );
    fireEvent.change(screen.getByLabelText("Label"), {
      target: { value: "Key One" },
    });
    fireEvent.change(screen.getByLabelText("API Key"), {
      target: { value: "super-secret-subdl-key" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save credential" }));

    expect(await screen.findByText("Key One")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(deletedId).toBe(10));
  });

  it("classifies text apikey/token inputs as secrets and handles test errors cleanly", async () => {
    let postedBody: Record<string, unknown> | null = null;
    server.use(
      http.get("/api/providers/customprov/credentials", () =>
        HttpResponse.json({ data: [SEED_ENTRIES[0]] }),
      ),
      http.post(
        "/api/providers/customprov/credentials",
        async ({ request }) => {
          postedBody = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ data: SEED_ENTRIES[0] }, { status: 201 });
        },
      ),
      http.post("/api/providers/customprov/credentials/1/test", () =>
        HttpResponse.json({ error: "Provider unreachable" }, { status: 502 }),
      ),
    );

    customRender(
      <CredentialPoolSection
        providerId="customprov"
        inputs={[
          { type: "text", key: "username", name: "Username" },
          { type: "text", key: "apikey", name: "API Key" },
          { type: "text", key: "token", name: "Auth Token" },
        ]}
      />,
    );

    // Click Test -> surfaces server error cleanly in alert instead of unhandled rejection.
    fireEvent.click(await screen.findByRole("button", { name: "Test" }));
    expect(await screen.findByText("Provider unreachable")).toBeInTheDocument();

    // Open Add form -> apikey and token must be password inputs sent in secrets, not non_secret_overrides.
    fireEvent.click(screen.getByRole("button", { name: "Add credential" }));
    expect(screen.getByLabelText("API Key")).toHaveAttribute(
      "type",
      "password",
    );
    expect(screen.getByLabelText("Auth Token")).toHaveAttribute(
      "type",
      "password",
    );
    expect(screen.getByLabelText("Username")).not.toHaveAttribute(
      "type",
      "password",
    );

    fireEvent.change(screen.getByLabelText("Label"), {
      target: { value: "Account 2" },
    });
    fireEvent.change(screen.getByLabelText("Username"), {
      target: { value: "alice" },
    });
    fireEvent.change(screen.getByLabelText("API Key"), {
      target: { value: "secret-key-xyz" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save credential" }));

    await waitFor(() =>
      expect(postedBody).toEqual({
        label: "Account 2",
        priority: 0,
        enabled: true,
        secrets: { apikey: "secret-key-xyz" },
        non_secret_overrides: { username: "alice" },
      }),
    );
  });
});

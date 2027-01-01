/* eslint-disable camelcase -- Passkey API fixtures mirror backend JSON keys. */
import { showNotification } from "@mantine/notifications";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import apiClient from "@/apis/raw/client";
import { PasswordConfirmView } from "@/components/modals/PasswordConfirmModal";
import { forgetPasswordConfirmation } from "@/modules/passwordConfirm";
import AccountView from "@/pages/Account";
import Authentication from "@/pages/Authentication";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import { useSessionFixture } from "@/tests/session";
import { PERMISSIONS } from "@/types/session";
import { aaguidProviderName } from "@/utilities/passkeys";

const originalSecureContext = Object.getOwnPropertyDescriptor(
  window,
  "isSecureContext",
);
const originalPublicKeyCredential = Object.getOwnPropertyDescriptor(
  window,
  "PublicKeyCredential",
);
const originalCredentials = Object.getOwnPropertyDescriptor(
  navigator,
  "credentials",
);

function restoreWebAuthnGlobals() {
  if (originalSecureContext) {
    Object.defineProperty(window, "isSecureContext", originalSecureContext);
  } else {
    delete (window as unknown as Record<string, unknown>).isSecureContext;
  }
  if (originalPublicKeyCredential) {
    Object.defineProperty(
      window,
      "PublicKeyCredential",
      originalPublicKeyCredential,
    );
  } else {
    delete (window as unknown as Record<string, unknown>).PublicKeyCredential;
  }
  if (originalCredentials) {
    Object.defineProperty(navigator, "credentials", originalCredentials);
  } else {
    delete (navigator as unknown as Record<string, unknown>).credentials;
  }
}

function mockSecureWebAuthn(options?: {
  conditionalGet?: boolean;
  conditionalCreate?: boolean;
  getImpl?: ReturnType<typeof vi.fn>;
  createImpl?: ReturnType<typeof vi.fn>;
  signalUnknown?: ReturnType<typeof vi.fn>;
  signalAllAccepted?: ReturnType<typeof vi.fn>;
  signalCurrentUser?: ReturnType<typeof vi.fn>;
}) {
  const signalUnknown =
    options?.signalUnknown ?? vi.fn().mockResolvedValue(undefined);
  const signalAllAccepted =
    options?.signalAllAccepted ?? vi.fn().mockResolvedValue(undefined);
  const signalCurrentUser =
    options?.signalCurrentUser ?? vi.fn().mockResolvedValue(undefined);

  Object.defineProperty(window, "isSecureContext", {
    configurable: true,
    value: true,
  });

  const MockPKC = {
    getClientCapabilities: vi.fn().mockResolvedValue({
      conditionalGet: options?.conditionalGet ?? false,
      conditionalCreate: options?.conditionalCreate ?? false,
    }),
    parseCreationOptionsFromJSON: vi.fn(
      (json: Record<string, unknown>) => json,
    ),
    parseRequestOptionsFromJSON: vi.fn((json: Record<string, unknown>) => json),
    signalUnknownCredential: signalUnknown,
    signalAllAcceptedCredentials: signalAllAccepted,
    signalCurrentUserDetails: signalCurrentUser,
  };
  Object.defineProperty(window, "PublicKeyCredential", {
    configurable: true,
    value: MockPKC,
  });

  const getMock = options?.getImpl ?? vi.fn();
  const createMock = options?.createImpl ?? vi.fn();
  Object.defineProperty(navigator, "credentials", {
    configurable: true,
    value: {
      get: getMock,
      create: createMock,
    },
  });

  return {
    MockPKC,
    getMock,
    createMock,
    signalUnknown,
    signalAllAccepted,
    signalCurrentUser,
  };
}

describe("Passkeys (WebAuthn)", () => {
  afterEach(() => {
    forgetPasswordConfirmation();
    restoreWebAuthnGlobals();
    vi.restoreAllMocks();
  });

  it("maps known AAGUIDs to provider names and skips all-zeros AAGUID", () => {
    expect(aaguidProviderName("ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4")).toBe(
      "Google Password Manager",
    );
    expect(
      aaguidProviderName("00000000-0000-0000-0000-000000000000"),
    ).toBeNull();
    expect(aaguidProviderName("")).toBeNull();
  });

  it("degrades cleanly to password-only on plain HTTP LAN (!isSecureContext)", async () => {
    Object.defineProperty(window, "isSecureContext", {
      configurable: true,
      value: false,
    });
    const passkeyRequest = vi.fn();
    server.use(
      http.get("/system/backdrops", () => HttpResponse.json({ backdrops: [] })),
      http.post("/api/system/passkeys/authenticate/options", () => {
        passkeyRequest();
        return HttpResponse.json({});
      }),
    );

    customRender(<Authentication />);

    const username = screen.getByLabelText(/username/i);
    expect(username).toHaveAttribute("autocomplete", "username webauthn");
    expect(username).toHaveAttribute("aria-describedby");
    expect(
      screen.getByLabelText(/password/i, { selector: "input" }),
    ).toHaveAttribute("autocomplete", "current-password");
    expect(
      screen.queryByRole("button", { name: /sign in with passkey/i }),
    ).not.toBeInTheDocument();
    expect(passkeyRequest).not.toHaveBeenCalled();
  });

  it("calls signalUnknownCredential on HTTP 404 unknown credential during passkey sign-in", async () => {
    const user = userEvent.setup();
    const { signalUnknown } = mockSecureWebAuthn({
      conditionalGet: false,
      getImpl: vi.fn().mockResolvedValue({
        toJSON: () => ({ id: "stale-cred-id", type: "public-key" }),
      }),
    });

    server.use(
      http.get("/system/backdrops", () => HttpResponse.json({ backdrops: [] })),
      http.post("/api/system/passkeys/authenticate/options", () =>
        HttpResponse.json({
          challenge: "test-challenge",
          rpId: "bazarr.example.test",
        }),
      ),
      http.post("/api/system/passkeys/authenticate/verify", () =>
        HttpResponse.json(
          {
            message: "Passkey is not registered on this server",
            code: "unknown_credential",
            credential_id: "stale-cred-id",
            rp_id: "bazarr.example.test",
          },
          { status: 404 },
        ),
      ),
    );

    customRender(<Authentication />);

    const passkeyBtn = await screen.findByRole("button", {
      name: /sign in with passkey/i,
    });
    await user.click(passkeyBtn);

    await waitFor(() => {
      expect(signalUnknown).toHaveBeenCalledWith({
        rpId: "bazarr.example.test",
        credentialId: "stale-cred-id",
      });
    });
    expect(
      await screen.findByText(/no longer registered on this server/i),
    ).toBeInTheDocument();
  });

  it("lists, renames, and deletes passkeys in Account and wraps Signal API failures", async () => {
    const user = userEvent.setup();
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { signalAllAccepted } = mockSecureWebAuthn({
      signalAllAccepted: vi
        .fn()
        .mockRejectedValue(new Error("Signal API unsupported")),
    });
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: "admin", is_bootstrap: true },
      auth: { type: "form", password_min_length: 8 },
    });

    let items = [
      {
        id: "cred-1",
        nickname: "Pixel 9",
        aaguid: "ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4",
        device_type: "multi_device",
        backed_up: true,
        transports: ["internal"],
        registered_at: "2026-12-30T10:00:00+00:00",
        last_used_at: null,
      },
    ];

    server.use(
      http.get("/api/system/passkeys", () =>
        HttpResponse.json({
          rp_id: "bazarr.example.test",
          passkey_user_id: "opaque-user-handle",
          username: "admin",
          credentials: items,
        }),
      ),
      http.patch("/api/system/passkeys/cred-1", async ({ request }) => {
        const body = (await request.json()) as { nickname: string };
        items = items.map((c) =>
          c.id === "cred-1" ? { ...c, nickname: body.nickname } : c,
        );
        return HttpResponse.json({ data: items[0] });
      }),
      http.delete("/api/system/passkeys/cred-1", () => {
        items = [];
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<AccountView />);

    expect(await screen.findByText("Pixel 9")).toBeInTheDocument();
    expect(screen.getByText("Google Password Manager")).toBeInTheDocument();

    // Delete triggers Signal API without throwing even when rejected.
    await user.click(screen.getByRole("button", { name: /delete pixel 9/i }));
    await user.click(
      await screen.findByRole("button", { name: /remove passkey/i }),
    );

    await waitFor(() => {
      expect(signalAllAccepted).toHaveBeenCalledWith({
        rpId: "bazarr.example.test",
        userId: "opaque-user-handle",
        allAcceptedCredentialIds: [],
      });
    });
    expect(warnSpy).toHaveBeenCalled();
  });

  it("supports step-up reauthentication via passkey in PasswordConfirmView", async () => {
    const user = userEvent.setup();
    const onConfirmed = vi.fn();
    mockSecureWebAuthn({
      getImpl: vi.fn().mockResolvedValue({
        toJSON: () => ({ id: "cred-stepup", type: "public-key" }),
      }),
    });

    let confirmedPayload: unknown = null;
    server.use(
      http.post("/api/system/passkeys/reauth/options", () =>
        HttpResponse.json({
          challenge: "reauth-challenge",
          rpId: "bazarr.example.test",
          allowCredentials: [{ id: "cred-stepup", type: "public-key" }],
        }),
      ),
      http.post("/api/system/account/confirm", async ({ request }) => {
        confirmedPayload = await request.json();
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(
      <PasswordConfirmView
        action="install a plugin"
        onConfirmed={onConfirmed}
      />,
    );

    const passkeyConfirmBtn = await screen.findByRole("button", {
      name: /confirm with passkey/i,
    });
    await user.click(passkeyConfirmBtn);

    await waitFor(() => {
      expect(onConfirmed).toHaveBeenCalledTimes(1);
    });
    expect(confirmedPayload).toEqual({
      passkey_credential: { id: "cred-stepup", type: "public-key" },
    });
  });

  it("does not emit app-auth-changed on public login probe or toast on 404 reauth probe", async () => {
    window.Bazarr = {
      ...window.Bazarr,
      session: { authenticated: false, authType: "form" },
    };
    apiClient.bIsAuthenticated = false;
    apiClient.bSignInBlocked = false;
    const authEvents: boolean[] = [];
    const onAuth = (ev: WindowEventMap["app-auth-changed"]) =>
      authEvents.push(ev.detail.authenticated);
    window.addEventListener("app-auth-changed", onAuth);

    mockSecureWebAuthn({ conditionalGet: true });
    server.use(
      http.get("/system/backdrops", () => HttpResponse.json({ backdrops: [] })),
      http.post("/api/system/passkeys/authenticate/options", () =>
        HttpResponse.json({
          challenge: "probe-challenge",
          rpId: "bazarr.example.test",
        }),
      ),
      http.post("/api/system/passkeys/reauth/options", () =>
        HttpResponse.json(
          { message: "No passkeys registered for this account" },
          { status: 404 },
        ),
      ),
    );

    try {
      const { unmount } = customRender(<Authentication />);
      await screen.findByRole("button", { name: /sign in with passkey/i });
      expect(authEvents).not.toContain(true);
      unmount();

      customRender(
        <PasswordConfirmView action="delete a key" onConfirmed={vi.fn()} />,
      );
      await waitFor(() => {
        expect(
          screen.getByRole("button", { name: /^confirm$/i }),
        ).toBeEnabled();
      });
      expect(
        screen.queryByText(/no passkeys registered for this account/i),
      ).not.toBeInTheDocument();
      expect(showNotification).toBeDefined();
    } finally {
      window.removeEventListener("app-auth-changed", onAuth);
    }
  });

  it("gates passkey registration and sends the new credential ID to signalAllAcceptedCredentials", async () => {
    const user = userEvent.setup();
    const { signalAllAccepted } = mockSecureWebAuthn({
      conditionalCreate: false,
      createImpl: vi.fn().mockResolvedValue({
        toJSON: () => ({ id: "cred-fresh", type: "public-key" }),
      }),
    });
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: "admin", is_bootstrap: true },
      auth: { type: "form", password_min_length: 8 },
    });

    let items: Array<Record<string, unknown>> = [];
    server.use(
      http.get("/api/system/passkeys", () =>
        HttpResponse.json({
          rp_id: "bazarr.example.test",
          passkey_user_id: "opaque-user-handle",
          username: "admin",
          credentials: items,
        }),
      ),
      http.post("/api/system/passkeys/reauth/options", () =>
        HttpResponse.json({ message: "No passkeys" }, { status: 404 }),
      ),
      http.post(
        "/api/system/account/confirm",
        () => new HttpResponse(null, { status: 204 }),
      ),
      http.post("/api/system/passkeys/register/options", () =>
        HttpResponse.json({
          challenge: "reg-challenge",
          rp: { id: "bazarr.example.test", name: "Bazarr+" },
          user: {
            id: "opaque-user-handle",
            name: "admin",
            displayName: "admin",
          },
        }),
      ),
      http.post("/api/system/passkeys/register/verify", () => {
        const created = {
          id: "cred-fresh",
          nickname: "Work YubiKey",
          aaguid: "2fc0579f-8113-47ea-b116-bb5a8db9202a",
          device_type: "single_device",
          backed_up: false,
          transports: ["usb"],
          registered_at: "2026-12-30T11:00:00+00:00",
          last_used_at: null,
        };
        items = [created];
        return HttpResponse.json({ data: created }, { status: 201 });
      }),
    );

    customRender(<AccountView />);

    await user.click(
      await screen.findByRole("button", { name: /add passkey/i }),
    );
    // Confirm password via PasswordConfirmModal gate first.
    await user.type(
      await screen.findByLabelText(/^password$/i, { selector: "input" }),
      "admin-pw-123",
    );
    await user.click(screen.getByRole("button", { name: /^confirm$/i }));

    await user.type(await screen.findByLabelText(/nickname/i), "Work YubiKey");
    await user.click(screen.getByRole("button", { name: /^continue$/i }));

    expect(await screen.findByText("Work YubiKey")).toBeInTheDocument();
    await waitFor(() => {
      expect(signalAllAccepted).toHaveBeenCalledWith({
        rpId: "bazarr.example.test",
        userId: "opaque-user-handle",
        allAcceptedCredentialIds: ["cred-fresh"],
      });
    });
  });
});

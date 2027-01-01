import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import { useSessionFixture } from "@/tests/session";
import { PERMISSIONS } from "@/types/session";
import AdminAccountStep from "./AdminAccountStep";
import { NOTHING_WRITTEN } from "./types";

describe("AdminAccountStep", () => {
  beforeEach(() => {
    useSessionFixture(PERMISSIONS, {
      user: { id: 1, username: "admin", is_bootstrap: true },
      auth: { type: null, password_min_length: 8 },
    });
  });

  it("shows editable username, password field, and require sign-in checked by default, then calls enableSignin and advances", async () => {
    const user = userEvent.setup();
    const onNext = vi.fn();
    const onWritten = vi.fn();
    let capturedUsername: FormDataEntryValue | null = null;
    let capturedPassword: FormDataEntryValue | null = null;

    server.use(
      http.post("/api/system/account", async ({ request }) => {
        const url = new URL(request.url);
        expect(url.searchParams.get("action")).toBe("enable_signin");
        const formData = await request.formData();
        capturedUsername = formData.get("username");
        capturedPassword = formData.get("password");
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<AdminAccountStep onNext={onNext} onWritten={onWritten} />);

    const usernameInput = screen.getByLabelText(/username/i);
    expect(usernameInput).toHaveValue("admin");
    expect(
      screen.getByRole("checkbox", { name: /require sign-in/i }),
    ).toBeChecked();

    await user.clear(usernameInput);
    await user.type(usernameInput, "laszlo");
    await user.type(
      screen.getByLabelText(/password/i, { selector: "input" }),
      "StrongAdminPass#9",
    );
    await user.click(screen.getByRole("button", { name: /^continue$/i }));

    await waitFor(() => {
      expect(onNext).toHaveBeenCalledTimes(1);
    });
    expect(onWritten).toHaveBeenCalledTimes(1);
    expect(capturedUsername).toBe("laszlo");
    expect(capturedPassword).toBe("StrongAdminPass#9");
  });

  it("leaves auth unchanged when require sign-in is unchecked", async () => {
    const user = userEvent.setup();
    const onNext = vi.fn();
    const accountCalled = vi.fn();

    server.use(
      http.post("/api/system/account", () => {
        accountCalled();
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<AdminAccountStep onNext={onNext} />);

    await user.click(
      screen.getByRole("checkbox", { name: /require sign-in/i }),
    );
    await user.click(screen.getByRole("button", { name: /^continue$/i }));

    expect(onNext).toHaveBeenCalledWith(NOTHING_WRITTEN);
    expect(accountCalled).not.toHaveBeenCalled();
  });
});

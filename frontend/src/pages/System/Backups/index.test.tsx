import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import api from "@/apis/raw";
import client from "@/apis/raw/client";
import { forgetPasswordConfirmation } from "@/modules/passwordConfirm";
import { customRender, fireEvent, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import SystemBackupsView from ".";

const BACKUP_FILE_NAME = "bazarr_backup_v2.8.2_2026.01.01_00.00.00.zip";

function makeBackupFile(name = BACKUP_FILE_NAME) {
  return new File([new Uint8Array([0x50, 0x4b, 0x03, 0x04])], name, {
    type: "application/zip",
  });
}

describe("System Backups", () => {
  beforeEach(() => {
    forgetPasswordConfirmation();
    server.use(
      http.get("/api/system/status", () => HttpResponse.json({ data: {} })),
    );
  });

  it("renders Backup Now and Upload buttons alongside the backups table", async () => {
    server.use(
      http.get("/api/system/backups", () => {
        return HttpResponse.json({
          data: [],
        });
      }),
    );

    customRender(<SystemBackupsView />);

    expect(
      await screen.findByRole("button", { name: "Backup Now" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Upload" })).toBeInTheDocument();
    expect(screen.getByText("Name")).toBeInTheDocument();
    expect(screen.getByText("Size")).toBeInTheDocument();
    expect(screen.getByText("Time")).toBeInTheDocument();
  });

  it("sends multipart FormData with the backup filename from systemApi.uploadBackups", async () => {
    const post = vi
      .spyOn(client.axios, "post")
      .mockResolvedValueOnce({ data: undefined });
    try {
      await api.system.uploadBackups(makeBackupFile());

      expect(post).toHaveBeenCalledTimes(1);
      const [path, form, config] = post.mock.calls[0];
      expect(path).toBe("/system/backups/upload");
      expect(config?.headers).toEqual({
        "Content-Type": "multipart/form-data",
      });
      expect(form).toBeInstanceOf(FormData);
      if (!(form instanceof FormData)) {
        throw new Error("Expected a FormData payload");
      }
      expect(form.get("file")).toMatchObject({ name: BACKUP_FILE_NAME });
    } finally {
      post.mockRestore();
    }
  });

  it("uploads a single backup archive without prompting when no login is configured", async () => {
    let uploadRequests = 0;
    let listRequests = 0;

    server.use(
      http.get("/api/system/backups", () => {
        listRequests += 1;
        return HttpResponse.json({
          data:
            uploadRequests > 0
              ? [
                  {
                    filename: BACKUP_FILE_NAME,
                    size: "4.0 B",
                    date: "Jan 01 2026",
                    type: "backup",
                  },
                ]
              : [],
        });
      }),
      http.post("/api/system/backups/upload", async ({ request }) => {
        expect(request.headers.get("content-type")).toContain(
          "multipart/form-data",
        );
        expect(await request.text()).toContain('name="file"');
        uploadRequests += 1;
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<SystemBackupsView />);

    await screen.findByRole("button", { name: "Upload" });
    const fileInput = screen.getByLabelText("Upload Backup");

    fireEvent.change(fileInput, {
      target: { files: [makeBackupFile()] },
    });

    await waitFor(() => {
      expect(uploadRequests).toBe(1);
    });
    await waitFor(() => {
      expect(listRequests).toBeGreaterThanOrEqual(2);
    });
    expect(
      await screen.findByText(
        "The backup can now be restored from the backups list",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("dialog", { name: "Confirm your password" }),
    ).not.toBeInTheDocument();
  });

  it("prompts for password confirmation before uploading when form login is enabled", async () => {
    const user = userEvent.setup();
    let uploadRequests = 0;

    server.use(
      http.get("/api/system/backups", () => HttpResponse.json({ data: [] })),
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: { theme: "auto" },
          auth: { type: "form", username: "admin", password: "***" },
        }),
      ),
      http.post(
        "/api/system/account/confirm",
        () => new HttpResponse(null, { status: 204 }),
      ),
      http.post("/api/system/backups/upload", async ({ request }) => {
        expect(request.headers.get("content-type")).toContain(
          "multipart/form-data",
        );
        expect(await request.text()).toContain('name="file"');
        uploadRequests += 1;
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<SystemBackupsView />);

    await screen.findByRole("button", { name: "Upload" });
    const fileInput = screen.getByLabelText("Upload Backup");

    fireEvent.change(fileInput, {
      target: { files: [makeBackupFile()] },
    });

    expect(uploadRequests).toBe(0);
    const prompt = await screen.findByRole("dialog", {
      name: "Confirm your password",
    });
    await user.type(within(prompt).getByLabelText("Password"), "hunter2");
    await user.click(
      within(prompt).getByRole("button", { name: /^confirm$/i }),
    );

    await waitFor(() => {
      expect(uploadRequests).toBe(1);
    });
  });

  it("does not upload when multiple files are selected at once", async () => {
    let uploadRequests = 0;

    server.use(
      http.get("/api/system/backups", () => HttpResponse.json({ data: [] })),
      http.post("/api/system/backups/upload", () => {
        uploadRequests += 1;
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(<SystemBackupsView />);

    await screen.findByRole("button", { name: "Upload" });
    const fileInput = screen.getByLabelText("Upload Backup");

    fireEvent.change(fileInput, {
      target: {
        files: [
          makeBackupFile(),
          makeBackupFile("bazarr_backup_v2.8.2_other.zip"),
        ],
      },
    });

    expect(
      await screen.findByText("Select a single backup archive at a time"),
    ).toBeInTheDocument();
    expect(uploadRequests).toBe(0);
  });
});

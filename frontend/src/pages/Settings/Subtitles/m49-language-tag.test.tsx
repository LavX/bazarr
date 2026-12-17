/* eslint-disable camelcase */

import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import SettingsSubtitlesView from "@/pages/Settings/Subtitles";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

describe("Subtitles settings, M.49 language tags", () => {
  let savedFormEntries: Array<[string, FormDataEntryValue]>;

  beforeEach(() => {
    savedFormEntries = [];
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: {
            theme: "auto",
            use_embedded_subs: true,
            upgrade_subs: true,
            use_m49_language_tag: false,
          },
          ocr: { tessdata_dir: "" },
        }),
      ),
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { cpu_cores: 4 } }),
      ),
      http.post("/api/system/settings", async ({ request }) => {
        const formData = await request.formData();
        savedFormEntries = Array.from(formData.entries());
        return new HttpResponse(null, { status: 204 });
      }),
    );
  });

  it("renders the M.49 language tag option disabled by default", async () => {
    customRender(<SettingsSubtitlesView />);

    const toggle = await screen.findByRole("switch", {
      name: "Save Subtitles With M.49 Region Language Tags",
    });
    expect(toggle).toBeInTheDocument();
    expect(toggle).not.toBeChecked();
    expect(screen.getByText(/es-419 instead of es-MX/i)).toBeInTheDocument();
  });

  it("submits use_m49_language_tag when toggled and saved", async () => {
    const user = userEvent.setup();
    customRender(<SettingsSubtitlesView />);

    const toggle = await screen.findByRole("switch", {
      name: "Save Subtitles With M.49 Region Language Tags",
    });
    await user.click(toggle);
    expect(toggle).toBeChecked();

    await user.click(
      await screen.findByRole("button", { name: "Save 1 pending change" }),
    );

    await waitFor(() => {
      expect(savedFormEntries).toContainEqual([
        "settings-general-use_m49_language_tag",
        "true",
      ]);
    });
  });
});

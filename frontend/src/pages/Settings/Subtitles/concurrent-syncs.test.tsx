/* eslint-disable camelcase */

import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import SettingsSubtitlesView from "@/pages/Settings/Subtitles";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

describe("Subtitles settings, concurrent syncs", () => {
  let saved: FormData | undefined;

  beforeEach(() => {
    saved = undefined;
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: { theme: "auto" },
          ocr: { tessdata_dir: "" },
          subsync: { use_subsync: false, concurrent_syncs: 1 },
        }),
      ),
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: { cpu_cores: 4 },
        }),
      ),
      http.post("/api/system/settings", async ({ request }) => {
        saved = await request.formData();
        return new HttpResponse(null, { status: 204 });
      }),
    );
  });

  it("renders Concurrent Syncs even when automatic sync is disabled and saves changes", async () => {
    const user = userEvent.setup();
    customRender(<SettingsSubtitlesView />);

    const selector = await screen.findByRole("combobox", {
      name: "Concurrent Syncs",
    });
    await waitFor(() => expect(selector).toHaveValue("1 sync"));

    await user.click(selector);
    await user.click(await screen.findByRole("option", { name: "3 syncs" }));
    await user.click(
      await screen.findByRole("button", { name: /Save 1 pending change/ }),
    );

    await waitFor(() =>
      expect(saved?.get("settings-subsync-concurrent_syncs")).toBe("3"),
    );
  });
});

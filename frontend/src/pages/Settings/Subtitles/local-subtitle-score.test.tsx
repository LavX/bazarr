/* eslint-disable camelcase */

import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import SettingsSubtitlesView from "@/pages/Settings/Subtitles";
import { customRender, screen } from "@/tests";
import server from "@/tests/mocks/node";

describe("Subtitles settings, local subtitle score", () => {
  beforeEach(() => {
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: {
            theme: "auto",
            use_embedded_subs: true,
            upgrade_subs: true,
          },
          ocr: { tessdata_dir: "" },
        }),
      ),
      http.get("/api/system/status", () =>
        HttpResponse.json({ data: { cpu_cores: 4 } }),
      ),
      http.post(
        "/api/system/settings",
        () => new HttpResponse(null, { status: 204 }),
      ),
    );
  });

  it("labels the local subtitle score input", () => {
    customRender(<SettingsSubtitlesView />);

    expect(
      screen.getByRole("textbox", { name: "Local subtitle score (%)" }),
    ).toBeInTheDocument();
  });

  it("names the manual upgrade option for downloads only", async () => {
    customRender(<SettingsSubtitlesView />);

    expect(
      await screen.findByRole("switch", {
        name: "Upgrade Manually Downloaded Subtitles",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Downloaded or Uploaded/),
    ).not.toBeInTheDocument();
  });
});

import { FunctionComponent } from "react";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import { customRender, screen } from "@/tests";
import server from "@/tests/mocks/node";
import SettingsGeneralView from "./General";
import SettingsLanguagesView from "./Languages";
import SettingsProvidersView from "./Providers";
import SettingsSchedulerView from "./Scheduler";
import SettingsSubtitlesView from "./Subtitles";
import SettingsUIView from "./UI";

interface SettingsRenderCase {
  name: string;
  ui: FunctionComponent;
  expectedTitle: string;
  expectedText: string;
  setupEach?: () => void;
}

const cases: SettingsRenderCase[] = [
  {
    name: "general page",
    ui: SettingsGeneralView,
    expectedTitle: "General",
    expectedText: "First-time setup",
  },
  {
    name: "languages page",
    ui: SettingsLanguagesView,
    expectedTitle: "Languages",
    expectedText: "Subtitles Language",
    setupEach: () => {
      server.use(
        http.get("/api/system/languages", () => {
          return HttpResponse.json({});
        }),
      );
      server.use(
        http.get("/api/system/languages/profiles", () => {
          return HttpResponse.json({
            data: [],
          });
        }),
      );
      server.use(
        http.get("/api/system/status", () => {
          return HttpResponse.json({});
        }),
      );
    },
  },
  // TODO: Test Notifications Page
  {
    name: "providers page",
    ui: SettingsProvidersView,
    expectedTitle: "Subtitle Hub",
    expectedText: "My Providers",
    setupEach: () => {
      server.use(
        http.get("/api/provider-hub/catalog", () => {
          return HttpResponse.json({ sources: [], entries: [] });
        }),
      );
      server.use(
        http.get("/api/provider-hub/providers", () => {
          return HttpResponse.json({ data: [] });
        }),
      );
    },
  },
  // TODO: Test Radarr Page
  {
    name: "scheduler page",
    ui: SettingsSchedulerView,
    expectedTitle: "Scheduler",
    expectedText: "Library Sync",
  },
  // TODO: Test Sonarr Page
  {
    name: "subtitles page",
    ui: SettingsSubtitlesView,
    expectedTitle: "Subtitles",
    expectedText: "Subtitle File Options",
  },
  {
    name: "ui page",
    ui: SettingsUIView,
    expectedTitle: "Interface",
    expectedText: "List View",
  },
];

describe("Settings", () => {
  beforeEach(() => {
    cases.forEach((element) => {
      element.setupEach?.();
    });
  });

  cases.forEach((element) => {
    it(`${element.name.toLowerCase()} should render`, () => {
      customRender(<element.ui />);
      expect(document.title).toContain(element.expectedTitle);
      expect(screen.getByText(element.expectedText)).toBeInTheDocument();
    });
  });
});

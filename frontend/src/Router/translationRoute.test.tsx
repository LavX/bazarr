/* eslint-disable camelcase -- transport names. */
import { FunctionComponent } from "react";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it } from "vitest";
import { useSystemStatus } from "@/apis/hooks/system";
import { groupRoutes } from "@/App/Navbar";
import { latestWhatsNewVersion } from "@/data/whatsNew";
import { engine, engineInstallations } from "@/pages/Translation/fixtures";
import { AllProviders } from "@/providers";
import { Router, useRoutes } from "@/Router";
import TranslationGate from "@/Router/TranslationGate";
import type { CustomRouteObject } from "@/Router/type";
import {
  cleanup,
  customRender,
  fireEvent,
  rawRender,
  screen,
  waitFor,
} from "@/tests";
import server from "@/tests/mocks/node";
import { setAuthenticated } from "@/utilities/event";
import { WHATS_NEW_SEEN_KEY } from "@/utilities/whatsNew";

function Routes() {
  const [{ children }] = useRoutes();
  const top: CustomRouteObject[] = children ?? [];
  const settings = top.find((route) => route.path === "settings");
  const groups = groupRoutes(top);
  const navigation = groups.flatMap((group) =>
    group.items.map((item) => item.path),
  );
  const hubs = groups
    .flatMap((group) => group.items)
    .find((item) => item.path === "hubs");
  const { isFetched } = useSystemStatus();
  return (
    <>
      <span>{isFetched ? "status loaded" : "status loading"}</span>
      <span data-testid="top">{top.map((route) => route.path).join(",")}</span>
      <span data-testid="navigation">{navigation.join(",")}</span>
      <span data-testid="hubs">
        {(hubs?.children ?? [])
          .map((route) => route.path?.replace(/^\//, ""))
          .join(",")}
      </span>
      <span data-testid="settings">
        {(settings?.children ?? [])
          .filter((route: CustomRouteObject) => !route.hidden)
          .map((route) => route.path)
          .join(",")}
      </span>
    </>
  );
}

function showStatus(unavailable = false) {
  server.use(
    http.get("/api/system/status", () =>
      HttpResponse.json({
        data: unavailable
          ? { translation_runtime_v2_unavailable: true }
          : { translation_runtime_v2: true },
      }),
    ),
    http.get("/api/system/arr-instances", () => HttpResponse.json([])),
    http.get("/api/badges", () => HttpResponse.json({})),
  );
}

function showRoutes() {
  rawRender(
    <AllProviders>
      <Routes />
    </AllProviders>,
  );
}

const list = (id: string) =>
  (screen.getByTestId(id).textContent ?? "").split(",");

const Page: FunctionComponent = () => (
  <TranslationGate>
    <span>the translation page</span>
  </TranslationGate>
);

it("shows Translation as a first-level entry in the System group without a Settings entry", async () => {
  showStatus(false);
  showRoutes();
  expect(await screen.findByText("status loaded")).toBeInTheDocument();
  await waitFor(() => expect(list("navigation")).toContain("translation"));
  const navigation = list("navigation");
  expect(navigation.indexOf("translation")).toBe(
    navigation.indexOf("hubs") + 1,
  );
  expect(list("settings")).not.toContain("translator");
  expect(list("settings")).not.toContain("translation");
});

it("holds every route at the same position while status loads", async () => {
  showStatus(false);
  showRoutes();
  const before = list("top");
  expect(await screen.findByText("status loaded")).toBeInTheDocument();
  await waitFor(() => expect(list("navigation")).toContain("translation"));
  expect(list("top")).toEqual(before);
});

it("shows neither the page nor an error before the status has answered", async () => {
  let answer: (() => void) | undefined;
  server.use(
    http.get("/api/system/status", async () => {
      await new Promise<void>((resolve) => {
        answer = resolve;
      });
      return HttpResponse.json({ data: { translation_runtime_v2: true } });
    }),
  );
  customRender(<Page />);
  await waitFor(() => expect(answer).toBeDefined());
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.queryByText("the translation page")).not.toBeInTheDocument();
  answer?.();
  expect(await screen.findByText("the translation page")).toBeVisible();
});

it("lists the Plugin Hub directly after Subtitle Hub", async () => {
  showStatus(false);
  showRoutes();
  expect(await screen.findByText("status loaded")).toBeInTheDocument();
  const hubs = list("hubs");
  expect(hubs.indexOf("plugin-hub")).toBe(hubs.indexOf("subtitle-hub") + 1);
});

describe("Translation addresses in the mounted application router", () => {
  const injectedEnvironment = window.Bazarr;
  const bookmarks = [
    { path: "translator", base: "" },
    { path: "translation", base: "" },
    { path: "translator", base: "/bazarr" },
    { path: "translation", base: "/bazarr" },
  ];
  const deepLink = "?tab=defaults&from=bookmark#backend-2";

  afterEach(() => {
    cleanup();
    window.history.replaceState(null, "", "/");
    window.Bazarr = injectedEnvironment;
    localStorage.removeItem(WHATS_NEW_SEEN_KEY);
    setAuthenticated(false);
  });

  function showApplication(address: string, base = "") {
    const instances = [engine()];
    server.use(
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: { theme: "light", setup_complete: true },
          auth: { type: "form" },
          translator: {
            default_score: 50,
            min_source_score: 90,
          },
        }),
      ),
      http.get("/api/system/jobs", () => HttpResponse.json({ data: [] })),
      http.get("/api/discover/metadata/status", () =>
        HttpResponse.json({ data: { configured: false } }),
      ),
      http.get("/api/translation/state", () =>
        HttpResponse.json({
          enabled: true,
          engine: 1,
          fallback_engine: null,
          instances,
        }),
      ),
      http.get("/api/plugins/installations", () =>
        HttpResponse.json({ data: engineInstallations(instances) }),
      ),
    );
    window.Bazarr = { baseUrl: base, canUpdate: false, hasUpdate: false };
    window.history.replaceState(null, "", `${base}${address}`);
    setAuthenticated(true);
    localStorage.setItem(WHATS_NEW_SEEN_KEY, latestWhatsNewVersion);
    rawRender(
      <AllProviders>
        <Router />
      </AllProviders>,
    );
  }

  it.each(bookmarks)(
    "redirects $base/settings/$path to Translation with its query and fragment",
    async ({ path, base }) => {
      showStatus(false);
      showApplication(`/settings/${path}${deepLink}`, base);

      expect(
        await screen.findByRole("tab", { name: "Defaults" }),
      ).toHaveAttribute("aria-selected", "true");
      expect(window.location.pathname).toBe(`${base}/translation`);
      expect(window.location.search).toBe("?tab=defaults&from=bookmark");
      expect(window.location.hash).toBe("#backend-2");
    },
  );

  it.each(["", "/bazarr"])(
    "opens a direct %s/translation bookmark on its requested tab",
    async (base) => {
      showStatus(false);
      showApplication(`/translation${deepLink}`, base);

      expect(
        await screen.findByRole("tab", { name: "Defaults" }),
      ).toHaveAttribute("aria-selected", "true");
      expect(window.location.pathname).toBe(`${base}/translation`);
      expect(window.location.search).toBe("?tab=defaults&from=bookmark");
      expect(window.location.hash).toBe("#backend-2");
    },
  );

  it.each(["translator", "translation"])(
    "redirects /settings/%s to a recoverable error when the runtime is unavailable",
    async (path) => {
      showStatus(true);
      showApplication(`/settings/${path}${deepLink}`, "/bazarr");

      const retry = await screen.findByRole("button", { name: "Try again" });
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Translation runtime unavailable",
      );
      expect(window.location.pathname).toBe("/bazarr/translation");
      expect(window.location.search).toBe("?tab=defaults&from=bookmark");
      expect(window.location.hash).toBe("#backend-2");
      expect(
        screen.queryByRole("tab", { name: "Defaults" }),
      ).not.toBeInTheDocument();

      showStatus(false);
      fireEvent.click(retry);

      expect(
        await screen.findByRole("tab", { name: "Defaults" }),
      ).toHaveAttribute("aria-selected", "true");
    },
  );
});

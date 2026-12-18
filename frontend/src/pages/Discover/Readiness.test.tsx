/* eslint-disable camelcase -- API fixtures retain transport field names. */
import { createMemoryRouter, RouterProvider } from "react-router";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { AllProviders } from "@/providers";
import { rawRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import Discover from "./testHarness";

// No Discover test registered a handler for the provider-hub endpoint, so the
// Hub query always failed, readiness was always "unknown", and neither branch
// of this notice was ever rendered in the suite. The copy went out unguarded,
// which is how it came to tell a reader that an installed provider is built in
// on evidence that does not establish it.

const movie = {
  source: "tmdb",
  source_id: "tmdb:movie:42",
  id: 42,
  media_type: "movie",
  title: "Northern Light",
  year: 2008,
  imdb_id: "tt0080274",
  mapping_status: "resolved",
  overview: "A journey north.",
  poster_url: null,
  backdrop_url: null,
};

const envelope = {
  source: "tmdb",
  status: "available",
  configured: true,
  revision: "feed-one",
  locale: "en-US",
};

function install(overrides: Record<string, unknown> = {}) {
  return {
    provider_id: "catalog-example",
    name: "Catalog Example",
    state: "active",
    trusted: true,
    needs_restart: false,
    origin: "catalog",
    ...overrides,
  };
}

function serve(
  enabled: string[],
  installs: Record<string, unknown>[] | "pending",
) {
  server.use(
    http.get("/api/system/settings", () =>
      HttpResponse.json({
        general: { theme: "auto", enabled_providers: enabled },
        discover: {
          tmdb_configured: true,
          metadata_revision: "feed-one",
          locale: "en-US",
        },
      }),
    ),
    http.get("/api/system/languages", () =>
      HttpResponse.json([
        { code2: "en", code3: "eng", name: "English", enabled: true },
      ]),
    ),
    http.get("/api/system/languages/profiles", () => HttpResponse.json([])),
    http.get("/api/provider-hub/providers", () =>
      installs === "pending"
        ? new Promise<never>(() => undefined)
        : HttpResponse.json({ data: installs }),
    ),
    http.get("/api/discover/metadata/status", () =>
      HttpResponse.json({ data: envelope }),
    ),
    http.get("/api/discover/metadata/search", () =>
      HttpResponse.json({ data: { ...envelope, items: [movie] } }),
    ),
    http.get("/api/discover/metadata/movies/42", () =>
      HttpResponse.json({ data: { ...envelope, item: movie } }),
    ),
  );
}

function open() {
  const router = createMemoryRouter(
    [
      { path: "/discover", element: <Discover /> },
      { path: "/subtitle-hub", element: <div>Subtitle Hub</div> },
    ],
    { initialEntries: ["/discover"] },
  );
  rawRender(
    <AllProviders>
      <RouterProvider router={router} />
    </AllProviders>,
  );
  return { user: userEvent.setup(), router };
}

async function enterDetail(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText("Search"), "Northern");
  await user.click(
    await screen.findByRole("button", { name: "Northern Light (2008)" }),
  );
  await screen.findByRole("heading", { name: "Northern Light" });
  await waitFor(() =>
    expect(screen.getByLabelText("IMDb ID")).toHaveValue("tt0080274"),
  );
}

// The page carries a second live region for search progress, so the notice is
// identified by the Hub link only it offers before a search.
function readinessNotice() {
  return (
    screen
      .queryAllByRole("status")
      .find((region) =>
        /Open the Subtitle Hub/.test(region.textContent ?? ""),
      ) ?? null
  );
}

async function findReadinessNotice() {
  await waitFor(() => expect(readinessNotice()).not.toBeNull());
  return readinessNotice() as HTMLElement;
}

async function settle(user: ReturnType<typeof userEvent.setup>) {
  await enterDetail(user);
  await screen.findByRole("button", { name: /Find subtitles/ });
  await screen.findByRole("combobox", { name: /Subtitle language/ });
}

beforeEach(() => {
  localStorage.clear();
  queryClient.clear();
});

it("says nothing is enabled when nothing is enabled", async () => {
  serve([], []);
  const { user } = open();
  await enterDetail(user);
  expect(
    await screen.findByRole("link", { name: "Set up providers" }),
  ).toHaveAttribute("href", "/subtitle-hub?tab=marketplace");
  expect(
    screen.queryByRole("button", { name: "Find subtitles" }),
  ).not.toBeInTheDocument();
});

it("stays silent while a searchable catalog provider is enabled", async () => {
  serve(["catalog-example"], [install()]);
  const { user } = open();
  await settle(user);
  expect(readinessNotice()).toBeNull();
});

it("stays silent for an active, enabled provider from a community or local source", async () => {
  serve(["catalog-example"], [install({ trusted: false })]);
  const { user } = open();
  await settle(user);
  expect(readinessNotice()).toBeNull();
});

it("calls a provider built in only when the Hub has never heard of it", async () => {
  serve(["bsplayer"], []);
  const { user } = open();
  await enterDetail(user);
  const notice = await findReadinessNotice();
  expect(notice).toHaveTextContent(/bsplayer is not a catalog provider/);
  expect(notice).toHaveTextContent(/installed catalog providers only/);
});

// The two installed states the old copy called built-in and could not know.
it.each([
  [
    "waiting for a restart",
    { needs_restart: true },
    /Catalog Example is waiting for a restart/,
  ],
  ["not active", { state: "error" }, /Catalog Example is not active \(error\)/],
])(
  "does not call a provider built in when it is installed but %s",
  async (_name, overrides, expected) => {
    serve(["catalog-example"], [install(overrides)]);
    const { user } = open();
    await enterDetail(user);
    const notice = await findReadinessNotice();
    expect(notice).toHaveTextContent(expected);
    // The claim a reader must never be given about a provider they installed
    // from the very marketplace this notice links to.
    expect(notice).not.toHaveTextContent(/built-in/);
    expect(notice).not.toHaveTextContent(/not a catalog provider/);
  },
);

it("gives each provider the reason that actually applies to it", async () => {
  serve(["bsplayer", "catalog-example"], [install({ needs_restart: true })]);
  const { user } = open();
  await enterDetail(user);
  const notice = await findReadinessNotice();
  expect(notice).toHaveTextContent(/bsplayer is not a catalog provider/);
  expect(notice).toHaveTextContent(/Catalog Example is waiting for a restart/);
});

// Grouping several providers under one reason is the ordinary case, not the
// edge one: a stock install has three enabled built-ins, and the live capture
// read "bsplayer, gestdown and yifysubtitles are not a catalog provider".
it("counts correctly when several providers share one reason", async () => {
  serve(["bsplayer", "gestdown", "yifysubtitles"], []);
  const { user } = open();
  await enterDetail(user);
  const notice = await findReadinessNotice();
  expect(notice).toHaveTextContent(
    /bsplayer, gestdown and yifysubtitles are not catalog providers\./,
  );
  expect(notice).not.toHaveTextContent(/are not a catalog provider/);
});

it("keeps each group on its own number", async () => {
  serve(
    ["bsplayer", "catalog-example", "catalog-two"],
    [
      install({ needs_restart: true }),
      install({
        provider_id: "catalog-two",
        name: "Catalog Two",
        needs_restart: true,
      }),
    ],
  );
  const { user } = open();
  await enterDetail(user);
  const notice = await findReadinessNotice();
  expect(notice).toHaveTextContent(/bsplayer is not a catalog provider\./);
  expect(notice).toHaveTextContent(
    /Catalog Example and Catalog Two are waiting for a restart\./,
  );
});

it("names a provider the way the Hub names it, not by its raw id", async () => {
  serve(["catalog-example"], [install({ needs_restart: true })]);
  const { user } = open();
  await enterDetail(user);
  const notice = await findReadinessNotice();
  expect(notice).toHaveTextContent(/Catalog Example/);
  expect(notice).not.toHaveTextContent(/catalog-example/);
});

it("withholds the notice entirely while the Hub has not answered", async () => {
  serve(["bsplayer"], "pending");
  const { user } = open();
  await settle(user);
  // Naming a reason before the Hub has answered would be a guess, so nothing
  // is said at all.
  expect(readinessNotice()).toBeNull();
});

/* eslint-disable @typescript-eslint/no-empty-function */

import { notifications } from "@mantine/notifications";
import { cleanup, configure } from "@testing-library/react";
import { http } from "msw";
import { HttpResponse } from "msw";
import { vi, vitest } from "vitest";
import "@testing-library/jest-dom";
import queryClient from "@/apis/queries";
import { buildSessionFixture } from "@/tests/session";
import { PERMISSIONS } from "@/types/session";
import server from "./mocks/node";

// Testing Library's async queries have their own 1s budget, separate from
// vitest's 20s per-test timeout. jsdom suites run in parallel forks, so on a
// loaded machine a render that is perfectly correct can take longer than a
// second to settle, and files that pass on their own fail in a full run. This
// is not a threshold for correctness: a query that will never settle still
// fails, it just takes longer to say so.
configure({ asyncUtilTimeout: 5000 });

vi.mock("recharts", async () => {
  const OriginalRechartsModule = await vi.importActual("recharts");

  return {
    ...OriginalRechartsModule,
    ResponsiveContainer: ({ children }: { children: React.ReactNode }) => (
      <div style={{ width: "100%", height: "100%" }}>{children}</div>
    ),
  };
});

// From https://stackoverflow.com/questions/39830580/jest-test-fails-typeerror-window-matchmedia-is-not-a-function
Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: vitest.fn().mockImplementation((query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vitest.fn(), // Deprecated
    removeListener: vitest.fn(), // Deprecated
    addEventListener: vitest.fn(),
    removeEventListener: vitest.fn(),
    dispatchEvent: vitest.fn(),
  })),
});

// From https://github.com/mantinedev/mantine/blob/master/configuration/jest/jsdom.mocks.js
class ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

window.ResizeObserver = ResizeObserver;

window.scrollTo = () => {};

// jsdom does not implement scrollIntoView; Mantine's Select schedules a
// scroll-to-selected on open, which otherwise throws as an uncaught timer.
window.HTMLElement.prototype.scrollIntoView = () => {};

beforeAll(() => {
  server.listen({ onUnhandledRequest: "error" });
});

beforeEach(() => {
  server.resetHandlers();
  const defaultSession = {
    ...buildSessionFixture(PERMISSIONS, {
      auth: { type: null, password_min_length: 8 },
    }),
    ui: {
      general: {
        theme: "auto",
      },
    },
  };
  window.Bazarr = {
    baseUrl: "",
    canUpdate: false,
    hasUpdate: false,
    session: defaultSession,
  };
  server.use(
    http.get("/api/system/session", () => {
      return HttpResponse.json(defaultSession);
    }),
    http.get("/api/system/settings", () => {
      return HttpResponse.json({
        general: {
          theme: "auto",
        },
      });
    }),
    http.get("/api/system/languages/audio", () => {
      return HttpResponse.json([]);
    }),
    http.get("/api/system/languages/profiles", () => {
      return HttpResponse.json([]);
    }),
    http.get("/api/subtitles/upgradable", () => {
      return HttpResponse.json({ movies: [], series: [] });
    }),
  );
});

afterEach(async () => {
  // Vitest unwinds hooks in reverse registration order. Unmount before
  // clearing shared state so active observers cannot refill the next test's
  // settings cache using handlers that have already been reset.
  cleanup();
  // The toast store outlives the tree that showed a notification: left
  // alone, a test's refusal toast is still rendered when the next test shows
  // the same sentence, and a findByText finds two. A slow shard makes the
  // overlap certain rather than occasional.
  notifications.clean();
  await queryClient.cancelQueries();
  queryClient.clear();
  delete (window as Partial<Window>).Bazarr;
  server.resetHandlers();
});

afterAll(() => server.close());

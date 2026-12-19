import { createMemoryRouter, RouterProvider } from "react-router";
import { AppShell } from "@mantine/core";
import { beforeEach, expect, it, vi } from "vitest";
import NavbarProvider from "@/contexts/Navbar";
import { AllProviders } from "@/providers";
import { RouterItemContext } from "@/Router";
import type { CustomRouteObject } from "@/Router/type";
import { act, rawRender, screen, within } from "@/tests";
import AppHeader from "./Header";

function mountHeader(
  initialEntry = "/discover",
  routeItems: CustomRouteObject[] = [],
) {
  const router = createMemoryRouter(
    [
      {
        path: "*",
        element: (
          <RouterItemContext.Provider value={routeItems}>
            <NavbarProvider value={{ showed: false, show: vi.fn() }}>
              <AppShell header={{ height: 60 }}>
                <AppHeader />
              </AppShell>
            </NavbarProvider>
          </RouterItemContext.Provider>
        ),
      },
    ],
    { initialEntries: [initialEntry] },
  );
  rawRender(
    <AllProviders>
      <RouterProvider router={router} />
    </AllProviders>,
  );
  return screen.getByRole("banner");
}

function scrollTo(y: number) {
  act(() => {
    window.scrollY = y;
    window.dispatchEvent(new Event("scroll"));
  });
}

beforeEach(() => {
  window.scrollY = 0;
});

it("keeps no surface of its own while nothing has scrolled under it", () => {
  // At the top the shell has already offset the content, so a surface here
  // only cuts the page in two and slices through the hero glow reaching up
  // into this band.
  expect(mountHeader()).toHaveAttribute("data-scrolled", "false");
});

it("takes a surface once content passes underneath", () => {
  const header = mountHeader();
  scrollTo(120);
  expect(header).toHaveAttribute("data-scrolled", "true");
});

it("gives it up again on the way back to the top", () => {
  const header = mountHeader();
  scrollTo(120);
  scrollTo(0);
  expect(header).toHaveAttribute("data-scrolled", "false");
});

it("ignores a scroll too small to put anything behind it", () => {
  // A rubber-band scroll or a one-pixel jitter must not flicker the surface.
  const header = mountHeader();
  scrollTo(3);
  expect(header).toHaveAttribute("data-scrolled", "false");
});

it("starts with a surface when the page is restored part-way down", () => {
  window.scrollY = 400;
  expect(mountHeader()).toHaveAttribute("data-scrolled", "true");
});

it("shows the matched plugin page label in the header", () => {
  const routeItems: CustomRouteObject[] = [
    {
      path: "/",
      children: [{ path: "plugins/sample_ext/overview", name: "Insights" }],
    },
  ];
  const matched = mountHeader("/plugins/sample_ext/overview", routeItems);
  expect(within(matched).getByText("Insights")).toBeVisible();
});

it("falls back to Plugins in the header when a plugin page route is unmatched", () => {
  const fallback = mountHeader("/plugins/missing_ext/page", [
    { path: "/", children: [] },
  ]);
  expect(within(fallback).getByText("Plugins")).toBeVisible();
});

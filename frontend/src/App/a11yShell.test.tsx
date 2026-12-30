import { createMemoryRouter, RouterProvider } from "react-router";
import { AppShell } from "@mantine/core";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import NavbarProvider from "@/contexts/Navbar";
import Authentication from "@/pages/Authentication";
import { AllProviders } from "@/providers";
import { RouterItemContext } from "@/Router";
import { customRender, rawRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import AppHeader from "./Header";

describe("Accessibility landmarks, headings, and titles", () => {
  it("renders a route h1 in AppHeader and syncs document.title", async () => {
    const router = createMemoryRouter(
      [
        {
          path: "*",
          element: (
            <RouterItemContext.Provider value={[]}>
              <NavbarProvider value={{ showed: false, show: vi.fn() }}>
                <AppShell header={{ height: 60 }}>
                  <a href="#main-content" className="bz-skip-link">
                    Skip to main content
                  </a>
                  <AppHeader />
                  <AppShell.Main id="main-content" tabIndex={-1}>
                    <p>Body</p>
                  </AppShell.Main>
                </AppShell>
              </NavbarProvider>
            </RouterItemContext.Provider>
          ),
        },
      ],
      { initialEntries: ["/movies"] },
    );
    rawRender(
      <AllProviders>
        <RouterProvider router={router} />
      </AllProviders>,
    );

    expect(
      screen.getByRole("link", { name: "Skip to main content" }),
    ).toHaveAttribute("href", "#main-content");
    expect(screen.getByRole("main")).toHaveAttribute("id", "main-content");
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "Movies",
    );
    await waitFor(() => expect(document.title).toBe("Movies - Bazarr+"));
  });

  it("renders main landmark, h1 heading, and document.title on Authentication page", async () => {
    server.use(
      http.get("/system/backdrops", () => HttpResponse.json({ backdrops: [] })),
    );
    customRender(<Authentication />);

    expect(screen.getByRole("main")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "Bazarr+",
    );
    await waitFor(() => expect(document.title).toBe("Sign in - Bazarr+"));
  });
});

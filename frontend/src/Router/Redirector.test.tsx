import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useSession } from "@/apis/hooks";
import { useOnboardingState } from "@/pages/Setup/useOnboardingState";
import { useRouteItems } from "@/Router";
import { CustomRouteObject } from "@/Router/type";
import Redirector from "./Redirector";

const navigate = vi.fn();

vi.mock("react-router", () => ({
  useNavigate: () => navigate,
}));

vi.mock("@/apis/hooks", () => ({
  useSession: vi.fn(),
}));

vi.mock("@/pages/Setup/useOnboardingState", () => ({
  useOnboardingState: vi.fn(),
}));

vi.mock("@/Router", () => ({
  useRouteItems: vi.fn(),
}));

vi.mock("@mantine/core", () => ({
  LoadingOverlay: () => null,
  Alert: ({ title, children }: { title: string; children: unknown }) => (
    <div role="alert">
      {title}
      {children as never}
    </div>
  ),
  Button: ({ children }: { children: unknown }) => (
    <button>{children as never}</button>
  ),
  Center: ({ children }: { children: unknown }) => (
    <div>{children as never}</div>
  ),
  Stack: ({ children }: { children: unknown }) => (
    <div>{children as never}</div>
  ),
}));

const mockedSession = vi.mocked(useSession);
const mockedOnboarding = vi.mocked(useOnboardingState);
const mockedRoutes = vi.mocked(useRouteItems);

const defaultRoutes: CustomRouteObject[] = [
  {
    path: "/",
    children: [
      { path: "discover", name: "Discover", element: "discover" },
      {
        path: "series",
        name: "My series",
        children: [{ index: true, element: "series" }],
      },
      { path: "account", hidden: true, element: "account" },
    ],
  },
];

function withState({
  session,
  needsOnboarding,
  isLoading,
  isError = false,
  routes = defaultRoutes,
}: {
  session: unknown;
  needsOnboarding: boolean;
  isLoading: boolean;
  isError?: boolean;
  routes?: CustomRouteObject[];
}) {
  mockedSession.mockReturnValue({
    data: session,
    isError,
    error: isError ? new Error("Network Error") : null,
    isFetching: false,
    refetch: vi.fn(),
  } as unknown as ReturnType<typeof useSession>);
  mockedOnboarding.mockReturnValue({ needsOnboarding, isLoading });
  mockedRoutes.mockReturnValue(routes);
}

describe("Redirector", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("sends a fresh install to the first-run wizard", () => {
    withState({
      session: { authenticated: true, permissions: ["admin"] },
      needsOnboarding: true,
      isLoading: false,
    });

    render(<Redirector />);

    expect(navigate).toHaveBeenCalledWith("/setup", { replace: true });
    expect(navigate).not.toHaveBeenCalledWith("/discover", { replace: true });
  });

  it("opens Discover for a configured install or Searcher", () => {
    withState({
      session: { authenticated: true, permissions: ["discover.search"] },
      needsOnboarding: false,
      isLoading: false,
      routes: [
        {
          path: "/",
          children: [
            { path: "discover", name: "Discover", element: "discover" },
            { path: "account", hidden: true, element: "account" },
          ],
        },
      ],
    });

    render(<Redirector />);

    expect(navigate).toHaveBeenCalledWith("/discover", { replace: true });
    expect(navigate).not.toHaveBeenCalledWith("/setup", { replace: true });
  });

  it("opens Series for a library.read-only role without Discover", () => {
    withState({
      session: { authenticated: true, permissions: ["library.read"] },
      needsOnboarding: false,
      isLoading: false,
      routes: [
        {
          path: "/",
          children: [
            {
              path: "series",
              name: "My series",
              children: [{ index: true, element: "series" }],
            },
            { path: "account", hidden: true, element: "account" },
          ],
        },
      ],
    });

    render(<Redirector />);

    expect(navigate).toHaveBeenCalledWith("/series", { replace: true });
  });

  it("falls back to Account when the user has no permitted pages", () => {
    withState({
      session: { authenticated: true, permissions: [] },
      needsOnboarding: false,
      isLoading: false,
      routes: [
        {
          path: "/",
          children: [{ path: "account", hidden: true, element: "account" }],
        },
      ],
    });

    render(<Redirector />);

    expect(navigate).toHaveBeenCalledWith("/account", { replace: true });
  });

  it("waits for both reads instead of deciding on one of them", () => {
    withState({
      session: { authenticated: true, permissions: ["admin"] },
      needsOnboarding: true,
      isLoading: true,
    });
    render(<Redirector />);
    expect(navigate).not.toHaveBeenCalled();
  });

  it("says so instead of spinning forever when session will not answer", () => {
    withState({
      session: undefined,
      needsOnboarding: true,
      isLoading: false,
      isError: true,
    });

    render(<Redirector />);

    expect(navigate).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent(
      /Bazarr\+ did not answer/i,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("Network Error");
    expect(
      screen.getByRole("button", { name: /try again/i }),
    ).toBeInTheDocument();
  });
});

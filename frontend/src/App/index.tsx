import { FunctionComponent, useEffect, useRef, useState } from "react";
import { Navigate, Outlet, useNavigate } from "react-router";
import {
  Alert,
  AppShell,
  Center,
  Group,
  Loader,
  Stack,
  Text,
} from "@mantine/core";
import { useWindowEvent } from "@mantine/hooks";
import { showNotification } from "@mantine/notifications";
import {
  faCheck,
  faCircle,
  faExclamationTriangle,
  faSpinner,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useQueryClient } from "@tanstack/react-query";
import { SESSION_QUERY_KEY, usePermissions } from "@/apis/hooks";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import AppNavbar from "@/App/Navbar";
import logoSrc from "@/assets/images/logo_no_orb128.png";
import ErrorBoundary from "@/components/ErrorBoundary";
import { useWhatsNewAutoOpen } from "@/components/modals/useWhatsNewAutoOpen";
import NavbarProvider from "@/contexts/Navbar";
import OnlineProvider from "@/contexts/Online";
import { notification } from "@/modules/notification";
import CriticalError from "@/pages/errors/CriticalError";
import { useOnboardingState } from "@/pages/Setup/useOnboardingState";
import { RouterNames } from "@/Router/RouterNames";
import { Environment } from "@/utilities";
import { consumeRestartReloadPending } from "@/utilities/restart";
import { registerAppNavigate } from "@/utilities/whatsNew";
import AppHeader from "./Header";
import shellStyles from "./AppShell.module.scss";

interface SupervisorStatus {
  state: "starting" | "running" | "crashed" | "stopping";
  stage: string;
  stage_index: number;
  stage_total: number;
  stages: string[];
}

const App: FunctionComponent = () => {
  const navigate = useNavigate();

  // Expose a live navigate to the What's New modal (it renders outside the Router, and the
  // router is rebuilt on data changes, so a captured navigate would go stale).
  useEffect(() => {
    registerAppNavigate(navigate);
  }, [navigate]);

  const [criticalError, setCriticalError] = useState<string | null>(null);
  const [navbar, setNavbar] = useState(false);
  const [online, setOnline] = useState(false);
  const [hasConnected, setHasConnected] = useState(false);
  const [supervisor, setSupervisor] = useState<SupervisorStatus | null>(null);
  const previousOnline = useRef(false);

  const queryClient = useQueryClient();
  const {
    can,
    loaded: sessionLoaded,
    signedOut,
    permissions,
  } = usePermissions();
  const permissionsRef = useRef(permissions);
  permissionsRef.current = permissions;

  // Show the "What's New" wizard once after upgrading, but only once authenticated and
  // loaded (sessionLoaded) so it never appears over the login screen. Also suppress it
  // while the first-run onboarding wizard is active (it renders at /setup): the modal is
  // opened via the global modal manager during the transient "/" mount before the
  // redirect, so it would otherwise stack on top of onboarding. useWhatsNewAutoOpen
  // early-returns without marking the version seen when disabled, so it still appears the
  // first time the user lands in-app after finishing or skipping setup. Gating on
  // needsOnboarding (not setup_complete) keeps existing installs seeing What's New.
  const { needsOnboarding, isLoading: onboardingLoading } =
    useOnboardingState();
  useWhatsNewAutoOpen(sessionLoaded && !onboardingLoading && !needsOnboarding);

  // Stream supervisor status via SSE during startup.
  // When backend reports "running", invalidate the session cache to trigger
  // an immediate refetch (bypasses any retry/backoff state).
  useEffect(() => {
    if (sessionLoaded || signedOut || typeof EventSource === "undefined") {
      return;
    }

    const url = `${Environment.baseUrl}/_supervisor/events`;
    const es = new EventSource(url);
    es.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data);
        setSupervisor(data);
        if (data.state === "running") {
          void queryClient.invalidateQueries({
            queryKey: SESSION_QUERY_KEY,
          });
          if (can("admin")) {
            void queryClient.invalidateQueries({
              queryKey: [QueryKeys.System, QueryKeys.Settings],
            });
          }
        }
      } catch {
        // ignore parse errors
      }
    };
    return () => es.close();
  }, [sessionLoaded, signedOut, queryClient, can]);

  useWindowEvent("app-permission-denied", ({ detail }) => {
    const label = detail.permission
      ? `Missing permission: ${detail.permission}`
      : detail.message || "You do not have permission for this action.";
    showNotification(notification.warn("Permission required", label));
    const prevKey = [...permissionsRef.current].sort().join(",");
    void queryClient
      .fetchQuery({
        queryKey: SESSION_QUERY_KEY,
        queryFn: () => api.system.session(),
        staleTime: 0,
      })
      .then((refreshed) => {
        const nextPerms =
          refreshed &&
          typeof refreshed === "object" &&
          "permissions" in refreshed &&
          Array.isArray((refreshed as { permissions?: unknown }).permissions)
            ? [...(refreshed as { permissions: string[] }).permissions]
                .sort()
                .join(",")
            : prevKey;
        if (nextPerms !== prevKey) {
          window.location.reload();
        }
      })
      .catch(() => {
        // ignore refetch error; 401 handler signs out if session expired
      });
  });

  useWindowEvent("app-critical-error", ({ detail }) => {
    setCriticalError(detail.message);
  });

  useWindowEvent("app-auth-changed", (ev) => {
    if (!ev.detail.authenticated) {
      void navigate(RouterNames.Auth);
    }
  });

  useWindowEvent("app-online-status", ({ detail }) => {
    setOnline(detail.online);
    if (detail.online) {
      setHasConnected(true);
    }
  });

  useEffect(() => {
    const reconnected = online && hasConnected && !previousOnline.current;
    previousOnline.current = online;

    if (!reconnected) {
      return;
    }

    void queryClient.invalidateQueries();
    void queryClient.refetchQueries({ type: "active" });

    if (consumeRestartReloadPending()) {
      window.setTimeout(() => {
        window.location.reload();
      }, 250);
    }
  }, [hasConnected, online, queryClient]);

  useEffect(() => {
    if (Environment.hasUpdate) {
      showNotification(
        notification.info(
          "Update available",
          "A new version of Bazarr is ready, restart is required",
        ),
      );
    }
  }, []);

  if (criticalError !== null) {
    return <CriticalError message={criticalError}></CriticalError>;
  }

  if (signedOut) {
    return <Navigate to={RouterNames.Auth} replace />;
  }

  // Startup screen: session not loaded yet (backend not ready)
  if (!sessionLoaded) {
    const isCrashed = supervisor?.state === "crashed";
    const stages = supervisor?.stages ?? [];
    const stageIndex = supervisor?.stage_index ?? -1;
    // Add "Loading configuration" as final frontend-only stage
    const allStages =
      stages.length > 0
        ? [...stages.slice(0, -1), "Loading configuration"]
        : [];
    const currentIndex =
      supervisor?.state === "running" && !sessionLoaded
        ? allStages.length - 1
        : stageIndex;

    return (
      <Center
        style={{
          height: "100dvh",
          background: "var(--bz-surface-ground, #121125)",
        }}
      >
        <Stack align="center" gap="lg" role="status" aria-live="polite">
          <img
            src={logoSrc}
            alt="Bazarr+"
            width={64}
            height={64}
            style={{ opacity: 0.8 }}
          />
          <Text size="lg" fw={600} c="var(--bz-text-primary)">
            Bazarr+ is starting up
          </Text>
          {isCrashed ? (
            <Text size="sm" c="red">
              Backend process crashed. Restarting...
            </Text>
          ) : (
            <Stack gap={4} style={{ minWidth: 220 }}>
              {allStages.map((stage, i) => {
                const done = i < currentIndex;
                const active = i === currentIndex;
                return (
                  <Group key={stage} gap="xs" wrap="nowrap">
                    <FontAwesomeIcon
                      icon={done ? faCheck : active ? faSpinner : faCircle}
                      size="xs"
                      spin={active}
                      style={{
                        width: 14,
                        color: done
                          ? "var(--mantine-color-green-6)"
                          : active
                            ? "var(--mantine-color-orange-5)"
                            : "var(--bz-text-disabled, #555)",
                      }}
                    />
                    <Text
                      size="xs"
                      c={
                        done
                          ? "var(--bz-text-tertiary)"
                          : active
                            ? "var(--bz-text-primary)"
                            : "var(--bz-text-disabled)"
                      }
                      fw={active ? 500 : 400}
                    >
                      {stage}
                    </Text>
                  </Group>
                );
              })}
            </Stack>
          )}
          <Loader size="sm" color={isCrashed ? "red" : "orange"} />
        </Stack>
      </Center>
    );
  }

  return (
    <ErrorBoundary>
      <NavbarProvider value={{ showed: navbar, show: setNavbar }}>
        <OnlineProvider value={{ online, setOnline }}>
          <AppShell
            className={shellStyles.shell}
            layout="alt"
            navbar={{
              width: 72,
              breakpoint: "sm",
              collapsed: { mobile: true },
            }}
            header={{ height: { base: 60, sm: 82 } }}
            padding={0}
          >
            <a href="#main-content" className="bz-skip-link">
              Skip to main content
            </a>
            <AppHeader />
            <AppNavbar></AppNavbar>
            <AppShell.Main
              id="main-content"
              tabIndex={-1}
              className={shellStyles.main}
            >
              {!online && hasConnected && (
                <Alert
                  color="yellow"
                  icon={<FontAwesomeIcon icon={faExclamationTriangle} />}
                  mx="md"
                  mt="md"
                  mb="md"
                  radius="md"
                >
                  <Text size="sm">
                    Connection to backend lost. Reconnecting...
                  </Text>
                </Alert>
              )}
              <Outlet />
            </AppShell.Main>
          </AppShell>
        </OnlineProvider>
      </NavbarProvider>
    </ErrorBoundary>
  );
};

export default App;

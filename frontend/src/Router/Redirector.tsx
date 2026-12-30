import { FunctionComponent, useEffect } from "react";
import { useNavigate } from "react-router";
import { Alert, Button, Center, LoadingOverlay, Stack } from "@mantine/core";
import { useSession } from "@/apis/hooks";
import { useOnboardingState } from "@/pages/Setup/useOnboardingState";
import { useRouteItems } from "@/Router";
import { landingPath } from "@/Router/permissions";

const Redirector: FunctionComponent = () => {
  const { data, isError, error, isFetching, refetch } = useSession();
  const { needsOnboarding, isLoading } = useOnboardingState();
  const routes = useRouteItems();

  const navigate = useNavigate();

  useEffect(() => {
    if (isLoading || data === undefined) return;

    if (needsOnboarding) {
      void navigate("/setup", { replace: true });
      return;
    }

    void navigate(landingPath(routes), { replace: true });
  }, [data, navigate, needsOnboarding, isLoading, routes]);

  if (isError && data === undefined) {
    return (
      <Center mih="60vh" p="md">
        <Alert color="red" title="Bazarr+ did not answer" maw={520}>
          <Stack gap="sm" align="flex-start">
            {error instanceof Error && error.message.length > 0
              ? error.message
              : "The session request failed, so we cannot tell which page to open."}
            <Button
              variant="default"
              loading={isFetching}
              onClick={() => void refetch()}
            >
              Try again
            </Button>
          </Stack>
        </Alert>
      </Center>
    );
  }

  return <LoadingOverlay visible></LoadingOverlay>;
};

export default Redirector;

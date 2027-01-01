import { FunctionComponent } from "react";
import { useLocation, useNavigate } from "react-router";
import {
  Box,
  Button,
  Center,
  Code,
  Container,
  Stack,
  Text,
  Title,
} from "@mantine/core";
import { faEyeSlash as fasEyeSlash } from "@fortawesome/free-regular-svg-icons";
import { faArrowLeft, faLock } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { usePermissions } from "@/apis/hooks";
import { useRouteItems, useRoutePermission } from "@/Router";
import { landingPath } from "@/Router/permissions";

const NotFound: FunctionComponent = () => {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const routes = useRouteItems();
  const requiredPermission = useRoutePermission(pathname);
  const { can, session } = usePermissions();

  const isForbidden =
    requiredPermission !== undefined && !can(requiredPermission);
  const home = landingPath(routes);

  return (
    <Container my="lg">
      <Center>
        <Stack align="center" gap="md">
          <Title order={1}>
            <Box component="span" mr="md">
              <FontAwesomeIcon
                icon={isForbidden ? faLock : fasEyeSlash}
              ></FontAwesomeIcon>
            </Box>
            {isForbidden ? "You do not have access to this page" : "404"}
          </Title>
          {isForbidden ? (
            <Stack align="center" gap="xs">
              <Text c="var(--bz-text-secondary)" ta="center">
                This page requires the <Code>{requiredPermission}</Code>{" "}
                permission.
              </Text>
              {session?.role?.name && (
                <Text size="sm" c="var(--bz-text-tertiary)" ta="center">
                  Your current role is {session.role.name}.
                </Text>
              )}
            </Stack>
          ) : (
            <Text c="var(--bz-text-secondary)">
              Page not found. The page you requested does not exist.
            </Text>
          )}
          <Button
            variant="light"
            leftSection={<FontAwesomeIcon icon={faArrowLeft} />}
            onClick={() => navigate(home)}
          >
            Go to Home
          </Button>
        </Stack>
      </Center>
    </Container>
  );
};

export default NotFound;

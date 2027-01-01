import { FunctionComponent } from "react";
import {
  Badge,
  Button,
  Container,
  Divider,
  Group,
  Stack,
  Text,
  Title,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { faRightFromBracket } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useSession, useSystem } from "@/apis/hooks";
import { useAppTitle } from "@/apis/hooks/site";
import { PERMISSION_DESCRIPTIONS } from "@/types/session";

const AccountView: FunctionComponent = () => {
  const appTitle = useAppTitle();
  useDocumentTitle(`Account - ${appTitle}`);

  const { data: session } = useSession();
  const { logout } = useSystem();

  const username = session?.user.username ?? "Administrator";
  const roleName = session?.role.name ?? "Administrator";
  const permissions = session?.permissions ?? [];
  const hasLogout = session?.auth.type === "form";

  return (
    <Container size="md" py="lg">
      <Stack gap="lg">
        <Group justify="space-between" align="flex-start">
          <Stack gap={4}>
            <Title order={2}>Account</Title>
            <Text size="sm" c="var(--bz-text-secondary)">
              Signed in as {username} ({roleName})
            </Text>
          </Stack>
          {hasLogout && (
            <Button
              variant="default"
              leftSection={<FontAwesomeIcon icon={faRightFromBracket} />}
              onClick={() => logout()}
            >
              Sign out
            </Button>
          )}
        </Group>

        <Divider />

        <Stack gap="sm">
          <Title order={4}>Permissions</Title>
          {permissions.length === 0 ? (
            <Text size="sm" c="var(--bz-text-secondary)">
              Your current role ({roleName}) does not grant access to any
              application sections yet. Ask an administrator to assign a role
              with the permissions you need.
            </Text>
          ) : (
            <Stack gap="xs">
              {permissions.map((perm) => (
                <Group key={perm} gap="sm" align="flex-start" wrap="nowrap">
                  <Badge variant="light" color="yellow" size="sm" miw={140}>
                    {perm}
                  </Badge>
                  <Text size="sm" c="var(--bz-text-secondary)">
                    {PERMISSION_DESCRIPTIONS[perm]}
                  </Text>
                </Group>
              ))}
            </Stack>
          )}
        </Stack>
      </Stack>
    </Container>
  );
};

export default AccountView;

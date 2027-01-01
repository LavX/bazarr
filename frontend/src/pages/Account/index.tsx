import { FormEvent, FunctionComponent, useState } from "react";
import {
  Alert,
  Badge,
  Button,
  Code,
  Container,
  Divider,
  Group,
  Modal,
  PasswordInput,
  Stack,
  Text,
  Title,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import {
  faCopy,
  faEye,
  faEyeSlash,
  faKey,
  faRightFromBracket,
  faRotate,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  getUsersErrorMessage,
  useChangeOwnPassword,
  useOwnApiKey,
  useRotateOwnApiKey,
  useSession,
  useSystem,
} from "@/apis/hooks";
import { useAppTitle } from "@/apis/hooks/site";
import TokenRevealModal from "@/components/modals/TokenRevealModal";
import { PERMISSION_DESCRIPTIONS } from "@/types/session";
import { useCopyText } from "@/utilities/clipboard";
import { Environment } from "@/utilities/env";
import PasskeysSection from "./PasskeysSection";

export interface AccountViewProps {
  onReload?: () => void;
}

const AccountView: FunctionComponent<AccountViewProps> = ({
  onReload = () => window.location.reload(),
}) => {
  const appTitle = useAppTitle();
  useDocumentTitle(`Account - ${appTitle}`);

  const { data: session } = useSession();
  const { logout } = useSystem();
  const changePassword = useChangeOwnPassword();
  const fetchOwnKey = useOwnApiKey();
  const rotateOwnKey = useRotateOwnApiKey();

  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [passwordError, setPasswordError] = useState<string | null>(null);

  const [revealedKey, setRevealedKey] = useState<string | null>(null);
  const [keyError, setKeyError] = useState<string | null>(null);
  const [confirmRotate, setConfirmRotate] = useState(false);
  const [rotatedToken, setRotatedToken] = useState<string | null>(null);
  const { copied, statusMessage, copy } = useCopyText();

  const username = session?.user.username ?? "Administrator";
  const roleName = session?.role.name ?? "Administrator";
  const permissions = session?.permissions ?? [];
  const authType = session?.auth.type ?? null;
  const minPasswordLength = session?.auth.password_min_length ?? 8;
  const canChangePassword = authType === "form";

  const handlePasswordSubmit = (event: FormEvent) => {
    event.preventDefault();
    setPasswordError(null);
    if (!currentPassword) {
      setPasswordError("Enter your current password.");
      return;
    }
    if (newPassword.length < minPasswordLength) {
      setPasswordError(
        `New password must be at least ${minPasswordLength} characters.`,
      );
      return;
    }
    if (newPassword !== confirmPassword) {
      setPasswordError("New passwords do not match.");
      return;
    }
    changePassword.mutate(
      { currentPassword, newPassword },
      {
        onSuccess: () => {
          setCurrentPassword("");
          setNewPassword("");
          setConfirmPassword("");
        },
        onError: (err) => {
          setPasswordError(
            getUsersErrorMessage(err, "Could not change password"),
          );
        },
      },
    );
  };

  const handleRevealKey = () => {
    setKeyError(null);
    if (revealedKey !== null) {
      setRevealedKey(null);
      return;
    }
    if (Environment.apiKey) {
      setRevealedKey(Environment.apiKey);
      return;
    }
    fetchOwnKey.mutate(undefined, {
      onSuccess: (res) => setRevealedKey(res.api_key),
      onError: (err) =>
        setKeyError(getUsersErrorMessage(err, "Could not load API key")),
    });
  };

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
          {authType === "form" && (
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

        <Divider />

        <Stack gap="sm">
          <Title order={4}>Password</Title>
          {!canChangePassword ? (
            <Text size="sm" c="dimmed">
              {authType === "basic"
                ? "Password changes are disabled under HTTP Basic authentication. Ask an administrator to update your password in Settings."
                : "Sign-in is turned off for this installation. Enable form sign-in in Settings to set a password."}
            </Text>
          ) : (
            <form onSubmit={handlePasswordSubmit}>
              <Stack gap="sm" maw={420}>
                {passwordError && <Alert color="red">{passwordError}</Alert>}
                <PasswordInput
                  label="Current password"
                  value={currentPassword}
                  onChange={(e) => setCurrentPassword(e.currentTarget.value)}
                  autoComplete="current-password"
                  required
                />
                <PasswordInput
                  label="New password"
                  description={`Minimum ${minPasswordLength} characters.`}
                  value={newPassword}
                  onChange={(e) => setNewPassword(e.currentTarget.value)}
                  autoComplete="new-password"
                  required
                />
                <PasswordInput
                  label="Confirm new password"
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.currentTarget.value)}
                  autoComplete="new-password"
                  required
                />
                <Group>
                  <Button type="submit" loading={changePassword.isPending}>
                    Change password
                  </Button>
                </Group>
              </Stack>
            </form>
          )}
        </Stack>

        <Divider />

        <PasskeysSection authType={authType} username={username} />

        <Divider />

        <Stack gap="sm">
          <Title order={4}>Your API key</Title>
          <Text size="sm" c="dimmed">
            Use this key in the <Code>X-API-KEY</Code> header for integrations
            and scripts acting with your {roleName} permissions.
          </Text>
          {keyError && <Alert color="red">{keyError}</Alert>}
          <Group gap="xs" wrap="wrap">
            <Button
              variant="default"
              leftSection={
                <FontAwesomeIcon
                  icon={revealedKey !== null ? faEyeSlash : faEye}
                />
              }
              loading={fetchOwnKey.isPending}
              onClick={handleRevealKey}
            >
              {revealedKey !== null ? "Hide key" : "Reveal key"}
            </Button>
            {revealedKey !== null && (
              <Button
                variant="light"
                color={copied ? "teal" : "blue"}
                leftSection={<FontAwesomeIcon icon={faCopy} />}
                onClick={() => void copy(revealedKey)}
              >
                {copied ? "Copied" : "Copy"}
              </Button>
            )}
            <Button
              variant="light"
              color="yellow"
              leftSection={<FontAwesomeIcon icon={faRotate} />}
              onClick={() => setConfirmRotate(true)}
            >
              Rotate key
            </Button>
          </Group>
          {revealedKey !== null && (
            <>
              <Code block style={{ overflowWrap: "anywhere" }}>
                {revealedKey}
              </Code>
              <span
                role="status"
                aria-live="polite"
                style={{
                  position: "absolute",
                  width: 1,
                  height: 1,
                  overflow: "hidden",
                  clipPath: "inset(50%)",
                }}
              >
                {statusMessage}
              </span>
            </>
          )}
        </Stack>
      </Stack>

      <Modal
        opened={confirmRotate}
        onClose={() => setConfirmRotate(false)}
        title="Rotate your API key?"
        centered
      >
        <Stack gap="sm">
          <Alert color="yellow" icon={<FontAwesomeIcon icon={faKey} />}>
            Rotating your key immediately stops any webhook, script, or other
            open browser tab using the old key. This page will reload after you
            copy the new key.
          </Alert>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirmRotate(false)}>
              Cancel
            </Button>
            <Button
              color="yellow"
              loading={rotateOwnKey.isPending}
              onClick={() => {
                rotateOwnKey.mutate(undefined, {
                  onSuccess: (res) => {
                    setConfirmRotate(false);
                    setRevealedKey(null);
                    setRotatedToken(res.api_key);
                  },
                  onError: (err) => {
                    setConfirmRotate(false);
                    setKeyError(
                      getUsersErrorMessage(err, "Could not rotate API key"),
                    );
                  },
                });
              }}
            >
              Rotate key
            </Button>
          </Group>
        </Stack>
      </Modal>

      <TokenRevealModal
        token={rotatedToken}
        onClose={() => {
          setRotatedToken(null);
          onReload();
        }}
        title="Copy your new API key"
        warning="This new key is shown only once. Copy it now and update any webhooks or scripts. Closing this dialog reloads the page with your new key."
      />
    </Container>
  );
};

export default AccountView;

import { FC, FormEvent, useState } from "react";
import {
  Alert,
  Button,
  Checkbox,
  Group,
  PasswordInput,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import {
  getUsersErrorMessage,
  useEnableSignin,
  useSession,
} from "@/apis/hooks";
import StepLayout from "@/pages/Setup/StepLayout";
import { NOTHING_WRITTEN, type WizardStepProps } from "./types";

/**
 * Configures the bootstrap administrator account on a fresh install.
 *
 * Sign-in is checked on by default so installs exposed beyond localhost start
 * protected. Leaving the checkbox off (or choosing the shell's trusted-network
 * skip control) keeps no-login mode unchanged.
 */
const AdminAccountStep: FC<WizardStepProps> = ({
  onNext,
  onWritten,
  onBack,
}) => {
  const { data: session } = useSession();
  const enableSignin = useEnableSignin();

  const alreadyEnabled = session?.auth.type !== null && session !== undefined;
  const minPasswordLength = session?.auth.password_min_length ?? 8;

  const [username, setUsername] = useState(session?.user.username ?? "admin");
  const [password, setPassword] = useState("");
  const [requireSignin, setRequireSignin] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const handleContinue = (event?: FormEvent) => {
    event?.preventDefault();
    setError(null);

    if (alreadyEnabled) {
      onNext();
      return;
    }

    if (!requireSignin) {
      onNext(NOTHING_WRITTEN);
      return;
    }

    const trimmedUsername = username.trim();
    if (!trimmedUsername) {
      setError("Username is required.");
      return;
    }
    if (password.length < minPasswordLength) {
      setError(`Password must be at least ${minPasswordLength} characters.`);
      return;
    }

    enableSignin.mutate(
      {
        username: trimmedUsername,
        password,
      },
      {
        onSuccess: () => {
          onWritten?.();
          onNext();
        },
        onError: (err) => {
          setError(
            getUsersErrorMessage(
              err,
              "Could not configure administrator sign-in.",
            ),
          );
        },
      },
    );
  };

  return (
    <StepLayout
      title="Your admin account"
      layout="stacked"
      description="Protect Bazarr+ with an administrator account before sharing it on your network. You can add users and custom roles later under Settings > Users."
      actions={
        <Group justify="space-between">
          <Group gap="sm">
            {onBack && (
              <Button variant="default" onClick={onBack}>
                Back
              </Button>
            )}
          </Group>
          <Button
            onClick={() => handleContinue()}
            loading={enableSignin.isPending}
          >
            Continue
          </Button>
        </Group>
      }
    >
      {alreadyEnabled ? (
        <Alert color="green" title="Sign-in is already enabled">
          <Text size="sm">
            You are signed in as{" "}
            <strong>{session?.user.username ?? "admin"}</strong>. You can manage
            users and roles anytime under Settings &gt; Users.
          </Text>
        </Alert>
      ) : (
        <form onSubmit={handleContinue}>
          <Stack gap="md">
            {error && (
              <Alert color="red" title="Could not save admin account">
                {error}
              </Alert>
            )}

            <Checkbox
              label="Require sign-in (recommended)"
              description="Turns on form sign-in immediately without interrupting setup."
              checked={requireSignin}
              onChange={(event) => {
                setRequireSignin(event.currentTarget.checked);
                setError(null);
              }}
            />

            {requireSignin ? (
              <>
                <TextInput
                  label="Username"
                  value={username}
                  onChange={(event) => setUsername(event.currentTarget.value)}
                  autoComplete="username"
                  required
                />
                <PasswordInput
                  label="Password"
                  description={`At least ${minPasswordLength} characters.`}
                  value={password}
                  onChange={(event) => setPassword(event.currentTarget.value)}
                  autoComplete="new-password"
                  required
                />
              </>
            ) : (
              <Text size="sm" c="dimmed">
                Sign-in will stay off so anyone who can reach Bazarr+ on this
                network has full access. You can turn sign-in on later from
                Settings &gt; Users.
              </Text>
            )}
          </Stack>
        </form>
      )}
    </StepLayout>
  );
};

export default AdminAccountStep;

import {
  FormEvent,
  FunctionComponent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  Button,
  Divider,
  Group,
  PasswordInput,
  Stack,
  Text,
} from "@mantine/core";
import { faKey } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { usePermissions, useSession, useSystemSettings } from "@/apis/hooks";
import api from "@/apis/raw";
import { useModals, withModal } from "@/modules/modals";
import {
  markPasswordConfirmed,
  passwordConfirmWindowLive,
} from "@/modules/passwordConfirm";
import {
  isWebAuthnAvailable,
  parseRequestOptions,
  serializeCredential,
} from "@/utilities/passkeys";

export interface PasswordConfirmViewProps {
  /** The gated action, named so the prompt says what the confirmation unlocks. */
  action: string;
  /** Invoked once the server accepted the confirmation. */
  onConfirmed: () => void;
  /** Shown in the error slot on open, when the settings read never answered. */
  initialError?: string;
}

export const PasswordConfirmView: FunctionComponent<
  PasswordConfirmViewProps
> = ({ action, onConfirmed, initialError }) => {
  const { closeSelf } = useModals();
  const { data: session } = useSession();
  const { data: settings } = useSystemSettings();
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | undefined>(initialError);
  const [submitting, setSubmitting] = useState(false);
  const [passkeyOptions, setPasskeyOptions] = useState<Record<
    string,
    unknown
  > | null>(null);
  const [passkeySubmitting, setPasskeySubmitting] = useState(false);

  useEffect(() => {
    if (!isWebAuthnAvailable()) {
      return;
    }
    let cancelled = false;
    void api.passkeys
      .beginReauth()
      .then((opts) => {
        if (
          !cancelled &&
          Array.isArray(opts.allowCredentials) &&
          opts.allowCredentials.length > 0
        ) {
          setPasskeyOptions(opts);
        }
      })
      .catch(() => {
        // User has no passkeys or passkey reauth is unavailable; password stays active.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const confirmWithPasskey = async () => {
    if (passkeySubmitting || !passkeyOptions) return;
    setPasskeySubmitting(true);
    setError(undefined);
    try {
      const publicKey = parseRequestOptions(passkeyOptions);
      const credential = await navigator.credentials.get({ publicKey });
      const payload = serializeCredential(credential);
      await api.passkeys.confirmWithPasskey(payload);
      markPasswordConfirmed();
      onConfirmed();
      closeSelf();
    } catch (err) {
      const name = (err as { name?: string })?.name;
      if (name === "NotAllowedError") {
        setError("Passkey confirmation was cancelled.");
      } else {
        setError(
          "Passkey confirmation failed. Try again or use your password.",
        );
      }
      // Refresh options so a retry uses a fresh single-use server challenge.
      try {
        const refreshed = await api.passkeys.beginReauth();
        setPasskeyOptions(refreshed);
      } catch {
        setPasskeyOptions(null);
      }
    } finally {
      setPasskeySubmitting(false);
    }
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submitting) return;
    // A wrong confirmation counts toward the login throttle, so an empty
    // submit is answered here instead of spending one of those attempts.
    if (password === "") {
      setError("Enter your password.");
      return;
    }
    setSubmitting(true);
    setError(undefined);
    try {
      await api.system.confirmPassword(
        session?.user?.username ?? settings?.auth?.username ?? "",
        password,
      );
      markPasswordConfirmed();
      onConfirmed();
      closeSelf();
    } catch (error) {
      const status = (error as { response?: { status?: number } })?.response
        ?.status;
      if (status === 403) {
        setError("The password is not correct.");
      } else if (status === 429) {
        setError("Too many attempts. Wait five minutes and try again.");
      }
      // Any other failure was already reported by the shared client.
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <form noValidate onSubmit={submit}>
      <Stack gap="sm">
        <Text size="sm" c="var(--bz-text-secondary)">
          Confirm your password to {action}. The confirmation is remembered for
          ten minutes.
        </Text>
        <PasswordInput
          name="password"
          label="Password"
          placeholder="Your password"
          autoComplete="current-password"
          enterKeyHint="done"
          required
          withAsterisk={false}
          value={password}
          onChange={(event) => setPassword(event.currentTarget.value)}
          error={error}
          data-autofocus
        />
        <Group justify="flex-end" gap="xs" mt="xs">
          <Button variant="default" onClick={closeSelf}>
            Cancel
          </Button>
          <Button type="submit" loading={submitting}>
            Confirm
          </Button>
        </Group>
        {passkeyOptions && (
          <>
            <Divider label="or" labelPosition="center" />
            <Button
              variant="light"
              fullWidth
              leftSection={<FontAwesomeIcon icon={faKey} />}
              loading={passkeySubmitting}
              onClick={() => void confirmWithPasskey()}
            >
              Confirm with passkey
            </Button>
          </>
        )}
      </Stack>
    </form>
  );
};

export const PasswordConfirmModal = withModal(
  PasswordConfirmView,
  "password-confirm",
  {
    title: "Confirm your password",
  },
);

/**
 * Run one action the backend gates behind a password confirmation.
 *
 * With no login mode configured there is no password to confirm, and a
 * confirmation inside its ten-minute window is remembered, so the prompt
 * appears only when the server would refuse the action without it.
 */
export function useGatedAction() {
  const modals = useModals();
  const { can } = usePermissions();
  const sessionQuery = useSession();
  const settingsQuery = useSystemSettings();

  // Latest-value refs keep the returned callback identity-stable. The
  // unsaved-changes prompt depends on the save path, so an unstable callback
  // would churn that prompt's effect on every render while it is open.
  const latest = useRef({
    modals,
    isAdmin: can("admin"),
    sessionQuery,
    query: settingsQuery,
  });
  latest.current = {
    modals,
    isAdmin: can("admin"),
    sessionQuery,
    query: settingsQuery,
  };

  return useCallback(
    async (
      run: () => void | Promise<void>,
      action: string,
    ): Promise<boolean> => {
      const {
        modals: modalManager,
        isAdmin,
        sessionQuery: sessQuery,
        query,
      } = latest.current;
      let authType: string | null | undefined;
      if (!isAdmin) {
        authType = sessQuery.data?.auth?.type;
        if (sessQuery.data === undefined) {
          const settled = await sessQuery.refetch();
          if (settled.data === undefined) {
            await new Promise<void>((resolve) => {
              modalManager.openContextModal(
                PasswordConfirmModal,
                {
                  action,
                  initialError:
                    "Bazarr+ could not read your session, so it cannot tell whether a password is needed. Try again.",
                  onConfirmed: () => resolve(),
                },
                { onClose: () => resolve() },
              );
            });
            return false;
          }
          authType = settled.data?.auth?.type;
        }
      } else {
        authType = query.data?.auth?.type ?? sessQuery.data?.auth?.type;
        if (query.data === undefined) {
          // Nothing has answered about the settings yet, and an unanswered read
          // is not a no-login answer: the setup wizard sits outside the app's
          // settings-loading guard, so the catalog can be ready while the
          // settings are still loading, and a batch that ran here would submit
          // without the prompt and land on a 403. Waiting for the read settles
          // that order, and refetch also retries one that failed.
          const settled = await query.refetch();
          if (settled.data === undefined) {
            // A second unanswered read means the gate cannot decide, and the
            // action stays blocked: running it anyway would let the wizard
            // submit the install and meet its 403 with no prompt on the way.
            // The modal carries the failure in its error slot instead, and
            // invoking the gated action again repeats the read, so the error
            // stays retryable until the auth mode is known.
            await new Promise<void>((resolve) => {
              modalManager.openContextModal(
                PasswordConfirmModal,
                {
                  action,
                  initialError:
                    "Bazarr+ could not read its settings, so it cannot tell whether a password is needed. Try again.",
                  onConfirmed: () => resolve(),
                },
                { onClose: () => resolve() },
              );
            });
            return false;
          }
          authType = settled.data?.auth?.type ?? sessQuery.data?.auth?.type;
        }
      }
      if (authType !== "form" && authType !== "basic") {
        await run();
        return true;
      }
      if (passwordConfirmWindowLive()) {
        await run();
        return true;
      }
      const confirmed = await new Promise<boolean>((resolve) => {
        modalManager.openContextModal(
          PasswordConfirmModal,
          { action, onConfirmed: () => resolve(true) },
          { onClose: () => resolve(false) },
        );
      });
      if (confirmed) {
        await run();
      }
      return confirmed;
    },
    // Empty on purpose: the latest-value refs above carry the values, and the
    // callback's identity must never change across renders.
    [],
  );
}

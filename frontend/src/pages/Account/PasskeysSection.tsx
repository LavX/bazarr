import {
  FormEvent,
  FunctionComponent,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  ActionIcon,
  Alert,
  Badge,
  Button,
  Group,
  Modal,
  Stack,
  Table,
  Text,
  TextInput,
  Title,
} from "@mantine/core";
import {
  faKey,
  faPen,
  faPlus,
  faTrash,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useQueryClient } from "@tanstack/react-query";
import {
  getUsersErrorMessage,
  PASSKEYS_QUERY_KEY,
  useDeletePasskey,
  usePasskeys,
  useRenamePasskey,
} from "@/apis/hooks";
import api from "@/apis/raw";
import type { PasskeyItem } from "@/apis/raw/passkeys";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import { passwordConfirmWindowLive } from "@/modules/passwordConfirm";
import {
  aaguidProviderName,
  getPasskeyCapabilities,
  isWebAuthnAvailable,
  parseCreationOptions,
  type PasskeyCapabilities,
  serializeCredential,
  signalAllAcceptedCredentials,
  signalCurrentUserDetails,
} from "@/utilities/passkeys";

export interface PasskeysSectionProps {
  authType: "form" | "basic" | null;
  username: string;
}

function formatDate(iso: string | null): string {
  if (!iso) return "Never";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toLocaleDateString();
}

const PasskeysSection: FunctionComponent<PasskeysSectionProps> = ({
  authType,
  username,
}) => {
  const queryClient = useQueryClient();
  const runGated = useGatedAction();
  const [caps, setCaps] = useState<PasskeyCapabilities>({
    supported: false,
    conditionalMediation: false,
    conditionalCreate: false,
  });
  const [error, setError] = useState<string | null>(null);
  const [registering, setRegistering] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [newNickname, setNewNickname] = useState("");
  const [renaming, setRenaming] = useState<PasskeyItem | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [confirmDelete, setConfirmDelete] = useState<PasskeyItem | null>(null);
  const conditionalCreateAttempted = useRef(false);
  const conditionalCreateAbortRef = useRef<AbortController | null>(null);

  const webAuthnReady = isWebAuthnAvailable();
  const canManagePasskeys = authType === "form" && webAuthnReady;

  const passkeysQuery = usePasskeys(canManagePasskeys);
  const renamePasskey = useRenamePasskey();
  const deletePasskey = useDeletePasskey();

  useEffect(() => {
    let cancelled = false;
    void getPasskeyCapabilities().then((next) => {
      if (!cancelled) {
        setCaps(next);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const credentials = passkeysQuery.data?.credentials ?? [];
  const rpId = passkeysQuery.data?.rp_id ?? "";
  const passkeyUserId = passkeysQuery.data?.passkey_user_id ?? "";

  // Optional conditional passkey creation after password login when supported,
  // the user's step-up confirmation window is live, and no passkey exists yet.
  useEffect(() => {
    if (
      !canManagePasskeys ||
      !caps.conditionalCreate ||
      !passkeysQuery.isSuccess ||
      credentials.length > 0 ||
      conditionalCreateAttempted.current ||
      !passwordConfirmWindowLive()
    ) {
      return;
    }
    conditionalCreateAttempted.current = true;
    let cancelled = false;
    const controller = new AbortController();
    conditionalCreateAbortRef.current = controller;

    void (async () => {
      try {
        const optionsJson = await api.passkeys.beginRegistration();
        if (cancelled || controller.signal.aborted) return;
        const publicKey = parseCreationOptions(optionsJson);
        const created = await navigator.credentials.create({
          publicKey,
          mediation: "conditional",
          signal: controller.signal,
        } as CredentialCreationOptions);
        if (cancelled || !created) return;
        const payload = serializeCredential(created);
        await api.passkeys.finishRegistration(payload, "Automatic passkey");
        await queryClient.invalidateQueries({ queryKey: PASSKEYS_QUERY_KEY });
      } catch {
        // Conditional create is best-effort and stays silent if aborted or declined.
      }
    })();

    return () => {
      cancelled = true;
      controller.abort();
      if (conditionalCreateAbortRef.current === controller) {
        conditionalCreateAbortRef.current = null;
      }
    };
  }, [
    canManagePasskeys,
    caps.conditionalCreate,
    passkeysQuery.isSuccess,
    credentials.length,
    queryClient,
  ]);

  const syncSignals = async (
    nextCredIds: string[],
    overrideRpId?: string,
    overrideUserId?: string,
  ) => {
    const targetRp = overrideRpId || rpId;
    const targetUser = overrideUserId || passkeyUserId;
    if (!targetRp || !targetUser) return;
    await signalAllAcceptedCredentials(targetRp, targetUser, nextCredIds);
    await signalCurrentUserDetails(targetRp, targetUser, username, username);
  };

  const handleRegister = async (event: FormEvent) => {
    event.preventDefault();
    if (registering) return;
    setError(null);
    conditionalCreateAbortRef.current?.abort();
    setRegistering(true);
    try {
      const optionsJson = await api.passkeys.beginRegistration();
      const publicKey = parseCreationOptions(optionsJson);
      const created = await navigator.credentials.create({ publicKey });
      const payload = serializeCredential(created);
      await api.passkeys.finishRegistration(payload, newNickname.trim());
      setAddOpen(false);
      setNewNickname("");
      await queryClient.invalidateQueries({ queryKey: PASSKEYS_QUERY_KEY });
      const updated = await queryClient.fetchQuery({
        queryKey: PASSKEYS_QUERY_KEY,
        queryFn: () => api.passkeys.list(),
        staleTime: 0,
      });
      await syncSignals(
        updated.credentials.map((c) => c.id),
        updated.rp_id,
        updated.passkey_user_id,
      );
    } catch (err) {
      const name = (err as { name?: string })?.name;
      if (name === "NotAllowedError") {
        setError("Passkey registration was cancelled or timed out.");
      } else {
        setError(getUsersErrorMessage(err, "Could not register passkey."));
      }
    } finally {
      setRegistering(false);
    }
  };

  const handleRenameSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (!renaming) return;
    const trimmed = renameValue.trim();
    if (!trimmed) return;
    renamePasskey.mutate(
      { id: renaming.id, nickname: trimmed },
      {
        onSuccess: () => {
          setRenaming(null);
          setRenameValue("");
        },
        onError: (err) =>
          setError(getUsersErrorMessage(err, "Could not rename passkey.")),
      },
    );
  };

  const handleDeleteConfirm = () => {
    if (!confirmDelete) return;
    const removedId = confirmDelete.id;
    deletePasskey.mutate(removedId, {
      onSuccess: () => {
        setConfirmDelete(null);
        const remaining = credentials
          .filter((c) => c.id !== removedId)
          .map((c) => c.id);
        void syncSignals(remaining);
      },
      onError: (err) => {
        setConfirmDelete(null);
        setError(getUsersErrorMessage(err, "Could not remove passkey."));
      },
    });
  };

  return (
    <Stack gap="sm">
      <Group justify="space-between" align="center">
        <Title order={4}>Passkeys</Title>
        {canManagePasskeys && caps.supported && (
          <Button
            size="xs"
            leftSection={<FontAwesomeIcon icon={faPlus} />}
            onClick={() => {
              conditionalCreateAbortRef.current?.abort();
              void runGated(() => {
                setError(null);
                setNewNickname("");
                setAddOpen(true);
              }, "register a passkey");
            }}
          >
            Add passkey
          </Button>
        )}
      </Group>

      {authType !== "form" ? (
        <Text size="sm" c="dimmed">
          Passkeys require form sign-in to be enabled.
        </Text>
      ) : !webAuthnReady ? (
        <Text size="sm" c="dimmed">
          Passkeys require a secure context (HTTPS or localhost). Password
          sign-in remains available on plain HTTP connections.
        </Text>
      ) : (
        <>
          <Text size="sm" c="dimmed">
            Sign in and confirm sensitive actions with a hardware security key
            or device passkey.
          </Text>
          {error && <Alert color="red">{error}</Alert>}

          {credentials.length === 0 ? (
            <Text size="sm" c="dimmed">
              No passkeys registered for this account yet.
            </Text>
          ) : (
            <Table highlightOnHover>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>Passkey</Table.Th>
                  <Table.Th>Provider</Table.Th>
                  <Table.Th>Added</Table.Th>
                  <Table.Th>Last used</Table.Th>
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {credentials.map((item) => {
                  const provider = aaguidProviderName(item.aaguid);
                  return (
                    <Table.Tr key={item.id}>
                      <Table.Td>
                        <Group gap="xs" wrap="nowrap">
                          <FontAwesomeIcon icon={faKey} />
                          <Text size="sm" fw={500}>
                            {item.nickname || "Passkey"}
                          </Text>
                          {item.backed_up && (
                            <Badge size="xs" variant="light" color="blue">
                              Synced
                            </Badge>
                          )}
                        </Group>
                      </Table.Td>
                      <Table.Td>
                        <Text size="xs" c="dimmed">
                          {provider ?? "Security key"}
                        </Text>
                      </Table.Td>
                      <Table.Td>
                        <Text size="xs" c="dimmed">
                          {formatDate(item.registered_at)}
                        </Text>
                      </Table.Td>
                      <Table.Td>
                        <Text size="xs" c="dimmed">
                          {formatDate(item.last_used_at)}
                        </Text>
                      </Table.Td>
                      <Table.Td>
                        <Group gap="xs" justify="flex-end" wrap="nowrap">
                          <ActionIcon
                            variant="subtle"
                            aria-label={`Rename ${item.nickname || "Passkey"}`}
                            onClick={() => {
                              setRenaming(item);
                              setRenameValue(item.nickname || "");
                            }}
                          >
                            <FontAwesomeIcon icon={faPen} />
                          </ActionIcon>
                          <ActionIcon
                            variant="subtle"
                            color="red"
                            aria-label={`Delete ${item.nickname || "Passkey"}`}
                            onClick={() => setConfirmDelete(item)}
                          >
                            <FontAwesomeIcon icon={faTrash} />
                          </ActionIcon>
                        </Group>
                      </Table.Td>
                    </Table.Tr>
                  );
                })}
              </Table.Tbody>
            </Table>
          )}
        </>
      )}

      <Modal
        opened={addOpen}
        onClose={() => setAddOpen(false)}
        title="Register a passkey"
        centered
      >
        <form onSubmit={(e) => void handleRegister(e)}>
          <Stack gap="sm">
            <Text size="sm" c="dimmed">
              Give this passkey a recognizable name before confirming on your
              device or security key.
            </Text>
            <TextInput
              label="Nickname"
              placeholder="MacBook Touch ID or YubiKey"
              value={newNickname}
              onChange={(e) => setNewNickname(e.currentTarget.value)}
              data-autofocus
            />
            <Group justify="flex-end">
              <Button variant="default" onClick={() => setAddOpen(false)}>
                Cancel
              </Button>
              <Button type="submit" loading={registering}>
                Continue
              </Button>
            </Group>
          </Stack>
        </form>
      </Modal>

      <Modal
        opened={renaming !== null}
        onClose={() => setRenaming(null)}
        title="Rename passkey"
        centered
      >
        <form onSubmit={handleRenameSubmit}>
          <Stack gap="sm">
            <TextInput
              label="Nickname"
              value={renameValue}
              onChange={(e) => setRenameValue(e.currentTarget.value)}
              required
              data-autofocus
            />
            <Group justify="flex-end">
              <Button variant="default" onClick={() => setRenaming(null)}>
                Cancel
              </Button>
              <Button type="submit" loading={renamePasskey.isPending}>
                Save
              </Button>
            </Group>
          </Stack>
        </form>
      </Modal>

      <Modal
        opened={confirmDelete !== null}
        onClose={() => setConfirmDelete(null)}
        title="Remove passkey?"
        centered
      >
        <Stack gap="sm">
          <Text size="sm">
            Remove <strong>{confirmDelete?.nickname || "Passkey"}</strong> from
            this account? You will no longer be able to sign in with it here.
          </Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirmDelete(null)}>
              Cancel
            </Button>
            <Button
              color="red"
              loading={deletePasskey.isPending}
              onClick={handleDeleteConfirm}
            >
              Remove passkey
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
};

export default PasskeysSection;

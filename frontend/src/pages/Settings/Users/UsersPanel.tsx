import { FormEvent, FunctionComponent, useState } from "react";
import {
  ActionIcon,
  Alert,
  Badge,
  Button,
  Code,
  Group,
  Menu,
  Modal,
  PasswordInput,
  Select,
  Stack,
  Switch,
  Table,
  Text,
  TextInput,
  Tooltip,
} from "@mantine/core";
import {
  faEllipsisVertical,
  faKey,
  faPen,
  faPlus,
  faRotate,
  faShieldHalved,
  faTrash,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  getUsersErrorMessage,
  useCreateUser,
  useDeleteUser,
  useEnableSignin,
  useRoles,
  useRotateUserKey,
  useSession,
  useUpdateUser,
  useUsers,
} from "@/apis/hooks";
import type { UserAccount } from "@/apis/raw/users";
import { QueryOverlay } from "@/components/async";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import TokenRevealModal from "@/components/modals/TokenRevealModal";
import UserEditorModal, { UserEditorValues } from "./UserEditorModal";

const RECENT_KEY_USE_MS = 24 * 60 * 60 * 1000;

function wasUsedRecently(iso: string | null): boolean {
  if (!iso) return false;
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return false;
  return Date.now() - ts < RECENT_KEY_USE_MS;
}

function formatTimestamp(iso: string | null): string {
  if (!iso) return "Never";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString();
}

export interface UsersPanelProps {
  onReload?: () => void;
}

const UsersPanel: FunctionComponent<UsersPanelProps> = ({
  onReload = () => window.location.reload(),
}) => {
  const { data: session } = useSession();
  const runGated = useGatedAction();
  const usersQuery = useUsers();
  const rolesQuery = useRoles();
  const createUser = useCreateUser();
  const updateUser = useUpdateUser();
  const deleteUser = useDeleteUser();
  const rotateKey = useRotateUserKey();
  const enableSignin = useEnableSignin();

  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState<UserAccount | null>(null);
  const [editorError, setEditorError] = useState<string | null>(null);
  const [revealToken, setRevealToken] = useState<string | null>(null);
  const [reloadAfterReveal, setReloadAfterReveal] = useState(false);
  const [confirmRotate, setConfirmRotate] = useState<UserAccount | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<UserAccount | null>(null);

  const [signinModalOpen, setSigninModalOpen] = useState(false);
  const [adminUsername, setAdminUsername] = useState(
    session?.user.username ?? "admin",
  );
  const [adminPassword, setAdminPassword] = useState("");
  const [signinError, setSigninError] = useState<string | null>(null);

  const users = usersQuery.data ?? [];
  const roles = rolesQuery.data?.data ?? [];
  const currentUserId = session?.user.id ?? 0;
  const minPasswordLength = session?.auth.password_min_length ?? 8;
  const noLoginMode = session?.auth.type === null;

  const enabledAdminCount = users.filter(
    (u) => u.enabled && u.permissions.includes("admin"),
  ).length;

  const isLastActiveAdmin = (u: UserAccount) =>
    u.enabled && u.permissions.includes("admin") && enabledAdminCount <= 1;

  const deleteBlockReason = (u: UserAccount): string | null => {
    if (u.id === currentUserId) {
      return "You cannot delete the account you are currently signed in with.";
    }
    if (u.is_bootstrap) {
      return "The bootstrap administrator account cannot be deleted.";
    }
    if (isLastActiveAdmin(u)) {
      return "At least one enabled administrator account must remain.";
    }
    return null;
  };

  const lockRoleOrEnabled = (u: UserAccount): boolean =>
    u.is_bootstrap || isLastActiveAdmin(u) || u.id === currentUserId;

  const openCreate = () => {
    setEditing(null);
    setEditorError(null);
    setEditorOpen(true);
  };

  const openEdit = (user: UserAccount) => {
    setEditing(user);
    setEditorError(null);
    setEditorOpen(true);
  };

  const handleEditorSubmit = (values: UserEditorValues) => {
    setEditorError(null);
    if (editing) {
      const targetUser = editing;
      const runUpdate = () => {
        updateUser.mutate(
          {
            id: targetUser.id,
            body: {
              ...(lockRoleOrEnabled(targetUser)
                ? {}
                : { role_id: values.roleId, enabled: values.enabled }),
              ...(values.password ? { password: values.password } : {}),
            },
          },
          {
            onSuccess: () => setEditorOpen(false),
            onError: (err) =>
              setEditorError(
                getUsersErrorMessage(err, "Could not update user"),
              ),
          },
        );
      };
      if (values.password) {
        void runGated(
          runUpdate,
          `reset the password for ${targetUser.username}`,
        );
      } else {
        runUpdate();
      }
    } else {
      createUser.mutate(
        {
          username: values.username,
          role_id: values.roleId,
          enabled: values.enabled,
          ...(values.password ? { password: values.password } : {}),
        },
        {
          onSuccess: (created) => {
            setEditorOpen(false);
            setReloadAfterReveal(false);
            setRevealToken(created.api_key ?? null);
          },
          onError: (err) =>
            setEditorError(getUsersErrorMessage(err, "Could not create user")),
        },
      );
    }
  };

  const handleEnableSignin = (event: FormEvent) => {
    event.preventDefault();
    setSigninError(null);
    if (adminPassword.length < minPasswordLength) {
      setSigninError(
        `Password must be at least ${minPasswordLength} characters.`,
      );
      return;
    }
    enableSignin.mutate(
      {
        username: adminUsername.trim() || undefined,
        password: adminPassword,
      },
      {
        onSuccess: () => {
          setSigninModalOpen(false);
          setAdminPassword("");
          onReload();
        },
        onError: (err) => {
          setSigninError(
            getUsersErrorMessage(err, "Could not turn on sign-in"),
          );
        },
      },
    );
  };

  const roleOptions = roles.map((r) => ({
    value: String(r.id),
    label: r.name,
  }));

  return (
    <QueryOverlay result={usersQuery}>
      <Stack gap="md">
        {noLoginMode && (
          <Alert
            color="yellow"
            icon={<FontAwesomeIcon icon={faShieldHalved} />}
            title="Sign-in is currently off"
          >
            <Stack gap="xs">
              <Text size="sm">
                Adding additional users requires sign-in so each person gets
                their own role and API key. Turning on form sign-in sets your
                administrator password and applies immediately without a
                restart.
              </Text>
              <Group>
                <Button
                  size="xs"
                  onClick={() => {
                    setSigninError(null);
                    setAdminPassword("");
                    setSigninModalOpen(true);
                  }}
                >
                  Turn on sign-in
                </Button>
              </Group>
            </Stack>
          </Alert>
        )}

        <Group justify="space-between" align="center">
          <Text size="sm" c="dimmed">
            Each user account has a role and its own API key. Passwords are
            optional for automation-only keys.
          </Text>
          <Button
            leftSection={<FontAwesomeIcon icon={faPlus} />}
            onClick={openCreate}
            disabled={noLoginMode || roles.length === 0}
          >
            Add user
          </Button>
        </Group>

        <Table highlightOnHover>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>User</Table.Th>
              <Table.Th>Role</Table.Th>
              <Table.Th>Enabled</Table.Th>
              <Table.Th>API Key</Table.Th>
              <Table.Th>Last sign-in</Table.Th>
              <Table.Th>Last key use</Table.Th>
              <Table.Th />
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {users.map((user) => {
              const locked = lockRoleOrEnabled(user);
              const blockDelete = deleteBlockReason(user);
              return (
                <Table.Tr key={user.id}>
                  <Table.Td>
                    <Group gap="xs" wrap="nowrap">
                      <Text fw={500} size="sm">
                        {user.username}
                      </Text>
                      {user.id === currentUserId && (
                        <Badge size="xs" variant="light" color="blue">
                          You
                        </Badge>
                      )}
                      {user.is_bootstrap && (
                        <Badge size="xs" variant="light" color="yellow">
                          Bootstrap
                        </Badge>
                      )}
                    </Group>
                  </Table.Td>
                  <Table.Td>
                    <Select
                      aria-label={`Role for ${user.username}`}
                      size="xs"
                      w={180}
                      data={roleOptions}
                      value={String(user.role_id)}
                      disabled={locked || updateUser.isPending}
                      allowDeselect={false}
                      onChange={(value) => {
                        if (!value || Number(value) === user.role_id) return;
                        updateUser.mutate({
                          id: user.id,
                          body: { role_id: Number(value) },
                        });
                      }}
                    />
                  </Table.Td>
                  <Table.Td>
                    <Switch
                      aria-label={`Enable ${user.username}`}
                      checked={user.enabled}
                      disabled={locked || updateUser.isPending}
                      onChange={(e) =>
                        updateUser.mutate({
                          id: user.id,
                          body: { enabled: e.currentTarget.checked },
                        })
                      }
                    />
                  </Table.Td>
                  <Table.Td>
                    {user.needs_key_rotation || !user.api_key_prefix ? (
                      <Badge size="xs" color="yellow" variant="light">
                        Needs rotation
                      </Badge>
                    ) : (
                      <Code>{`${user.api_key_prefix}...`}</Code>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs" c="dimmed">
                      {formatTimestamp(user.last_login_at)}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs" c="dimmed">
                      {formatTimestamp(user.last_used_at)}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    <Menu position="bottom-end" withinPortal>
                      <Menu.Target>
                        <ActionIcon
                          variant="subtle"
                          aria-label={`Actions for ${user.username}`}
                        >
                          <FontAwesomeIcon icon={faEllipsisVertical} />
                        </ActionIcon>
                      </Menu.Target>
                      <Menu.Dropdown>
                        <Menu.Item
                          leftSection={<FontAwesomeIcon icon={faPen} />}
                          onClick={() => openEdit(user)}
                        >
                          Edit / Reset password
                        </Menu.Item>
                        <Menu.Item
                          leftSection={<FontAwesomeIcon icon={faRotate} />}
                          onClick={() => setConfirmRotate(user)}
                        >
                          Rotate API key
                        </Menu.Item>
                        <Menu.Divider />
                        <Tooltip
                          label={blockDelete ?? ""}
                          disabled={!blockDelete}
                          multiline
                          w={220}
                        >
                          <div>
                            <Menu.Item
                              color="red"
                              disabled={blockDelete !== null}
                              leftSection={<FontAwesomeIcon icon={faTrash} />}
                              onClick={() => setConfirmDelete(user)}
                            >
                              Delete user
                            </Menu.Item>
                          </div>
                        </Tooltip>
                      </Menu.Dropdown>
                    </Menu>
                  </Table.Td>
                </Table.Tr>
              );
            })}
          </Table.Tbody>
        </Table>
      </Stack>

      <UserEditorModal
        opened={editorOpen}
        onClose={() => setEditorOpen(false)}
        user={editing}
        roles={roles}
        minPasswordLength={minPasswordLength}
        submitting={createUser.isPending || updateUser.isPending}
        error={editorError}
        lockRoleOrEnabled={editing ? lockRoleOrEnabled(editing) : false}
        onSubmit={handleEditorSubmit}
      />

      <Modal
        opened={confirmRotate !== null}
        onClose={() => setConfirmRotate(null)}
        title={
          confirmRotate
            ? `Rotate API key for ${confirmRotate.username}`
            : "Rotate API key"
        }
        centered
      >
        <Stack gap="sm">
          {confirmRotate && wasUsedRecently(confirmRotate.last_used_at) && (
            <Alert color="yellow" icon={<FontAwesomeIcon icon={faKey} />}>
              This API key was used within the last 24 hours. Any webhook,
              script, or integration still sending the old key will stop working
              immediately until updated.
            </Alert>
          )}
          <Text size="sm">
            Rotating invalidates the current API key and active stream tokens
            for {confirmRotate?.username}. The new key is shown once.
          </Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirmRotate(null)}>
              Cancel
            </Button>
            <Button
              color="yellow"
              loading={rotateKey.isPending}
              onClick={() => {
                if (!confirmRotate) return;
                const isSelf = confirmRotate.id === currentUserId;
                rotateKey.mutate(confirmRotate.id, {
                  onSuccess: (res) => {
                    setConfirmRotate(null);
                    setReloadAfterReveal(isSelf);
                    setRevealToken(res.api_key ?? null);
                  },
                });
              }}
            >
              Rotate key
            </Button>
          </Group>
        </Stack>
      </Modal>

      <Modal
        opened={confirmDelete !== null}
        onClose={() => setConfirmDelete(null)}
        title={
          confirmDelete ? `Delete ${confirmDelete.username}?` : "Delete user"
        }
        centered
      >
        <Stack gap="sm">
          <Text size="sm">
            Deleting {confirmDelete?.username} immediately revokes their
            sessions and API key. This cannot be undone.
          </Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirmDelete(null)}>
              Cancel
            </Button>
            <Button
              color="red"
              loading={deleteUser.isPending}
              onClick={() => {
                if (!confirmDelete) return;
                deleteUser.mutate(confirmDelete.id, {
                  onSuccess: () => setConfirmDelete(null),
                });
              }}
            >
              Delete
            </Button>
          </Group>
        </Stack>
      </Modal>

      <Modal
        opened={signinModalOpen}
        onClose={() => setSigninModalOpen(false)}
        title="Turn on sign-in"
        centered
      >
        <form onSubmit={handleEnableSignin}>
          <Stack gap="sm">
            {signinError && <Alert color="red">{signinError}</Alert>}
            <Text size="sm" c="dimmed">
              Set the administrator username and password. Form sign-in turns on
              immediately without restarting Bazarr+.
            </Text>
            <TextInput
              label="Administrator username"
              value={adminUsername}
              onChange={(e) => setAdminUsername(e.currentTarget.value)}
              autoComplete="username"
            />
            <PasswordInput
              label="Administrator password"
              description={`Minimum ${minPasswordLength} characters.`}
              value={adminPassword}
              onChange={(e) => setAdminPassword(e.currentTarget.value)}
              required
              autoComplete="new-password"
            />
            <Group justify="flex-end" mt="xs">
              <Button
                variant="default"
                onClick={() => setSigninModalOpen(false)}
                disabled={enableSignin.isPending}
              >
                Cancel
              </Button>
              <Button type="submit" loading={enableSignin.isPending}>
                Enable sign-in
              </Button>
            </Group>
          </Stack>
        </form>
      </Modal>

      <TokenRevealModal
        token={revealToken}
        onClose={() => {
          const shouldReload = reloadAfterReveal;
          setRevealToken(null);
          setReloadAfterReveal(false);
          if (shouldReload) {
            onReload();
          }
        }}
        title="Copy user API key"
      />
    </QueryOverlay>
  );
};

export default UsersPanel;

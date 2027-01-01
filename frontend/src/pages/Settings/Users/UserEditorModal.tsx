import { FormEvent, FunctionComponent, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Group,
  Modal,
  PasswordInput,
  Select,
  Stack,
  Switch,
  Text,
  TextInput,
} from "@mantine/core";
import type { RoleItem, UserAccount } from "@/apis/raw/users";

export interface UserEditorValues {
  username: string;
  roleId: number;
  password: string;
  enabled: boolean;
}

interface UserEditorModalProps {
  opened: boolean;
  onClose: () => void;
  user: UserAccount | null;
  roles: RoleItem[];
  minPasswordLength: number;
  submitting: boolean;
  error: string | null;
  lockRoleOrEnabled?: boolean;
  onSubmit: (values: UserEditorValues) => void;
}

const UserEditorModal: FunctionComponent<UserEditorModalProps> = ({
  opened,
  onClose,
  user,
  roles,
  minPasswordLength,
  submitting,
  error,
  lockRoleOrEnabled = false,
  onSubmit,
}) => {
  const defaultRoleId =
    roles.find((r) => r.slug === "viewer")?.id ?? roles[0]?.id ?? 0;

  const [username, setUsername] = useState("");
  const [roleId, setRoleId] = useState<string>(String(defaultRoleId));
  const [password, setPassword] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    if (!opened) return;
    setLocalError(null);
    if (user) {
      setUsername(user.username);
      setRoleId(String(user.role_id));
      setPassword("");
      setEnabled(user.enabled);
    } else {
      setUsername("");
      setRoleId(String(defaultRoleId));
      setPassword("");
      setEnabled(true);
    }
  }, [opened, user, defaultRoleId]);

  const roleOptions = roles.map((r) => ({
    value: String(r.id),
    label: r.name,
  }));

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    setLocalError(null);
    const trimmedName = username.trim();
    if (!user && !trimmedName) {
      setLocalError("Enter a username.");
      return;
    }
    const parsedRole = Number(roleId);
    if (!Number.isInteger(parsedRole) || parsedRole <= 0) {
      setLocalError("Select a role.");
      return;
    }
    if (password.length > 0 && password.length < minPasswordLength) {
      setLocalError(
        `Password must be at least ${minPasswordLength} characters.`,
      );
      return;
    }
    onSubmit({
      username: trimmedName,
      roleId: parsedRole,
      password,
      enabled,
    });
  };

  return (
    <Modal
      opened={opened}
      onClose={onClose}
      title={user ? `Edit ${user.username}` : "Add user"}
      centered
    >
      <form onSubmit={handleSubmit}>
        <Stack gap="sm">
          {(localError || error) && (
            <Alert color="red">{localError ?? error}</Alert>
          )}
          {!user ? (
            <TextInput
              label="Username"
              placeholder="alex"
              value={username}
              onChange={(e) => setUsername(e.currentTarget.value)}
              required
              autoComplete="off"
            />
          ) : (
            <Text size="sm" c="dimmed">
              Username: {user.username}
            </Text>
          )}
          <Select
            label="Role"
            data={roleOptions}
            value={roleId}
            onChange={(value) => {
              if (value) setRoleId(value);
            }}
            disabled={lockRoleOrEnabled}
            allowDeselect={false}
          />
          <PasswordInput
            label={user ? "Reset password (optional)" : "Password (optional)"}
            description={
              user
                ? `Leave blank to keep the current password. Minimum ${minPasswordLength} characters.`
                : `Leave blank for an API-key-only account. Minimum ${minPasswordLength} characters.`
            }
            value={password}
            onChange={(e) => setPassword(e.currentTarget.value)}
            autoComplete="new-password"
          />
          <Switch
            label="Account enabled"
            checked={enabled}
            onChange={(e) => setEnabled(e.currentTarget.checked)}
            disabled={lockRoleOrEnabled}
          />
          <Group justify="flex-end" mt="xs">
            <Button variant="default" onClick={onClose} disabled={submitting}>
              Cancel
            </Button>
            <Button type="submit" loading={submitting}>
              {user ? "Save changes" : "Create user"}
            </Button>
          </Group>
        </Stack>
      </form>
    </Modal>
  );
};

export default UserEditorModal;

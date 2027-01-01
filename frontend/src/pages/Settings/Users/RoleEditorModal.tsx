import {
  FormEvent,
  FunctionComponent,
  useEffect,
  useMemo,
  useState,
} from "react";
import {
  Alert,
  Button,
  Checkbox,
  Group,
  Modal,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import type { RoleItem } from "@/apis/raw/users";
import {
  Permission,
  PERMISSION_DESCRIPTIONS,
  PERMISSION_IMPLIES,
  PERMISSIONS,
} from "@/types/session";

export interface RoleEditorValues {
  name: string;
  permissions: Permission[];
}

interface RoleEditorModalProps {
  opened: boolean;
  onClose: () => void;
  role: RoleItem | null;
  submitting: boolean;
  error: string | null;
  onSubmit: (values: RoleEditorValues) => void;
}

function impliedByMap(
  selected: readonly Permission[],
): Map<Permission, Permission> {
  const map = new Map<Permission, Permission>();
  for (const perm of selected) {
    for (const implied of PERMISSION_IMPLIES[perm] ?? []) {
      if (!map.has(implied)) {
        map.set(implied, perm);
      }
    }
  }
  return map;
}

function closePermissions(selected: readonly Permission[]): Permission[] {
  const closed = new Set<Permission>(selected);
  for (const perm of selected) {
    for (const implied of PERMISSION_IMPLIES[perm] ?? []) {
      closed.add(implied);
    }
  }
  return PERMISSIONS.filter((p) => closed.has(p));
}

const RoleEditorModal: FunctionComponent<RoleEditorModalProps> = ({
  opened,
  onClose,
  role,
  submitting,
  error,
  onSubmit,
}) => {
  const [name, setName] = useState("");
  const [selected, setSelected] = useState<Permission[]>(["discover.search"]);
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    if (!opened) return;
    setLocalError(null);
    if (role) {
      setName(role.name);
      // Strip permissions that are purely implied by another granted permission
      // so unticking a higher permission cleanly unchecks what it implied.
      const implied = impliedByMap(role.permissions);
      const explicit = role.permissions.filter((p) => !implied.has(p));
      setSelected(explicit.length > 0 ? explicit : [...role.permissions]);
    } else {
      setName("");
      setSelected(["discover.search"]);
    }
  }, [opened, role]);

  const impliedBy = useMemo(() => impliedByMap(selected), [selected]);
  const effectivePermissions = useMemo(
    () => closePermissions(selected),
    [selected],
  );

  const togglePermission = (perm: Permission, checked: boolean) => {
    if (checked) {
      setSelected((prev) => (prev.includes(perm) ? prev : [...prev, perm]));
    } else {
      setSelected((prev) => prev.filter((p) => p !== perm));
    }
  };

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    setLocalError(null);
    const trimmed = name.trim();
    if (!trimmed) {
      setLocalError("Enter a role name.");
      return;
    }
    if (effectivePermissions.length === 0) {
      setLocalError("Select at least one permission.");
      return;
    }
    onSubmit({ name: trimmed, permissions: effectivePermissions });
  };

  return (
    <Modal
      opened={opened}
      onClose={onClose}
      title={role ? `Edit role: ${role.name}` : "Add role"}
      size="lg"
      centered
    >
      <form onSubmit={handleSubmit}>
        <Stack gap="sm">
          {(localError || error) && (
            <Alert color="red">{localError ?? error}</Alert>
          )}
          <TextInput
            label="Role name"
            placeholder="Translator"
            value={name}
            onChange={(e) => setName(e.currentTarget.value)}
            required
          />
          <Stack gap="xs" mt="xs">
            <Text size="sm" fw={600}>
              Permissions
            </Text>
            {PERMISSIONS.map((perm) => {
              const parent = impliedBy.get(perm);
              const isImplied = parent !== undefined;
              const isChecked = isImplied || selected.includes(perm);
              return (
                <Checkbox
                  key={perm}
                  checked={isChecked}
                  disabled={isImplied}
                  onChange={(e) =>
                    togglePermission(perm, e.currentTarget.checked)
                  }
                  label={isImplied ? `${perm} (included by ${parent})` : perm}
                  description={PERMISSION_DESCRIPTIONS[perm]}
                />
              );
            })}
          </Stack>
          <Group justify="flex-end" mt="sm">
            <Button variant="default" onClick={onClose} disabled={submitting}>
              Cancel
            </Button>
            <Button type="submit" loading={submitting}>
              {role ? "Save role" : "Create role"}
            </Button>
          </Group>
        </Stack>
      </form>
    </Modal>
  );
};

export default RoleEditorModal;

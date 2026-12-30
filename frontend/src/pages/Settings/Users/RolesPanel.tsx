import { FunctionComponent, useState } from "react";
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
  Tooltip,
} from "@mantine/core";
import {
  faLock,
  faPen,
  faPlus,
  faTrash,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  getUsersErrorMessage,
  useCreateRole,
  useDeleteRole,
  useRoles,
  useUpdateRole,
} from "@/apis/hooks";
import type { RoleItem } from "@/apis/raw/users";
import { QueryOverlay } from "@/components/async";
import RoleEditorModal, { RoleEditorValues } from "./RoleEditorModal";

const RolesPanel: FunctionComponent = () => {
  const rolesQuery = useRoles();
  const createRole = useCreateRole();
  const updateRole = useUpdateRole();
  const deleteRole = useDeleteRole();

  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState<RoleItem | null>(null);
  const [editorError, setEditorError] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<RoleItem | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  const roles = rolesQuery.data?.data ?? [];

  const isLockedRole = (role: RoleItem) =>
    role.builtin && role.slug === "administrator";

  const openCreate = () => {
    setEditing(null);
    setEditorError(null);
    setEditorOpen(true);
  };

  const openEdit = (role: RoleItem) => {
    setEditing(role);
    setEditorError(null);
    setEditorOpen(true);
  };

  const handleSubmit = (values: RoleEditorValues) => {
    setEditorError(null);
    if (editing) {
      updateRole.mutate(
        { id: editing.id, body: values },
        {
          onSuccess: () => setEditorOpen(false),
          onError: (err) =>
            setEditorError(getUsersErrorMessage(err, "Could not update role")),
        },
      );
    } else {
      createRole.mutate(values, {
        onSuccess: () => setEditorOpen(false),
        onError: (err) =>
          setEditorError(getUsersErrorMessage(err, "Could not create role")),
      });
    }
  };

  return (
    <QueryOverlay result={rolesQuery}>
      <Stack gap="md">
        {deleteError && (
          <Alert
            color="red"
            withCloseButton
            onClose={() => setDeleteError(null)}
          >
            {deleteError}
          </Alert>
        )}

        <Group justify="space-between" align="center">
          <Text size="sm" c="dimmed">
            Roles group permissions assigned to users. The Administrator role is
            locked so the installation cannot lose full access.
          </Text>
          <Button
            leftSection={<FontAwesomeIcon icon={faPlus} />}
            onClick={openCreate}
          >
            Add role
          </Button>
        </Group>

        <Table highlightOnHover>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>Role</Table.Th>
              <Table.Th>Permissions</Table.Th>
              <Table.Th>Users</Table.Th>
              <Table.Th />
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {roles.map((role) => {
              const locked = isLockedRole(role);
              return (
                <Table.Tr key={role.id}>
                  <Table.Td>
                    <Group gap="xs" wrap="nowrap">
                      <Text fw={500} size="sm">
                        {role.name}
                      </Text>
                      {locked && (
                        <Badge
                          size="xs"
                          variant="light"
                          color="gray"
                          leftSection={<FontAwesomeIcon icon={faLock} />}
                        >
                          Locked
                        </Badge>
                      )}
                    </Group>
                  </Table.Td>
                  <Table.Td>
                    <Group gap={4} wrap="wrap">
                      {role.permissions.map((perm) => (
                        <Badge
                          key={perm}
                          size="xs"
                          variant="light"
                          color="yellow"
                        >
                          {perm}
                        </Badge>
                      ))}
                    </Group>
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm">{role.user_count}</Text>
                  </Table.Td>
                  <Table.Td>
                    <Group gap="xs" justify="flex-end" wrap="nowrap">
                      <Tooltip
                        label={
                          locked
                            ? "Administrator role cannot be edited"
                            : `Edit ${role.name}`
                        }
                      >
                        <ActionIcon
                          variant="subtle"
                          aria-label={`Edit role ${role.name}`}
                          disabled={locked}
                          onClick={() => openEdit(role)}
                        >
                          <FontAwesomeIcon icon={faPen} />
                        </ActionIcon>
                      </Tooltip>
                      <Tooltip
                        label={
                          locked
                            ? "Administrator role cannot be deleted"
                            : `Delete ${role.name}`
                        }
                      >
                        <ActionIcon
                          variant="subtle"
                          color="red"
                          aria-label={`Delete role ${role.name}`}
                          disabled={locked}
                          onClick={() => {
                            setDeleteError(null);
                            setConfirmDelete(role);
                          }}
                        >
                          <FontAwesomeIcon icon={faTrash} />
                        </ActionIcon>
                      </Tooltip>
                    </Group>
                  </Table.Td>
                </Table.Tr>
              );
            })}
          </Table.Tbody>
        </Table>
      </Stack>

      <RoleEditorModal
        opened={editorOpen}
        onClose={() => setEditorOpen(false)}
        role={editing}
        submitting={createRole.isPending || updateRole.isPending}
        error={editorError}
        onSubmit={handleSubmit}
      />

      <Modal
        opened={confirmDelete !== null}
        onClose={() => setConfirmDelete(null)}
        title={
          confirmDelete ? `Delete role ${confirmDelete.name}?` : "Delete role"
        }
        centered
      >
        <Stack gap="sm">
          <Text size="sm">
            Delete the {confirmDelete?.name} role? Roles currently assigned to
            users cannot be deleted until those users are reassigned.
          </Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirmDelete(null)}>
              Cancel
            </Button>
            <Button
              color="red"
              loading={deleteRole.isPending}
              onClick={() => {
                if (!confirmDelete) return;
                deleteRole.mutate(confirmDelete.id, {
                  onSuccess: () => setConfirmDelete(null),
                  onError: (err) => {
                    setConfirmDelete(null);
                    setDeleteError(
                      getUsersErrorMessage(err, "Could not delete role"),
                    );
                  },
                });
              }}
            >
              Delete
            </Button>
          </Group>
        </Stack>
      </Modal>
    </QueryOverlay>
  );
};

export default RolesPanel;

import { FunctionComponent, useState } from "react";
import {
  Alert,
  Badge,
  Button,
  Container,
  Group,
  Modal,
  Select,
  Stack,
  Table,
  Text,
  TextInput,
  Title,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { isAxiosError } from "axios";
import {
  useDeleteSubtitleTrash,
  usePermissions,
  usePurgeSubtitleTrash,
  useRestoreSubtitleTrash,
  useSubtitleTrash,
} from "@/apis/hooks";
import type { SubtitleTrashEntry } from "@/apis/raw/subtitles";

const MEDIA_TYPE_OPTIONS = [
  { value: "all", label: "All media" },
  { value: "series", label: "Episodes" },
  { value: "movie", label: "Movies" },
  { value: "sports", label: "Sports" },
];

const ACTION_TYPE_OPTIONS = [
  { value: "all", label: "All actions" },
  { value: "manual_delete", label: "Manual delete" },
  { value: "upgrade_replace", label: "Replaced by upgrade" },
  { value: "blacklist_delete", label: "Blacklist delete" },
  { value: "undo_replace", label: "Displaced by restore" },
  { value: "cleanup", label: "Cleanup" },
];

/* eslint-disable camelcase -- backend API action_type values */
const ACTION_LABELS: Record<string, string> = {
  manual_delete: "Manual delete",
  upgrade_replace: "Replaced by upgrade",
  blacklist_delete: "Blacklist delete",
  undo_replace: "Displaced by restore",
  cleanup: "Cleanup",
};
/* eslint-enable camelcase */

function formatBytes(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KiB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
}

function readTrashError(error: unknown): { code?: string; message: string } {
  if (isAxiosError(error)) {
    const data = error.response?.data as
      | { error?: string; message?: string }
      | undefined;
    return {
      code: data?.error,
      message: data?.message ?? error.message ?? "Operation failed.",
    };
  }
  return {
    message: error instanceof Error ? error.message : "Operation failed.",
  };
}

const SubtitleTrashView: FunctionComponent = () => {
  useDocumentTitle("Subtitle Trash - Bazarr+");
  const { can } = usePermissions();
  const canWrite = can("subtitles.write");

  const [mediaType, setMediaType] = useState("all");
  const [actionType, setActionType] = useState("all");
  const [search, setSearch] = useState("");
  const [feedback, setFeedback] = useState<{
    tone: "error" | "success";
    text: string;
  } | null>(null);
  const [overwriteTarget, setOverwriteTarget] =
    useState<SubtitleTrashEntry | null>(null);
  const [emptyOpen, setEmptyOpen] = useState(false);

  const trash = useSubtitleTrash({
    start: 0,
    length: 100,
    // eslint-disable-next-line camelcase -- API query parameter
    media_type: mediaType === "all" ? undefined : mediaType,
    // eslint-disable-next-line camelcase -- API query parameter
    action_type: actionType === "all" ? undefined : actionType,
    search: search.trim() || undefined,
  });
  const restoreMutation = useRestoreSubtitleTrash();
  const deleteMutation = useDeleteSubtitleTrash();
  const purgeMutation = usePurgeSubtitleTrash();

  const items = trash.data?.data ?? [];
  const total = trash.data?.total ?? 0;
  const totalSize = trash.data?.total_size_bytes ?? 0;
  const busy =
    restoreMutation.isPending ||
    deleteMutation.isPending ||
    purgeMutation.isPending;

  const handleRestore = async (
    entry: SubtitleTrashEntry,
    overwrite = false,
  ) => {
    setFeedback(null);
    try {
      const res = await restoreMutation.mutateAsync({
        trashId: entry.id,
        overwrite,
      });
      setOverwriteTarget(null);
      setFeedback({
        tone: "success",
        text: `Restored ${entry.filename || res.path}.`,
      });
    } catch (error) {
      const parsed = readTrashError(error);
      if (!overwrite && parsed.code === "target_exists") {
        setOverwriteTarget(entry);
        return;
      }
      setFeedback({ tone: "error", text: parsed.message });
    }
  };

  const handleDelete = async (entry: SubtitleTrashEntry) => {
    setFeedback(null);
    try {
      await deleteMutation.mutateAsync(entry.id);
      setFeedback({
        tone: "success",
        text: `Permanently deleted ${entry.filename || entry.original_path}.`,
      });
    } catch (error) {
      setFeedback({ tone: "error", text: readTrashError(error).message });
    }
  };

  const handleEmptyTrash = async () => {
    setFeedback(null);
    try {
      const res = await purgeMutation.mutateAsync("all");
      setEmptyOpen(false);
      setFeedback({
        tone: "success",
        text: `Emptied Trash (${res.purged} item${res.purged === 1 ? "" : "s"}, ${formatBytes(res.freed_bytes)} freed).`,
      });
    } catch (error) {
      setFeedback({ tone: "error", text: readTrashError(error).message });
    }
  };

  return (
    <Container fluid px={0}>
      <Stack gap="md" p="md">
        <Group justify="space-between" align="flex-end" wrap="wrap">
          <div>
            <Title order={2}>Subtitle Trash</Title>
            <Text size="sm" c="dimmed">
              {`${total} archived subtitle${total === 1 ? "" : "s"}, ${formatBytes(totalSize)}`}
            </Text>
          </div>
          {canWrite && (
            <Button
              color="red"
              variant="light"
              disabled={busy || total === 0}
              onClick={() => setEmptyOpen(true)}
            >
              Empty Trash
            </Button>
          )}
        </Group>

        <Group gap="sm" align="flex-end" wrap="wrap">
          <TextInput
            label="Search"
            placeholder="Filter by file or language"
            value={search}
            onChange={(event) => setSearch(event.currentTarget.value)}
          />
          <Select
            label="Media"
            data={MEDIA_TYPE_OPTIONS}
            value={mediaType}
            onChange={(value) => setMediaType(value ?? "all")}
          />
          <Select
            label="Action"
            data={ACTION_TYPE_OPTIONS}
            value={actionType}
            onChange={(value) => setActionType(value ?? "all")}
          />
        </Group>

        {feedback && (
          <Alert
            color={feedback.tone === "error" ? "red" : "green"}
            role={feedback.tone === "error" ? "alert" : "status"}
          >
            {feedback.text}
          </Alert>
        )}

        {trash.isError && (
          <Alert color="red" role="alert">
            Could not load Subtitle Trash.
          </Alert>
        )}

        {items.length === 0 && !trash.isLoading ? (
          <Text c="dimmed" size="sm">
            Subtitle Trash is empty.
          </Text>
        ) : (
          <Table highlightOnHover striped>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>Subtitle</Table.Th>
                <Table.Th>Language</Table.Th>
                <Table.Th>Action</Table.Th>
                <Table.Th>Size</Table.Th>
                <Table.Th>Deleted</Table.Th>
                {canWrite && <Table.Th>Actions</Table.Th>}
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((entry) => (
                <Table.Tr key={entry.id}>
                  <Table.Td>
                    <Text size="sm" fw={500}>
                      {entry.filename || entry.original_path}
                    </Text>
                    <Text size="xs" c="dimmed">
                      {entry.original_path}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    <Badge variant="light">{entry.language}</Badge>
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm">
                      {ACTION_LABELS[entry.action_type] ?? entry.action_type}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm">{formatBytes(entry.size_bytes)}</Text>
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm">
                      {entry.deleted_at
                        ? new Date(entry.deleted_at).toLocaleString()
                        : ""}
                    </Text>
                  </Table.Td>
                  {canWrite && (
                    <Table.Td>
                      <Group gap="xs">
                        <Button
                          size="compact-xs"
                          variant="default"
                          disabled={busy}
                          onClick={() => void handleRestore(entry, false)}
                        >
                          Restore
                        </Button>
                        <Button
                          size="compact-xs"
                          variant="subtle"
                          color="red"
                          disabled={busy}
                          onClick={() => void handleDelete(entry)}
                        >
                          Delete
                        </Button>
                      </Group>
                    </Table.Td>
                  )}
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        )}
      </Stack>

      <Modal
        opened={overwriteTarget !== null}
        onClose={() => setOverwriteTarget(null)}
        title="Subtitle already exists"
      >
        <Stack gap="md">
          <Text size="sm">
            A subtitle already exists at {overwriteTarget?.original_path}.
            Restoring will archive the current file into Trash before replacing
            it.
          </Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setOverwriteTarget(null)}>
              Cancel
            </Button>
            <Button
              loading={restoreMutation.isPending}
              onClick={() => {
                if (overwriteTarget) {
                  void handleRestore(overwriteTarget, true);
                }
              }}
            >
              Replace and restore
            </Button>
          </Group>
        </Stack>
      </Modal>

      <Modal
        opened={emptyOpen}
        onClose={() => setEmptyOpen(false)}
        title="Empty Subtitle Trash"
      >
        <Stack gap="md">
          <Text size="sm">
            Permanently remove all {total} archived subtitle
            {total === 1 ? "" : "s"} ({formatBytes(totalSize)}) from Trash? This
            cannot be undone.
          </Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setEmptyOpen(false)}>
              Cancel
            </Button>
            <Button
              color="red"
              loading={purgeMutation.isPending}
              onClick={() => void handleEmptyTrash()}
            >
              Empty Trash
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Container>
  );
};

export default SubtitleTrashView;

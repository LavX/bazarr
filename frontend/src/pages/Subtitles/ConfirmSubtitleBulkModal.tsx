/* eslint-disable camelcase */
import { FunctionComponent, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Checkbox,
  Group,
  Modal,
  Stack,
  Text,
} from "@mantine/core";
import type {
  SubtitleBulkAction,
  SubtitleInventoryCapabilities,
  SubtitleInventoryItem,
} from "@/apis/raw/subtitleInventory";

const NON_BLACKLISTABLE_ORIGINS = new Set([
  "embedded",
  "unattributed",
  "user_translated",
  "user_generated",
  "uploaded",
  "extracted",
]);

export function isInventoryItemBlacklistable(
  item: SubtitleInventoryItem,
): boolean {
  if (item.is_embedded) return false;
  if (NON_BLACKLISTABLE_ORIGINS.has(item.origin)) return false;
  if (!item.provider || !item.subs_id) return false;
  return true;
}

interface ConfirmSubtitleBulkModalProps {
  opened: boolean;
  onClose: () => void;
  action: SubtitleBulkAction | null;
  selectedItems: SubtitleInventoryItem[];
  selectAllMatching: boolean;
  totalMatching: number;
  capabilities: SubtitleInventoryCapabilities;
  loading?: boolean;
  onConfirm: (options: { alsoBlockProviderMt: boolean }) => void;
}

export const ConfirmSubtitleBulkModal: FunctionComponent<
  ConfirmSubtitleBulkModalProps
> = ({
  opened,
  onClose,
  action,
  selectedItems,
  selectAllMatching,
  totalMatching,
  capabilities,
  loading = false,
  onConfirm,
}) => {
  const showBlockGuard =
    action === "delete_exclude_research" && !capabilities.block_provider_mt;
  const [alsoBlock, setAlsoBlock] = useState(true);

  useEffect(() => {
    if (opened) {
      setAlsoBlock(true);
    }
  }, [opened, action]);

  const externalSelected = selectedItems.filter((item) => !item.is_embedded);
  const embeddedSkipped = selectedItems.filter(
    (item) => item.is_embedded,
  ).length;
  const deleteCount = selectAllMatching
    ? totalMatching
    : externalSelected.length;

  const isExcludeAction =
    action === "delete_exclude" || action === "delete_exclude_research";

  const blacklistableCount = externalSelected.filter(
    isInventoryItemBlacklistable,
  ).length;
  const skippedBlacklistCount = externalSelected.length - blacklistableCount;

  const userProtectedCount = externalSelected.filter(
    (item) => item.origin === "user_translated" || item.origin === "uploaded",
  ).length;

  const titleByAction: Record<string, string> = {
    delete: "Delete selected subtitles",
    delete_exclude: "Delete and exclude selected subtitles",
    delete_exclude_research: "Delete, exclude, and re-search subtitles",
  };

  const deletionVerb = capabilities.trash_enabled
    ? `Move ${deleteCount} subtitle ${deleteCount === 1 ? "file" : "files"} to Trash (retained for ${capabilities.trash_retention_days} days).`
    : `Permanently delete ${deleteCount} subtitle ${deleteCount === 1 ? "file" : "files"} from disk.`;

  return (
    <Modal
      opened={opened && action !== null}
      onClose={onClose}
      title={action ? (titleByAction[action] ?? "Confirm action") : "Confirm"}
      centered
    >
      <Stack gap="sm">
        <Text size="sm">{deletionVerb}</Text>

        {embeddedSkipped > 0 && (
          <Text size="xs" c="dimmed">
            {embeddedSkipped} embedded{" "}
            {embeddedSkipped === 1 ? "track" : "tracks"} in the selection will
            be skipped because embedded tracks live inside the media container.
          </Text>
        )}

        {isExcludeAction && !selectAllMatching && (
          <Text size="xs" c="dimmed">
            {blacklistableCount}{" "}
            {blacklistableCount === 1 ? "subtitle" : "subtitles"} will be added
            to provider exclusions.
            {skippedBlacklistCount > 0 &&
              ` ${skippedBlacklistCount} cannot be excluded (unattributed, uploaded, extracted, or Bazarr+ Translated) and will only be deleted.`}
          </Text>
        )}

        {isExcludeAction && selectAllMatching && (
          <Text size="xs" c="dimmed">
            Provider-backed rows will be added to exclusions; unattributed,
            uploaded, extracted, and Bazarr+ Translated rows are skipped from
            exclusions automatically.
          </Text>
        )}

        {userProtectedCount > 0 && (
          <Alert
            color="orange"
            variant="light"
            title="Includes user-created subtitles"
          >
            <Text size="xs">
              Your selection includes {userProtectedCount} Bazarr+ Translated or
              Uploaded {userProtectedCount === 1 ? "subtitle" : "subtitles"}.
              Confirm that you want to remove them.
            </Text>
          </Alert>
        )}

        {showBlockGuard && (
          <Checkbox
            checked={alsoBlock}
            onChange={(event) => setAlsoBlock(event.currentTarget.checked)}
            label="Enable 'Block machine-translated subtitles from providers' before re-searching"
            description="Prevents automatic search from re-downloading third-party machine translations."
          />
        )}

        <Group justify="flex-end" mt="xs">
          <Button variant="default" onClick={onClose} disabled={loading}>
            Cancel
          </Button>
          <Button
            color="red"
            loading={loading}
            disabled={deleteCount === 0}
            onClick={() =>
              onConfirm({ alsoBlockProviderMt: showBlockGuard && alsoBlock })
            }
          >
            {action === "delete"
              ? "Delete"
              : action === "delete_exclude"
                ? "Delete & Exclude"
                : "Delete, Exclude & Re-search"}
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
};

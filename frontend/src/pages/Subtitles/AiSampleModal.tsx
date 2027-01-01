import { FunctionComponent } from "react";
import { Alert, Button, Group, Modal, Stack, Text } from "@mantine/core";
import type { SubtitleInventoryCapabilities } from "@/apis/raw/subtitleInventory";

export const MAX_AI_SAMPLE_FILES = 50;

interface AiSampleModalProps {
  opened: boolean;
  onClose: () => void;
  selectedCount: number;
  capabilities: SubtitleInventoryCapabilities;
  loading?: boolean;
  onConfirm: () => void;
}

export const AiSampleModal: FunctionComponent<AiSampleModalProps> = ({
  opened,
  onClose,
  selectedCount,
  capabilities,
  loading = false,
  onConfirm,
}) => {
  const overLimit = selectedCount > MAX_AI_SAMPLE_FILES;
  const unavailable = !capabilities.ai_check_available;
  const estimatedLines = selectedCount * 20;

  return (
    <Modal
      opened={opened}
      onClose={onClose}
      title="Run AI Quality Check"
      centered
    >
      <Stack gap="sm">
        <Text size="sm">
          Inspect 20 sampled dialogue lines (start, middle, and end) per
          selected subtitle using your configured Bazarr+ AI backend. Results
          are cached for review and files are never automatically deleted.
        </Text>

        <Stack gap={4}>
          <Text size="xs">
            <strong>Active engine:</strong>{" "}
            {capabilities.ai_engine_label ?? "Not configured"}
          </Text>
          <Text size="xs">
            <strong>Selected subtitles:</strong> {selectedCount} (limit{" "}
            {MAX_AI_SAMPLE_FILES} per batch, ~{estimatedLines} sampled lines)
          </Text>
        </Stack>

        {unavailable && (
          <Alert
            color="orange"
            variant="light"
            title="AI quality check unavailable"
          >
            <Text size="xs">
              AI sample evaluation is not yet supported by the installed
              translator backend. Use Heuristic MT Scan for local watermark and
              structural checks.
            </Text>
          </Alert>
        )}

        {overLimit && (
          <Alert color="red" variant="light" title="Batch size exceeds limit">
            <Text size="xs">
              Select at most {MAX_AI_SAMPLE_FILES} subtitles per AI quality
              check batch to keep token usage bounded.
            </Text>
          </Alert>
        )}

        <Group justify="flex-end" mt="xs">
          <Button variant="default" onClick={onClose} disabled={loading}>
            Cancel
          </Button>
          <Button
            loading={loading}
            disabled={selectedCount === 0 || overLimit || unavailable}
            onClick={onConfirm}
          >
            Start AI Quality Check
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
};

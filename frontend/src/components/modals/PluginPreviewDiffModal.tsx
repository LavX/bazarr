import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Divider,
  Group,
  Modal,
  ScrollArea,
  Select,
  Stack,
  Text,
} from "@mantine/core";
import { usePreviewPluginAction } from "@/apis/hooks/pluginTools";
import type {
  PluginActionPreviewDiffEntry,
  PluginActionPreviewResponse,
  PluginSubtitleAction,
} from "@/apis/raw/pluginTools";
import { formatTimestamp } from "@/pages/SubtitleEditor/CueTable";

export interface PluginPreviewDiffModalProps {
  action: PluginSubtitleAction | null;
  getContent: () => string;
  format: string;
  language: string;
  media?: Record<string, unknown>;
  onAccept: (updatedContent: string, summary?: string) => void;
  onClose: () => void;
}

function decodePreviewContent(
  response: PluginActionPreviewResponse,
): string | null {
  if (typeof response.content === "string") {
    return response.content;
  }
  if (typeof response.content_b64 === "string") {
    const binary = atob(response.content_b64);
    const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
    return new TextDecoder("utf-8").decode(bytes);
  }
  return null;
}

function formatRange(startMs?: number, endMs?: number): string | null {
  if (typeof startMs !== "number" || typeof endMs !== "number") return null;
  return `${formatTimestamp(startMs)} to ${formatTimestamp(endMs)}`;
}

function formatError(error: unknown): string {
  if (error instanceof Error && error.message.trim()) {
    return error.message;
  }
  return "Could not run the preview.";
}

function DiffRow({ entry }: { entry: PluginActionPreviewDiffEntry }) {
  const originalRange = formatRange(entry.start_ms, entry.end_ms);
  const updatedRange = formatRange(
    entry.new_start_ms ?? entry.start_ms,
    entry.new_end_ms ?? entry.end_ms,
  );
  const timingChanged =
    originalRange !== null &&
    updatedRange !== null &&
    originalRange !== updatedRange;
  const textChanged = entry.before !== entry.after;

  return (
    <Box
      py="xs"
      style={{
        display: "grid",
        gridTemplateColumns:
          "minmax(110px, 0.9fr) minmax(0, 1fr) minmax(0, 1fr)",
        gap: 12,
        alignItems: "start",
        borderBottom: "1px solid var(--bz-border-interactive)",
      }}
    >
      <Stack gap={2} style={{ minWidth: 0 }}>
        <Text size="xs" fw={600} c="var(--bz-text-primary)">
          #{entry.index}
        </Text>
        {originalRange && (
          <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
            {originalRange}
          </Text>
        )}
        {timingChanged && updatedRange && (
          <Text size="xs" c="var(--bz-text-secondary)">
            {updatedRange}
          </Text>
        )}
        {entry.action && (
          <Text size="xs" c="dimmed">
            {entry.action}
          </Text>
        )}
        {entry.reason && (
          <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
            {entry.reason}
          </Text>
        )}
      </Stack>
      <Text
        size="xs"
        style={{
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
          minWidth: 0,
          padding: "4px 6px",
          borderRadius: "var(--bz-radius-xs)",
          background: textChanged ? "rgba(239, 68, 68, 0.1)" : undefined,
        }}
      >
        {entry.before}
      </Text>
      <Text
        size="xs"
        style={{
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
          minWidth: 0,
          padding: "4px 6px",
          borderRadius: "var(--bz-radius-xs)",
          background: textChanged ? "rgba(34, 197, 94, 0.1)" : undefined,
        }}
      >
        {entry.after}
      </Text>
    </Box>
  );
}

export default function PluginPreviewDiffModal({
  action,
  getContent,
  format,
  language,
  media,
  onAccept,
  onClose,
}: PluginPreviewDiffModalProps) {
  const preview = usePreviewPluginAction();
  const [profileId, setProfileId] = useState<string | null>(null);
  const [result, setResult] = useState<PluginActionPreviewResponse | null>(
    null,
  );
  const [updatedContent, setUpdatedContent] = useState<string | null>(null);
  const [requestedContent, setRequestedContent] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const requestSeqRef = useRef(0);
  const {
    mutateAsync: runPreviewMutation,
    reset: resetPreview,
    isPending,
  } = preview;
  const resetPreviewRef = useRef(resetPreview);
  resetPreviewRef.current = resetPreview;

  const actionKey = action ? `${action.plugin_id}:${action.id}` : null;

  useEffect(() => {
    requestSeqRef.current += 1;
    setProfileId(null);
    setResult(null);
    setUpdatedContent(null);
    setRequestedContent(null);
    setError(null);
    resetPreviewRef.current();
  }, [actionKey]);

  const profileOptions = useMemo(
    () =>
      (action?.profiles ?? []).map((profile) => ({
        value: profile.id,
        label: profile.label,
      })),
    [action],
  );

  const handleProfileChange = (next: string | null) => {
    requestSeqRef.current += 1;
    setProfileId(next);
    setResult(null);
    setUpdatedContent(null);
    setRequestedContent(null);
    setError(null);
  };

  const runPreview = useCallback(async () => {
    if (!action) return;
    const seq = ++requestSeqRef.current;
    const content = getContent();
    setRequestedContent(content);
    setError(null);
    setResult(null);
    setUpdatedContent(null);

    try {
      const response = await runPreviewMutation({
        /* eslint-disable camelcase -- backend API contract */
        plugin_id: action.plugin_id,
        action_id: action.id,
        /* eslint-enable camelcase */
        content,
        format,
        language,
        ...(media ? { media } : {}),
        ...(profileId ? { params: { profile: profileId } } : {}),
      });
      if (seq !== requestSeqRef.current) return;
      const decoded = decodePreviewContent(response);
      setResult(response);
      setUpdatedContent(decoded);
    } catch (err) {
      if (seq !== requestSeqRef.current) return;
      setError(formatError(err));
    }
  }, [
    action,
    format,
    getContent,
    language,
    media,
    profileId,
    runPreviewMutation,
  ]);

  const diffEntries = result?.diff ?? [];
  const warnings = (result?.warnings ?? []).filter(Boolean);
  const hasContentChange =
    updatedContent !== null && updatedContent !== requestedContent;
  const canAccept = hasContentChange && !isPending;

  return (
    <Modal
      opened={action !== null}
      onClose={onClose}
      title={action?.label ?? ""}
      size="xl"
      centered
    >
      <Stack gap="md">
        {action?.description && (
          <Text size="sm" c="dimmed">
            {action.description}
          </Text>
        )}

        {profileOptions.length > 0 ? (
          <Group align="flex-end" gap="sm" wrap="nowrap">
            <Select
              label="Profile"
              placeholder="Default"
              clearable
              data={profileOptions}
              value={profileId}
              onChange={handleProfileChange}
              disabled={isPending}
              style={{ flex: 1, minWidth: 0 }}
            />
            <Button onClick={() => void runPreview()} loading={isPending}>
              {result ? "Re-run Preview" : "Run Preview"}
            </Button>
          </Group>
        ) : (
          <Group justify="flex-start">
            <Button onClick={() => void runPreview()} loading={isPending}>
              {result ? "Re-run Preview" : "Run Preview"}
            </Button>
          </Group>
        )}

        {error && (
          <Alert color="red" variant="light" role="alert">
            {error}
          </Alert>
        )}

        {result && (
          <Stack gap="sm">
            <Divider />
            {result.summary && (
              <Text size="sm" fw={500}>
                {result.summary}
              </Text>
            )}
            {warnings.length > 0 && (
              <Stack
                gap={4}
                p="sm"
                style={{
                  background: "rgba(234, 179, 8, 0.1)",
                  borderRadius: "var(--bz-radius-sm)",
                }}
              >
                <Text size="xs" fw={600}>
                  Warnings
                </Text>
                {warnings.map((warning, index) => (
                  <Text key={`${index}:${warning}`} size="xs">
                    {warning}
                  </Text>
                ))}
              </Stack>
            )}

            {diffEntries.length > 0 ? (
              <Stack gap={0}>
                <Box
                  pb={6}
                  style={{
                    display: "grid",
                    gridTemplateColumns:
                      "minmax(110px, 0.9fr) minmax(0, 1fr) minmax(0, 1fr)",
                    gap: 12,
                    borderBottom: "1px solid var(--bz-border-interactive)",
                  }}
                >
                  <Text size="xs" fw={600} c="dimmed">
                    Cue
                  </Text>
                  <Text size="xs" fw={600} c="dimmed">
                    Before
                  </Text>
                  <Text size="xs" fw={600} c="dimmed">
                    After
                  </Text>
                </Box>
                <ScrollArea.Autosize mah="45vh">
                  {diffEntries.map((entry, index) => (
                    <DiffRow key={`${entry.index}:${index}`} entry={entry} />
                  ))}
                </ScrollArea.Autosize>
              </Stack>
            ) : (
              <Text size="sm" c="dimmed">
                {hasContentChange
                  ? "Updated subtitle content is ready to apply. No per-cue diff entries were returned."
                  : "No changes suggested for this subtitle."}
              </Text>
            )}
          </Stack>
        )}

        <Text size="xs" c="dimmed">
          Preview runs in memory without writing to disk. Accepting updates the
          editor buffer so you can undo or save when ready.
        </Text>

        <Group justify="flex-end" gap="sm">
          <Button variant="default" onClick={onClose}>
            Cancel
          </Button>
          <Button
            disabled={!canAccept}
            onClick={() => {
              if (updatedContent !== null) {
                onAccept(updatedContent, result?.summary);
              }
            }}
          >
            Accept
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}

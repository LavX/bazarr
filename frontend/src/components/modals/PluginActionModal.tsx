import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Button,
  Group,
  Select,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import { showNotification } from "@mantine/notifications";
import { useRunPluginAction } from "@/apis/hooks/pluginTools";
import type {
  PluginActionRunRequest,
  PluginMediaAction,
  PluginMediaType,
  PluginSubtitleAction,
  PluginSubtitleRef,
} from "@/apis/raw/pluginTools";
import { useModals, withModal } from "@/modules/modals";
import { notification } from "@/modules/notification";

export interface PluginActionTarget {
  mediaType: PluginMediaType;
  id: number;
  arrInstanceId?: number | null;
  subtitleRef?: PluginSubtitleRef;
  label?: string;
  validateSource?: () => Promise<void>;
}

export interface PluginActionModalProps {
  action: PluginSubtitleAction | PluginMediaAction;
  targets: PluginActionTarget[];
  subjectLabel?: string;
  scopeLabel?: string;
  initialTargetLanguage?: string;
  onClose?: () => void;
}

function formatErrorMessage(error: unknown): string {
  if (error instanceof Error && error.message.trim()) {
    return error.message;
  }
  return "Could not start the action.";
}

function PluginActionContent({
  action,
  targets,
  subjectLabel,
  scopeLabel = "items",
  initialTargetLanguage = "",
  onClose,
}: PluginActionModalProps) {
  const modals = useModals();
  const runAction = useRunPluginAction();
  const [profileId, setProfileId] = useState<string | null>(null);
  const [targetLanguage, setTargetLanguage] = useState(initialTargetLanguage);
  const [pendingTargets, setPendingTargets] =
    useState<PluginActionTarget[]>(targets);
  const [queuedCount, setQueuedCount] = useState(0);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const runSeqRef = useRef(0);

  const actionKey = `${action.plugin_id}:${action.id}`;
  useEffect(() => {
    runSeqRef.current += 1;
    setSubmitting(false);
    setPendingTargets(targets);
    setQueuedCount(0);
    setError(null);
  }, [actionKey, targets]);

  const profiles = useMemo(
    () => ("profiles" in action ? action.profiles : []),
    [action],
  );
  const profileOptions = useMemo(
    () =>
      profiles.map((profile) => ({
        value: profile.id,
        label: profile.label,
      })),
    [profiles],
  );

  const showTargetLanguage = action.op === "run";

  const targetSummary = useMemo(() => {
    if (pendingTargets.length === 0) return null;
    if (queuedCount > 0) {
      const unit = pendingTargets.length === 1 ? "item" : scopeLabel;
      return `${queuedCount} of ${targets.length} already queued. Confirm retries ${pendingTargets.length} remaining ${unit}.`;
    }
    if (pendingTargets.length === 1) {
      const label = pendingTargets[0].label ?? subjectLabel;
      return label ? `Target: ${label}` : null;
    }
    return subjectLabel
      ? `Runs on ${pendingTargets.length} ${scopeLabel} in ${subjectLabel}.`
      : `Runs on ${pendingTargets.length} selected ${scopeLabel}.`;
  }, [pendingTargets, queuedCount, scopeLabel, subjectLabel, targets.length]);

  const handleClose = () => {
    if (onClose) {
      onClose();
    } else {
      modals.closeSelf();
    }
  };

  const handleConfirm = async () => {
    if (pendingTargets.length === 0 || submitting) return;
    const seq = ++runSeqRef.current;
    const batch = pendingTargets;
    setSubmitting(true);
    setError(null);

    const trimmedLanguage = targetLanguage.trim();

    try {
      const settled = await Promise.allSettled(
        batch.map(async (target) => {
          if (target.validateSource) {
            await target.validateSource();
          }
          /* eslint-disable camelcase -- backend API contract */
          const payload: PluginActionRunRequest = {
            plugin_id: action.plugin_id,
            action_id: action.id,
            media_type: target.mediaType,
            id: target.id,
            ...(target.arrInstanceId !== undefined
              ? { arr_instance_id: target.arrInstanceId }
              : {}),
            ...(target.subtitleRef
              ? {
                  subtitle_ref: target.subtitleRef,
                  language: target.subtitleRef.language,
                  hi: target.subtitleRef.hi,
                  forced: target.subtitleRef.forced,
                }
              : {}),
            ...(trimmedLanguage ? { target_language: trimmedLanguage } : {}),
            ...(profileId ? { params: { profile: profileId } } : {}),
          };
          /* eslint-enable camelcase */
          return runAction.mutateAsync(payload);
        }),
      );

      if (seq !== runSeqRef.current) return;

      const succeeded: { target: PluginActionTarget; jobId: number | null }[] =
        [];
      const failed: { target: PluginActionTarget; reason: unknown }[] = [];
      settled.forEach((entry, index) => {
        if (entry.status === "fulfilled") {
          succeeded.push({
            target: batch[index],
            jobId: entry.value.job_id ?? null,
          });
        } else {
          failed.push({ target: batch[index], reason: entry.reason });
        }
      });

      const totalQueued = queuedCount + succeeded.length;

      if (failed.length === 0) {
        if (targets.length === 1) {
          const jobId = succeeded[0]?.jobId ?? null;
          showNotification(
            notification.info(
              action.label,
              jobId !== null
                ? "Action queued. Follow progress in Jobs."
                : "Action accepted.",
            ),
          );
        } else {
          showNotification(
            notification.info(
              action.label,
              `Queued ${totalQueued} jobs. Follow progress in Jobs.`,
            ),
          );
        }
        handleClose();
        return;
      }

      if (totalQueued > 0) {
        const message = `${totalQueued} of ${targets.length} already queued. ${failed.length} failed: ${formatErrorMessage(failed[0].reason)}`;
        setPendingTargets(failed.map((entry) => entry.target));
        setQueuedCount(totalQueued);
        if (succeeded.length > 0) {
          showNotification(notification.warn(action.label, message));
        }
        setError(message);
        return;
      }

      setError(formatErrorMessage(failed[0].reason));
    } finally {
      if (seq === runSeqRef.current) {
        setSubmitting(false);
      }
    }
  };

  return (
    <Stack gap="md">
      {action.description && (
        <Text size="sm" c="dimmed">
          {action.description}
        </Text>
      )}
      {targetSummary && <Text size="sm">{targetSummary}</Text>}
      {profileOptions.length > 0 && (
        <Select
          label="Profile"
          placeholder="Default"
          clearable
          data={profileOptions}
          value={profileId}
          onChange={setProfileId}
          disabled={submitting}
        />
      )}
      {showTargetLanguage && (
        <Stack gap={4}>
          <TextInput
            label="Target language"
            placeholder="e.g. en"
            value={targetLanguage}
            onChange={(event) => setTargetLanguage(event.currentTarget.value)}
            disabled={submitting}
            data-autofocus
          />
          <Text size="xs" c="dimmed">
            Optional language code override.
          </Text>
        </Stack>
      )}
      {error && (
        <Alert color="red" variant="light" role="alert">
          {error}
        </Alert>
      )}
      <Group justify="flex-end" gap="sm">
        <Button variant="default" onClick={handleClose} disabled={submitting}>
          Cancel
        </Button>
        <Button
          onClick={() => void handleConfirm()}
          loading={submitting}
          disabled={pendingTargets.length === 0}
          data-autofocus={!showTargetLanguage ? true : undefined}
        >
          Confirm
        </Button>
      </Group>
    </Stack>
  );
}

export const PluginActionModal = withModal(
  PluginActionContent,
  "plugin-action",
  {
    size: "md",
  },
);

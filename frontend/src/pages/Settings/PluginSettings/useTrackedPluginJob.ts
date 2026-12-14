import { useCallback, useEffect, useRef, useState } from "react";
import { notifications } from "@mantine/notifications";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import type {
  PluginActionResult,
  PluginSettingsAction,
} from "@/apis/raw/pluginSettings";
import { formatBytes } from "./schema";

interface TrackedAction {
  jobId: number;
  action: PluginSettingsAction;
  verb: string;
  target: string;
}

interface UseTrackedPluginJobOptions {
  onDone: (action: PluginSettingsAction, result: PluginActionResult) => void;
}

export interface TrackedPluginJobState {
  active: boolean;
  activeActionId: string | null;
  message: string;
  percent: number | null;
  track: (
    jobId: number,
    action: PluginSettingsAction,
    verb?: string,
    target?: string,
  ) => void;
}

/**
 * Follows a queued plugin settings action in Bazarr's Jobs queue, reporting live progress
 * inline and notifying when the job completes, fails, or is stopped.
 */
export function useTrackedPluginJob({
  onDone,
}: UseTrackedPluginJobOptions): TrackedPluginJobState {
  const client = useQueryClient();
  const [tracked, setTracked] = useState<TrackedAction | null>(null);
  const settledRef = useRef<number | null>(null);
  const onDoneRef = useRef(onDone);
  onDoneRef.current = onDone;

  const jobsQuery = useQuery({
    queryKey: [QueryKeys.System, QueryKeys.Jobs],
    queryFn: () => withInlineErrors(() => api.system.jobs()),
    enabled: tracked !== null,
    refetchInterval: 1500,
    retry: false,
  });

  const currentJob =
    tracked !== null
      ? (jobsQuery.data ?? []).find((job) => job.job_id === tracked.jobId)
      : undefined;

  const track = useCallback(
    (
      jobId: number,
      action: PluginSettingsAction,
      verb = "Completed",
      target = "",
    ) => {
      settledRef.current = null;
      setTracked({ jobId, action, verb, target });
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Jobs],
      });
    },
    [client],
  );

  useEffect(() => {
    if (!tracked || !currentJob) {
      return;
    }
    const { status } = currentJob;
    if (
      status !== "completed" &&
      status !== "failed" &&
      status !== "cancelled"
    ) {
      return;
    }
    if (settledRef.current === tracked.jobId) {
      return;
    }
    settledRef.current = tracked.jobId;
    const finished = tracked;
    setTracked(null);

    if (status === "failed") {
      notifications.show({
        title: `${finished.action.label} Failed`,
        message:
          currentJob.error?.message ||
          `Could not run ${finished.action.label}.`,
        color: "red",
      });
      return;
    }

    if (status === "cancelled" || currentJob.stopped) {
      notifications.show({
        title: `${finished.action.label} Stopped`,
        message: `${finished.action.label} was stopped in Jobs.`,
        color: "blue",
      });
      return;
    }

    void (async () => {
      let result: PluginActionResult = {};
      try {
        const envelope = await withInlineErrors(() =>
          api.system.jobResult<PluginActionResult>(finished.jobId),
        );
        if (envelope?.result && typeof envelope.result === "object") {
          result = envelope.result;
        }
      } catch {
        // Fallback when job result is unavailable; completion message still comes from the job row.
      }
      const size = formatBytes(result?.size_bytes);
      const fallbackMessage = finished.target
        ? `${finished.verb} "${result?.value || finished.target}"${size ? ` (${size})` : ""}.`
        : `${result?.value ? `"${result.value}" is ready` : "Done"}${size ? ` (${size})` : ""}.`;
      notifications.show({
        title: `${finished.action.label} Finished`,
        message:
          result?.message || currentJob.progress_message || fallbackMessage,
        color: "green",
      });
      onDoneRef.current(finished.action, result);
    })();
  }, [currentJob, tracked]);

  const percent =
    currentJob &&
    currentJob.is_progress &&
    Number.isFinite(currentJob.progress_max) &&
    currentJob.progress_max > 0 &&
    Number.isFinite(currentJob.progress_value)
      ? Math.max(
          0,
          Math.min(
            100,
            Math.round(
              (currentJob.progress_value / currentJob.progress_max) * 100,
            ),
          ),
        )
      : null;

  const message =
    tracked !== null
      ? currentJob?.progress_message ||
        `${tracked.action.label} is running in Jobs...`
      : "";

  return {
    active: tracked !== null,
    activeActionId: tracked?.action.id ?? null,
    message,
    percent,
    track,
  };
}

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
import { isSameRun, UNKNOWN_JOB_OUTCOME } from "@/utilities/jobs";
import { formatBytes } from "./schema";

interface TrackedAction {
  jobId: number;
  action: PluginSettingsAction;
  verb: string;
  target: string;
  startedAt: number;
  session?: string;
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
  const lastFetchRequestedAtRef = useRef<number>(0);
  const onDoneRef = useRef(onDone);
  onDoneRef.current = onDone;

  const jobsQuery = useQuery({
    queryKey: [QueryKeys.System, QueryKeys.Jobs],
    queryFn: async () => {
      const requestedAt = Date.now();
      const list = await withInlineErrors(() => api.system.jobs());
      lastFetchRequestedAtRef.current = requestedAt;
      return list;
    },
    enabled: tracked !== null,
    refetchInterval: 1500,
    retry: false,
  });

  const currentJob =
    tracked !== null
      ? (jobsQuery.data ?? []).find(
          (job) =>
            job.job_id === tracked.jobId &&
            isSameRun(tracked.session, job.session),
        )
      : undefined;

  // Latch the backend session the first time we observe our tracked job if the
  // cache did not yet know the session when tracking began.
  useEffect(() => {
    if (
      tracked &&
      tracked.session === undefined &&
      typeof currentJob?.session === "string"
    ) {
      setTracked((prev) =>
        prev && prev.jobId === tracked.jobId && prev.session === undefined
          ? { ...prev, session: currentJob.session }
          : prev,
      );
    }
  }, [currentJob?.session, tracked]);

  const track = useCallback(
    (
      jobId: number,
      action: PluginSettingsAction,
      verb = "Completed",
      target = "",
    ) => {
      const startedAt = Date.now();
      const cachedJobs = client.getQueryData<System.Jobs[]>([
        QueryKeys.System,
        QueryKeys.Jobs,
      ]);
      const session = cachedJobs?.find(
        (job) => typeof job.session === "string",
      )?.session;
      settledRef.current = null;
      setTracked({ jobId, action, verb, target, startedAt, session });
      void client.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Jobs],
      });
    },
    [client],
  );

  useEffect(() => {
    if (!tracked) {
      return;
    }
    if (!currentJob) {
      // Only treat the job as missing once a Jobs fetch that started at or after
      // track() has completed, so an in-flight pre-enqueue snapshot never settles it.
      if (
        lastFetchRequestedAtRef.current >= tracked.startedAt &&
        !jobsQuery.isFetching &&
        Array.isArray(jobsQuery.data) &&
        settledRef.current !== tracked.jobId
      ) {
        settledRef.current = tracked.jobId;
        const missing = tracked;
        setTracked(null);
        notifications.show({
          title: `${missing.action.label} Status Unknown`,
          message: UNKNOWN_JOB_OUTCOME,
          color: "yellow",
        });
      }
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
      const expectedSession = finished.session ?? currentJob.session;
      try {
        const envelope = await withInlineErrors(() =>
          api.system.jobResult<PluginActionResult>(finished.jobId),
        );
        if (
          envelope &&
          isSameRun(expectedSession, envelope.session) &&
          envelope.result &&
          typeof envelope.result === "object"
        ) {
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
  }, [
    currentJob,
    jobsQuery.data,
    jobsQuery.dataUpdatedAt,
    jobsQuery.isFetching,
    tracked,
  ]);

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

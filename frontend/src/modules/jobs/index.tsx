import { FunctionComponent, useState } from "react";
import { Button, Group, Stack, Text } from "@mantine/core";
import { hideNotification, showNotification } from "@mantine/notifications";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { notification } from "@/modules/notification";

/**
 * The standard outcome of a job: one notification when it finishes, and the
 * same actions in the Jobs drawer.
 *
 * A job names its failure (`error`) and what can be done with its result
 * (`action`) on the backend. A feature teaches the frontend how to run an
 * action kind with `registerJobAction`; nothing here knows which feature a
 * job belongs to.
 */
type JobActionHandler = (
  action: System.JobAction,
  job: System.Jobs,
) => Promise<void> | void;

interface JobActionOptions {
  /**
   * True when the feature is already handling this completed job itself, so
   * the completion is not announced with the action. The action stays in the
   * Jobs drawer.
   */
  handlesCompletion?: (job: System.Jobs) => boolean;
}

const handlers = new Map<string, JobActionHandler>();
const options = new Map<string, JobActionOptions>();

export function registerJobAction(
  kind: string,
  handler: JobActionHandler,
  jobOptions: JobActionOptions = {},
) {
  handlers.set(kind, handler);
  options.set(kind, jobOptions);
  return () => {
    if (handlers.get(kind) === handler) {
      handlers.delete(kind);
      options.delete(kind);
    }
  };
}

function runnable(job: System.Jobs) {
  return job.status === "completed" &&
    !!job.action &&
    handlers.has(job.action.kind)
    ? job.action
    : null;
}

function errorMessage(error: unknown, fallback: string) {
  const data = (error as { response?: { data?: unknown } }).response?.data;
  if (data && typeof data === "object" && "message" in data) {
    const message = (data as { message?: unknown }).message;
    if (typeof message === "string") return message;
  }
  return fallback;
}

export async function runJobAction(job: System.Jobs) {
  const action = runnable(job);
  if (!action) return;
  try {
    await handlers.get(action.kind)!(action, job);
  } catch (error) {
    showNotification(
      notification.error(
        job.job_name,
        errorMessage(error, `${action.label} failed. Try again.`),
      ),
    );
  }
}

export async function retryJob(job: System.Jobs) {
  try {
    await api.system.retryJob(job.job_id);
    // The socket normally brings the new job in; this covers a missed event.
    void queryClient.invalidateQueries({
      queryKey: [QueryKeys.System, QueryKeys.Jobs],
    });
  } catch (error) {
    showNotification(
      notification.error(
        job.job_name,
        errorMessage(error, "This job can no longer be retried."),
      ),
    );
  }
}

/** The buttons a finished job offers: its own action, or Retry. */
export const JobActions: FunctionComponent<{
  job: System.Jobs;
  onDone?: () => void;
}> = ({ job, onDone }) => {
  const [busy, setBusy] = useState(false);
  const action = runnable(job);
  const retry = job.status === "failed" && job.retryable;
  if (!action && !retry) return null;
  const run = async () => {
    setBusy(true);
    try {
      await (action ? runJobAction(job) : retryJob(job));
      onDone?.();
    } finally {
      setBusy(false);
    }
  };
  return (
    <Group gap="xs">
      <Button
        size="compact-sm"
        variant="light"
        color={action ? "brand" : "red"}
        loading={busy}
        onClick={() => void run()}
      >
        {action ? action.label : "Retry"}
      </Button>
    </Group>
  );
};

/**
 * Job ids restart with the backend, so a job is only named by its id together
 * with the backend run it belongs to, the job's `session`. Everything this
 * module remembers about a job is keyed by the pair: a transient socket
 * reconnect to the same backend keeps it, and a backend restart cannot
 * confuse an old job with a new one that reuses its id.
 */
let currentSession: string | null = null;

// The session a feature names, else the one the socket and the jobs list last
// reported. A feature that submitted a job passes the session it submitted
// under, which is the one thing that keeps working across a restart.
function jobKey(jobId: number, session?: string | null) {
  return `${session ?? currentSession ?? ""}:${jobId}`;
}

const notified = new Set<string>();
const claimed = new Set<string>();

/**
 * Take note of which backend run the socket or the jobs list is talking to,
 * and tell the caller what changed:
 *
 * - `first`: nothing was known yet. Whatever was recorded before the session
 *   was known belongs to this one.
 * - `same`: a transient reconnect. Claims and announcements are kept, so a
 *   feature that claimed a job keeps owning its finish.
 * - `changed`: the backend restarted. What was recorded names jobs that no
 *   longer exist, and their ids are about to be reused, so it is dropped.
 */
export function observeJobSession(
  session: string,
): "first" | "same" | "changed" {
  if (currentSession === session) return "same";
  const previous = currentSession;
  currentSession = session;
  for (const recorded of [notified, claimed]) {
    for (const key of [...recorded]) {
      if (previous === null && key.startsWith(":")) {
        recorded.delete(key);
        recorded.add(`${session}${key}`);
      } else if (!key.startsWith(`${session}:`)) {
        recorded.delete(key);
      }
    }
  }
  return previous === null ? "first" : "changed";
}

/**
 * The backend run the socket and the jobs list last reported, or null before
 * either has. A feature that queues a job through a route that does not name
 * the run reads it at the moment of queueing, which is the run the job belongs
 * to.
 */
export function currentJobSession() {
  return currentSession;
}

function outcomeId(key: string) {
  return `job-outcome-${key}`;
}

/**
 * Take back a completion that was announced before the feature knew the job
 * was its own, and keep it from being announced later.
 */
export function dismissJobOutcome(jobId: number, session?: string | null) {
  const key = jobKey(jobId, session);
  notified.add(key);
  hideNotification(outcomeId(key));
}

/**
 * Claim a completed job for the feature that handles it itself. Answers false
 * when it was already claimed, so a completion reported twice is handled once.
 * Any announcement already shown for it is taken back.
 */
export function claimJobCompletion(jobId: number, session?: string | null) {
  const key = jobKey(jobId, session);
  if (claimed.has(key)) return false;
  claimed.add(key);
  dismissJobOutcome(jobId, session);
  return true;
}

export function isJobCompletionClaimed(jobId: number, session?: string | null) {
  return claimed.has(jobKey(jobId, session));
}

/**
 * Give back a job its feature claimed but stopped following. The job's
 * finish is announced by the standard outcome after all, so a sync that
 * outlives the editor's patience is not lost in silence.
 */
export function releaseJobClaim(jobId: number, session?: string | null) {
  const key = jobKey(jobId, session);
  claimed.delete(key);
  notified.delete(key);
}

/**
 * Tell the user a job finished, once. Called from the jobs socket handler
 * with the job's fresh state, so only a finish that happens while the app is
 * open is announced: a reload lists old finished jobs without toasting them.
 * A failure is always announced. A completion is announced when it offers an
 * action, when the feature that owns the action is not already handling it,
 * and when nobody offers anything but the user started the job themselves:
 * routine scheduled work stays quiet, and a job that ended at Stop never
 * finished, so nothing is announced for it.
 */
export function notifyJobOutcome(job: System.Jobs) {
  if (job.status !== "completed" && job.status !== "failed") return;
  const key = jobKey(job.job_id, job.session);
  if (notified.has(key)) return;
  if (job.status === "completed") {
    if (job.stopped) return;
    if (
      typeof document !== "undefined" &&
      document.documentElement.hasAttribute("data-bz-setup")
    ) {
      return;
    }
    const action = runnable(job);
    if (!action) {
      // No feature owns this finish, so the only one who wants to hear about
      // it is whoever started the job.
      if (job.origin !== "user") return;
    } else if (options.get(action.kind)?.handlesCompletion?.(job)) {
      notified.add(key);
      return;
    }
  }
  notified.add(key);
  const id = outcomeId(key);
  const failed = job.status === "failed";
  const color =
    failed || job.severity === "error"
      ? "red"
      : job.severity === "warning"
        ? "yellow"
        : "green";
  showNotification({
    id,
    title: job.job_name,
    color,
    autoClose: failed ? 12 * 1000 : 20 * 1000,
    message: (
      <Stack gap={6} mt={4}>
        <Text size="sm">
          {failed
            ? (job.error?.message ?? "The job failed.")
            : job.progress_message || "Finished."}
        </Text>
        <JobActions job={job} onDone={() => hideNotification(id)} />
      </Stack>
    ),
  });
}

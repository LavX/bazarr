import { FunctionComponent, useEffect, useId, useRef, useState } from "react";
import { Link, useInRouterContext } from "react-router";
import {
  Anchor,
  Button,
  Menu,
  Progress,
  SegmentedControl,
  Skeleton,
  TextInput,
} from "@mantine/core";
import {
  faChevronDown,
  faChevronRight,
  faForwardStep,
  faLanguage,
  faMagnifyingGlass,
  faRotateRight,
  faStop,
  faXmark,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  readRefusal,
  useBulkCancelTranslationJobs,
  useBulkRetryTranslationJobs,
  useCancelTranslationJob,
  useRetryTranslationJob,
  useTranslationHistory,
  useTranslationQueue,
} from "@/apis/hooks/translation";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { EmptyState } from "@/components/hub/EmptyState";
import { StatusBadge } from "@/components/hub/StatusBadge";
import {
  formatAbsoluteTime,
  formatDuration,
  formatRelativeTime,
} from "@/components/hub/utils";
import type {
  TranslationConnection,
  TranslationEngine,
  TranslationHistoryJob,
  TranslationJobLive,
  TranslationQueuedJob,
  TranslationState,
} from "@/types/translation";
import {
  backendLabel,
  engineName,
  JOB_STATUS,
  money,
  tokenRate,
  tokens,
  working,
} from "./model";
import styles from "./Translation.module.scss";

const PAGE = 50;
/** The most the history route returns in one answer. */
const MOST = 200;

const FILTERS = [
  { value: "all", label: "All" },
  { value: "completed", label: "Completed" },
  { value: "failed", label: "Failed" },
  { value: "awaiting_retry", label: "Waiting to retry" },
];

let languageNames: Intl.DisplayNames | null = null;

/** "en" as "English". A code the browser does not know is shown as it is. */
function language(code: string | null): string {
  if (!code) {
    return "Unknown";
  }
  try {
    languageNames ??= new Intl.DisplayNames(["en"], { type: "language" });
    return languageNames.of(code) ?? code;
  } catch {
    return code;
  }
}

function livePercent(
  live: TranslationJobLive | null | undefined,
): number | null {
  if (!live || live.progress_max <= 0) {
    return null;
  }
  return Math.min(
    100,
    Math.max(0, Math.round((live.progress_value / live.progress_max) * 100)),
  );
}

function liveLineSummary(
  live: TranslationJobLive | null | undefined,
  batches: number,
): string {
  const parts: string[] = [];
  const pct = livePercent(live);
  if (live && live.progress_max > 0) {
    parts.push(
      `${live.progress_value.toLocaleString("en-US")} of ${live.progress_max.toLocaleString("en-US")} lines (${pct}%)`,
    );
  }
  if (batches > 0) {
    parts.push(`${batches} ${batches === 1 ? "batch" : "batches"} done`);
  }
  return parts.join(", ");
}

function durationText(
  startedAt: string | null | undefined,
  finishedAt: string | null | undefined,
): string {
  if (!startedAt || !finishedAt) {
    return "";
  }
  const start = new Date(startedAt).getTime();
  const end = new Date(finishedAt).getTime();
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) {
    return "";
  }
  return formatDuration(end - start);
}

function jobTokenRate(job: TranslationHistoryJob): number | null {
  if (
    typeof job.tokens_per_second === "number" &&
    Number.isFinite(job.tokens_per_second) &&
    job.tokens_per_second > 0
  ) {
    return job.tokens_per_second;
  }
  const totalTokens = job.input_tokens + job.output_tokens;
  if (totalTokens <= 0 || !job.started_at || !job.finished_at) {
    return null;
  }
  const start = new Date(job.started_at).getTime();
  const end = new Date(job.finished_at).getTime();
  if (Number.isNaN(start) || Number.isNaN(end)) {
    return null;
  }
  const elapsed = (end - start) / 1000;
  return elapsed >= 0.05 ? totalTokens / elapsed : null;
}

function jobDurationLabel(job: TranslationHistoryJob): string {
  if (
    typeof job.duration_seconds === "number" &&
    Number.isFinite(job.duration_seconds) &&
    job.duration_seconds > 0
  ) {
    return formatDuration(Math.round(job.duration_seconds * 1000));
  }
  return durationText(job.started_at, job.finished_at);
}

function connectionTypeLabel(
  engine: TranslationState["instances"][number] | undefined,
  type: string,
  connectionId: number | null = null,
): string {
  const current = engine?.connections.find((item) => item.id === connectionId);
  return current && engine
    ? backendLabel(engine, current)
    : (engine?.schema?.backend_types[type]?.label ?? type);
}

function actionErrorMessage(error: unknown, fallback: string): string {
  const refusal = readRefusal(error);
  if (refusal?.message) {
    return refusal.message;
  }
  return error instanceof Error && error.message ? error.message : fallback;
}

function otherBackendsFor(
  state: TranslationState,
  engineInstanceId: number | null | undefined,
  currentConnectionId: number | null | undefined,
): {
  engine: TranslationEngine | undefined;
  next: TranslationConnection | null;
  others: TranslationConnection[];
} {
  const engine =
    state.instances.find((item) => item.id === engineInstanceId) ??
    state.instances.find((item) => item.id === state.engine);
  if (!engine) {
    return { engine: undefined, next: null, others: [] };
  }
  const usable = engine.connections.filter(working);
  if (usable.length === 0) {
    return { engine, next: null, others: [] };
  }
  const currentIdx =
    currentConnectionId != null
      ? usable.findIndex((item) => item.id === currentConnectionId)
      : -1;
  const others =
    currentIdx >= 0
      ? [
          ...usable.slice(currentIdx + 1),
          ...usable.slice(0, currentIdx),
        ].filter((item) => item.id !== currentConnectionId)
      : usable.length > 1
        ? [...usable.slice(1), usable[0]]
        : usable;
  return {
    engine,
    next: others[0] ?? null,
    others,
  };
}

const PassBackendControl: FunctionComponent<{
  engine: TranslationEngine | undefined;
  next: TranslationConnection | null;
  others: TranslationConnection[];
  busy?: boolean;
  disabled?: boolean;
  onPass: (connectionId: number) => void;
}> = ({ engine, next, others, busy = false, disabled = false, onPass }) => {
  if (!engine || !next || others.length === 0) {
    return null;
  }
  const nextLabel = backendLabel(engine, next);
  if (others.length === 1) {
    return (
      <Button
        size="compact-xs"
        variant="default"
        loading={busy}
        disabled={disabled}
        leftSection={<FontAwesomeIcon icon={faForwardStep} size="xs" />}
        onClick={() => onPass(next.id)}
      >
        {`Pass to ${nextLabel}`}
      </Button>
    );
  }
  return (
    <div className={styles.passGroup}>
      <Button
        size="compact-xs"
        variant="default"
        loading={busy}
        disabled={disabled}
        leftSection={<FontAwesomeIcon icon={faForwardStep} size="xs" />}
        onClick={() => onPass(next.id)}
      >
        {`Pass to ${nextLabel}`}
      </Button>
      <Menu position="bottom-end" withinPortal>
        <Menu.Target>
          <Button
            size="compact-xs"
            variant="default"
            className={styles.passChevron}
            disabled={busy || disabled}
            aria-label="Choose back end to pass to"
          >
            <FontAwesomeIcon icon={faChevronDown} size="xs" />
          </Button>
        </Menu.Target>
        <Menu.Dropdown>
          <Menu.Label>Pass job to back end</Menu.Label>
          {others.map((conn) => (
            <Menu.Item
              key={conn.id}
              onClick={() => onPass(conn.id)}
              rightSection={
                conn.model ? (
                  <span className={styles.menuModel}>{conn.model}</span>
                ) : undefined
              }
            >
              {backendLabel(engine, conn)}
            </Menu.Item>
          ))}
        </Menu.Dropdown>
      </Menu>
    </div>
  );
};

function mediaRouteOf(job: TranslationHistoryJob): string | null {
  return typeof job.media_route === "string" && job.media_route.startsWith("/")
    ? job.media_route
    : null;
}

function mediaLinkLabel(route: string): string {
  if (route.startsWith("/movies/")) {
    return "Open movie";
  }
  if (route.startsWith("/series/")) {
    return "Open series";
  }
  return "Open media";
}

const MediaLink: FunctionComponent<{
  to: string;
  label: string;
  size?: string;
}> = ({ to, label, size = "xs" }) => {
  const inRouter = useInRouterContext();
  if (inRouter) {
    return (
      <Anchor
        component={Link}
        to={to}
        size={size}
        fw={size === "sm" ? 600 : undefined}
      >
        {label}
      </Anchor>
    );
  }
  return (
    <Anchor href={to} size={size} fw={size === "sm" ? 600 : undefined}>
      {label}
    </Anchor>
  );
};

const ActiveJobCard: FunctionComponent<{
  job: TranslationHistoryJob;
  state: TranslationState;
  selectedJobId?: string | null;
}> = ({ job, state, selectedJobId }) => {
  const isSelected =
    Boolean(selectedJobId) &&
    (selectedJobId === job.job_id || selectedJobId === String(job.id));
  const cardRef = useRef<HTMLLIElement | null>(null);
  const [stopping, setStopping] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const retryMutation = useRetryTranslationJob();

  useEffect(() => {
    if (isSelected) {
      const reduceMotion = window.matchMedia?.(
        "(prefers-reduced-motion: reduce)",
      ).matches;
      cardRef.current?.scrollIntoView?.({
        block: "nearest",
        behavior: reduceMotion ? "auto" : "smooth",
      });
    }
  }, [isSelected]);

  const engine = state.instances.find(
    (item) => item.id === job.engine_instance_id,
  );
  const status = JOB_STATUS[job.status] ?? {
    tone: "neutral" as const,
    label: job.status,
  };
  const used = job.connections.filter((item) => item.batches > 0);
  const lastConn = job.connections[job.connections.length - 1];
  const main = used[used.length - 1] ?? lastConn;
  const pass = otherBackendsFor(
    state,
    job.engine_instance_id,
    lastConn?.connection_id ?? main?.connection_id,
  );
  const pair = `${language(job.source_language)} to ${language(job.target_language)}`;
  const totalTokens = job.input_tokens + job.output_tokens;
  const totalBatches = job.connections.reduce(
    (sum, item) => sum + item.batches,
    0,
  );
  const pct = livePercent(job.live);
  const indeterminate = pct === null || pct === 0;
  const queueJobId = job.live?.queue_job_id ?? null;
  const liveMessage = job.live?.progress_message || "";
  const statusLine =
    liveMessage ||
    liveLineSummary(job.live, totalBatches) ||
    "Starting translation";
  const progressValueText =
    job.live && job.live.progress_max > 0
      ? `${job.live.progress_value.toLocaleString("en-US")} of ${job.live.progress_max.toLocaleString("en-US")} lines`
      : "Starting";
  const batchNote =
    totalBatches > 0
      ? `${totalBatches} ${totalBatches === 1 ? "batch" : "batches"} done`
      : "";
  const titleLabel = job.media_title || "Untitled";
  const mediaRoute = mediaRouteOf(job);
  const engineLabel = engine
    ? engineName(engine)
    : (job.plugin_id ?? "Unknown");
  const rateText = tokenRate(jobTokenRate(job));
  const elapsedLabel = jobDurationLabel(job);

  const handleStop = async () => {
    if (queueJobId == null || stopping) {
      return;
    }
    setStopping(true);
    setActionError(null);
    try {
      await api.system.actionOnJobs(queueJobId, "cancel");
      void queryClient.invalidateQueries({
        queryKey: [QueryKeys.Translation, "history"],
      });
      void queryClient.invalidateQueries({
        queryKey: [QueryKeys.System, QueryKeys.Jobs],
      });
    } catch (error) {
      setActionError(
        actionErrorMessage(error, "Could not stop this translation."),
      );
    } finally {
      setStopping(false);
    }
  };

  const handlePass = async (connectionId: number) => {
    setActionError(null);
    try {
      await retryMutation.mutateAsync({
        jobId: job.job_id,
        connectionId,
      });
    } catch (error) {
      setActionError(
        actionErrorMessage(
          error,
          "Could not switch this job to another back end.",
        ),
      );
    }
  };

  return (
    <li
      ref={cardRef}
      className={styles.activeCard}
      data-selected={isSelected ? "true" : undefined}
    >
      <div className={styles.activeHead}>
        <div className={styles.activeTitle}>
          <h3 className={styles.activeTitleText}>
            {mediaRoute ? (
              <MediaLink to={mediaRoute} label={titleLabel} size="sm" />
            ) : (
              titleLabel
            )}
          </h3>
          <div className={styles.activeMeta}>
            {job.source_label ? `${pair}: ${job.source_label}` : pair}
          </div>
        </div>
        <div className={styles.activeRight}>
          {pct !== null && (
            <span className={styles.activeRightMetric}>{`${pct}%`}</span>
          )}
          {rateText && (
            <span className={styles.activeRightMetric}>{rateText}</span>
          )}
          {job.started_at && (
            <span className={styles.activeRightTime}>
              {`started ${formatRelativeTime(job.started_at)}`}
            </span>
          )}
          <StatusBadge tone={status.tone} label={status.label} />
          <PassBackendControl
            engine={pass.engine}
            next={pass.next}
            others={pass.others}
            busy={retryMutation.isPending}
            disabled={stopping}
            onPass={(connectionId) => void handlePass(connectionId)}
          />
          {queueJobId != null && (
            <Button
              size="compact-xs"
              variant="subtle"
              color="red"
              loading={stopping}
              disabled={retryMutation.isPending}
              leftSection={<FontAwesomeIcon icon={faStop} size="xs" />}
              onClick={() => void handleStop()}
            >
              Stop
            </Button>
          )}
        </div>
      </div>
      {actionError && <div className={styles.actionError}>{actionError}</div>}

      <div className={styles.activeProgress}>
        <Progress
          value={indeterminate ? 100 : pct}
          striped={indeterminate}
          animated
          size="sm"
          className={indeterminate ? styles.indeterminateProgress : undefined}
          aria-label="Translation progress"
        />
        <span className={styles.jobProgressText}>{statusLine}</span>
      </div>

      <div className={styles.activeFacts}>
        <div className={styles.activeFact}>
          <span className={styles.activeFactLabel}>Back end</span>
          <span className={styles.activeFactValue}>
            {main
              ? connectionTypeLabel(
                  engine,
                  main.backend_type,
                  main.connection_id,
                )
              : engineLabel}
          </span>
          <span className={styles.activeFactSub}>
            {main?.models.join(", ") || "Waiting for model"}
          </span>
        </div>
        <div className={styles.activeFact}>
          <span className={styles.activeFactLabel}>Progress</span>
          <span className={styles.activeFactValue}>{progressValueText}</span>
          {batchNote && (
            <span className={styles.activeFactSub}>{batchNote}</span>
          )}
        </div>
        <div className={styles.activeFact}>
          <span className={styles.activeFactLabel}>Tokens</span>
          <span className={styles.activeFactValue}>
            {totalTokens.toLocaleString("en-US")}
          </span>
        </div>
        <div className={styles.activeFact}>
          <span className={styles.activeFactLabel}>Speed</span>
          <span className={styles.activeFactValue}>
            {rateText || "Measuring"}
          </span>
          {elapsedLabel && (
            <span className={styles.activeFactSub}>
              {`${elapsedLabel} elapsed`}
            </span>
          )}
        </div>
        <div className={styles.activeFact}>
          <span className={styles.activeFactLabel}>Cost</span>
          <span className={styles.activeFactValue}>{money(job.cost)}</span>
        </div>
        <div className={styles.activeFact}>
          <span className={styles.activeFactLabel}>Engine</span>
          <span className={styles.activeFactValue}>
            {`${engineLabel}${job.plugin_version ? ` v${job.plugin_version}` : ""}`}
          </span>
          {queueJobId != null && (
            <span className={styles.activeFactSub}>
              {`Queue job #${queueJobId}`}
            </span>
          )}
        </div>
      </div>

      {(job.connections.length > 1 || job.failovers > 0) && (
        <div className={styles.activeFailovers}>
          {job.connections.map((item, index) => {
            const itemTokens = item.input_tokens + item.output_tokens;
            const label = connectionTypeLabel(
              engine,
              item.backend_type,
              item.connection_id,
            );
            const modelText = item.models.join(", ") || "No model recorded";
            const itemRate = tokenRate(item.tokens_per_second);
            const outcomeText = item.failed_over
              ? `Handed over to next back end${item.last_error_class ? ` (${item.last_error_class})` : ""}`
              : `${item.batches} ${item.batches === 1 ? "batch" : "batches"}, ${itemTokens.toLocaleString("en-US")} tokens${itemRate ? `, ${itemRate}` : ""}, ${money(item.cost)}`;
            return (
              <div key={index} className={styles.activeFailoverRow}>
                <span>{`${label}: ${modelText}`}</span>
                <span>{outcomeText}</span>
              </div>
            );
          })}
        </div>
      )}
    </li>
  );
};

const JobRow: FunctionComponent<{
  job: TranslationHistoryJob;
  state: TranslationState;
  selectedJobId?: string | null;
}> = ({ job, state, selectedJobId }) => {
  const isSelected =
    Boolean(selectedJobId) &&
    (selectedJobId === job.job_id || selectedJobId === String(job.id));
  const [open, setOpen] = useState(isSelected);
  const [actionError, setActionError] = useState<string | null>(null);
  const retryMutation = useRetryTranslationJob();
  const cancelMutation = useCancelTranslationJob();
  const rowRef = useRef<HTMLLIElement | null>(null);
  const detailId = useId();

  useEffect(() => {
    if (isSelected) {
      setOpen(true);
      const reduceMotion = window.matchMedia?.(
        "(prefers-reduced-motion: reduce)",
      ).matches;
      rowRef.current?.scrollIntoView?.({
        block: "nearest",
        behavior: reduceMotion ? "auto" : "smooth",
      });
    }
  }, [isSelected]);

  const engine = state.instances.find(
    (item) => item.id === job.engine_instance_id,
  );
  // A back end that still exists goes by the name the Engine tab gives it.
  const typeLabel = (type: string, connectionId: number | null = null) => {
    const current = engine?.connections.find(
      (item) => item.id === connectionId,
    );
    return current && engine
      ? backendLabel(engine, current)
      : (engine?.schema?.backend_types[type]?.label ?? type);
  };
  const status = JOB_STATUS[job.status] ?? {
    tone: "neutral" as const,
    label: job.status,
  };
  const used = job.connections.filter((item) => item.batches > 0);
  const main = used[used.length - 1] ?? job.connections[0];
  const when = job.finished_at ?? job.started_at;
  const pair = `${language(job.source_language)} to ${language(job.target_language)}`;
  const totalTokens = job.input_tokens + job.output_tokens;
  const totalBatches = job.connections.reduce(
    (sum, item) => sum + item.batches,
    0,
  );
  const pct = livePercent(job.live);
  const lineSummary = liveLineSummary(job.live, totalBatches);
  const liveMessage = job.live?.progress_message || "";
  const rowProgressText = liveMessage || lineSummary;
  const finishedText = formatAbsoluteTime(job.finished_at);
  const duration = jobDurationLabel(job);
  const rateText = tokenRate(jobTokenRate(job));
  const mediaRoute = mediaRouteOf(job);
  const lastConn = job.connections[job.connections.length - 1];
  const pass = otherBackendsFor(
    state,
    job.engine_instance_id,
    lastConn?.connection_id ?? main?.connection_id,
  );
  const showRetryActions =
    job.status !== "running" &&
    job.status !== "completed" &&
    job.can_retry !== false;
  const actionBusy = retryMutation.isPending || cancelMutation.isPending;

  const handleRetry = async (connectionId?: number) => {
    setActionError(null);
    try {
      await retryMutation.mutateAsync({
        jobId: job.job_id,
        mode: connectionId != null ? undefined : "same",
        connectionId,
      });
    } catch (error) {
      setActionError(
        actionErrorMessage(error, "Could not retry this translation."),
      );
    }
  };

  const handleCancel = async () => {
    setActionError(null);
    try {
      await cancelMutation.mutateAsync(job.job_id);
    } catch (error) {
      setActionError(
        actionErrorMessage(error, "Could not cancel this waiting retry."),
      );
    }
  };

  return (
    <li
      ref={rowRef}
      className={styles.job}
      data-selected={isSelected ? "true" : undefined}
    >
      <button
        type="button"
        className={styles.jobButton}
        aria-expanded={open}
        // The detail exists only while the row is open: closed, there is nothing to point at.
        aria-controls={open ? detailId : undefined}
        onClick={() => setOpen((value) => !value)}
      >
        <span className={styles.jobTitle}>
          {job.media_title || "Untitled"}
          <span className={styles.jobSub}>
            {pair}
            {when
              ? `, ${job.finished_at ? "" : "started "}${formatRelativeTime(when)}`
              : ""}
            <span className={styles.narrow}>
              {`, ${money(job.cost)}${rateText ? `, ${rateText}` : ""}`}
            </span>
          </span>
          {job.status === "running" && rowProgressText && (
            <span className={styles.jobSub}>{rowProgressText}</span>
          )}
          {job.status === "running" && pct !== null && (
            <Progress value={pct} size={4} mt={4} aria-label="Job progress" />
          )}
        </span>
        <span className={`${styles.jobCell} ${styles.wide}`}>
          {main ? (
            <>
              {typeLabel(main.backend_type, main.connection_id)}
              <span className={styles.jobSub}>
                {main.models.join(", ") || "No model recorded"}
              </span>
            </>
          ) : (
            (engine && engineName(engine)) || "No back end used"
          )}
        </span>
        <span className={`${styles.jobNumber} ${styles.wide}`}>
          {tokens(totalTokens)}
        </span>
        <span className={`${styles.jobNumber} ${styles.wide}`}>
          {rateText || "-"}
        </span>
        <span className={`${styles.jobNumber} ${styles.wide}`}>
          {money(job.cost)}
        </span>
        <span className={styles.jobStatus}>
          <StatusBadge tone={status.tone} label={status.label} />
        </span>
        <FontAwesomeIcon
          icon={faChevronRight}
          className={`${styles.jobChevron} ${styles.wide}`}
        />
      </button>
      {open && (
        <div className={styles.jobDetail} id={detailId}>
          <dl>
            {job.status === "running" && (job.live || lineSummary) && (
              <>
                <dt>Progress</dt>
                <dd>
                  <div className={styles.jobProgress}>
                    {pct !== null && (
                      <Progress
                        value={pct}
                        size="sm"
                        aria-label="Translation progress"
                      />
                    )}
                    <span className={styles.jobProgressText}>
                      {[lineSummary, liveMessage].filter(Boolean).join(", ") ||
                        "Running"}
                    </span>
                  </div>
                </dd>
              </>
            )}
            {job.source_label && (
              <>
                <dt>Source</dt>
                <dd>{job.source_label}</dd>
              </>
            )}
            <dt>Languages</dt>
            <dd>{pair}</dd>
            <dt>Engine</dt>
            <dd>
              {engine ? engineName(engine) : (job.plugin_id ?? "Unknown")}
              {job.plugin_version ? ` v${job.plugin_version}` : ""}
            </dd>
            <dt>Started</dt>
            <dd>
              {formatAbsoluteTime(job.started_at) || "Not recorded"}
              {job.status === "running" && job.started_at
                ? ` (${formatRelativeTime(job.started_at)})`
                : ""}
            </dd>
            {finishedText && (
              <>
                <dt>Finished</dt>
                <dd>
                  {finishedText}
                  {duration
                    ? ` (${duration}${job.connections.length > 1 ? " active" : ""})`
                    : ""}
                </dd>
              </>
            )}
            {rateText && (
              <>
                <dt>Speed</dt>
                <dd>{rateText}</dd>
              </>
            )}
            <dt>Cost</dt>
            <dd>
              {money(job.cost)} for {totalTokens.toLocaleString("en-US")} tokens
            </dd>
            {job.connections.map((item, index) => {
              const itemTokens = item.input_tokens + item.output_tokens;
              const batchText =
                item.batches > 0
                  ? `${item.batches} ${item.batches === 1 ? "batch" : "batches"}`
                  : job.status === "running"
                    ? "in progress"
                    : "0 batches";
              const tokenText =
                itemTokens > 0
                  ? `, ${itemTokens.toLocaleString("en-US")} tokens`
                  : "";
              const itemRate = tokenRate(item.tokens_per_second);
              const itemRateText = itemRate ? `, ${itemRate}` : "";
              return (
                <div key={index} style={{ display: "contents" }}>
                  <dt>{typeLabel(item.backend_type, item.connection_id)}</dt>
                  <dd>
                    {item.models.join(", ") || "No model recorded"}
                    {`, ${batchText}${tokenText}${itemRateText}, ${money(item.cost)}`}
                    {item.failed_over
                      ? `. Handed over to the next back end${
                          item.last_error_class
                            ? ` (${item.last_error_class})`
                            : ""
                        }.`
                      : ""}
                  </dd>
                </div>
              );
            })}
            {job.failovers > 0 && (
              <>
                <dt>Failovers</dt>
                <dd>{job.failovers}</dd>
              </>
            )}
            {job.live?.queue_job_id != null && (
              <>
                <dt>Queue job</dt>
                <dd>{`#${job.live.queue_job_id}`}</dd>
              </>
            )}
            {mediaRoute && (
              <>
                <dt>Media</dt>
                <dd>
                  <MediaLink
                    to={mediaRoute}
                    label={mediaLinkLabel(mediaRoute)}
                  />
                </dd>
              </>
            )}
            {job.declined_reason && (
              <>
                <dt>Declined</dt>
                <dd>{job.declined_reason}</dd>
              </>
            )}
            {(job.error_class || job.error_detail) && (
              <>
                <dt>Error</dt>
                <dd className={styles.error}>
                  {job.error_detail || job.error_class}
                  {job.error_detail && job.error_class
                    ? ` (${job.error_class})`
                    : ""}
                </dd>
              </>
            )}
          </dl>
          {showRetryActions && (
            <div className={styles.jobDetailActions}>
              <Button
                size="compact-xs"
                variant="default"
                loading={retryMutation.isPending}
                disabled={actionBusy}
                leftSection={<FontAwesomeIcon icon={faRotateRight} size="xs" />}
                onClick={() => void handleRetry()}
              >
                Retry
              </Button>
              <PassBackendControl
                engine={pass.engine}
                next={pass.next}
                others={pass.others}
                busy={retryMutation.isPending}
                disabled={actionBusy}
                onPass={(connectionId) => void handleRetry(connectionId)}
              />
              {job.status === "awaiting_retry" && (
                <Button
                  size="compact-xs"
                  variant="subtle"
                  color="red"
                  loading={cancelMutation.isPending}
                  disabled={actionBusy}
                  leftSection={<FontAwesomeIcon icon={faXmark} size="xs" />}
                  onClick={() => void handleCancel()}
                >
                  Cancel retry
                </Button>
              )}
              {actionError && (
                <span className={styles.actionError}>{actionError}</span>
              )}
            </div>
          )}
        </div>
      )}
    </li>
  );
};

const WaitingRow: FunctionComponent<{
  item: TranslationQueuedJob;
  index: number;
  state: TranslationState;
}> = ({ item, index, state }) => {
  const [actionError, setActionError] = useState<string | null>(null);
  const retryMutation = useRetryTranslationJob();
  const cancelMutation = useCancelTranslationJob();
  const pass = otherBackendsFor(
    state,
    item.engine_instance_id,
    item.last_connection_id,
  );
  const busy = retryMutation.isPending || cancelMutation.isPending;

  const handleRetry = async (connectionId?: number) => {
    setActionError(null);
    try {
      await retryMutation.mutateAsync({
        jobId: item.job_id,
        mode: connectionId != null ? undefined : "same",
        connectionId,
      });
    } catch (error) {
      setActionError(
        actionErrorMessage(error, "Could not queue this waiting translation."),
      );
    }
  };

  const handleCancel = async () => {
    setActionError(null);
    try {
      await cancelMutation.mutateAsync(item.job_id);
    } catch (error) {
      setActionError(
        actionErrorMessage(error, "Could not cancel this queued translation."),
      );
    }
  };

  return (
    <li className={styles.waiting}>
      <span className={styles.position} aria-hidden="true">
        {index + 1}
      </span>
      <span className={styles.jobTitle}>
        {item.media_title || "Untitled"}
        <span className={styles.jobSub}>
          {`${language(item.source_language)} to ${language(item.target_language)}`}
          {item.queued_at
            ? `, queued ${formatRelativeTime(item.queued_at)}`
            : ""}
        </span>
        {actionError && (
          <span className={styles.actionError}>{actionError}</span>
        )}
      </span>
      <div className={styles.waitingRight}>
        <div className={styles.waitingActions}>
          {item.status === "awaiting_retry" && item.can_retry !== false && (
            <Button
              size="compact-xs"
              variant="default"
              loading={retryMutation.isPending}
              disabled={busy}
              leftSection={<FontAwesomeIcon icon={faRotateRight} size="xs" />}
              onClick={() => void handleRetry()}
            >
              Retry
            </Button>
          )}
          <PassBackendControl
            engine={pass.engine}
            next={pass.next}
            others={pass.others}
            busy={retryMutation.isPending}
            disabled={busy}
            onPass={(connectionId) => void handleRetry(connectionId)}
          />
          <Button
            size="compact-xs"
            variant="subtle"
            color="red"
            loading={cancelMutation.isPending}
            disabled={busy}
            leftSection={<FontAwesomeIcon icon={faXmark} size="xs" />}
            onClick={() => void handleCancel()}
          >
            Cancel
          </Button>
        </div>
        <StatusBadge
          tone={item.status === "awaiting_retry" ? "warning" : "neutral"}
          label={
            item.status === "awaiting_retry" ? "Waiting to retry" : "Queued"
          }
        />
      </div>
    </li>
  );
};

/**
 * A list that could not be loaded, or could not be updated. It says which, and offers the way to ask
 * again: a section that is simply missing would read as "nothing is running".
 */
const LoadProblem: FunctionComponent<{
  /** The list, as the sentence starts: "The running jobs". */
  what: string;
  /** Rows from an earlier load are still shown. */
  stale: boolean;
  busy: boolean;
  onRetry: () => void;
}> = ({ what, stale, busy, onRetry }) => (
  <div className={styles.loadProblem} role="alert">
    <span>
      {stale
        ? `${what} could not be updated. What is listed may be out of date.`
        : `${what} could not be loaded.`}
    </span>
    <Button
      size="compact-xs"
      variant="default"
      loading={busy}
      onClick={onRetry}
    >
      Try again
    </Button>
  </div>
);

const JobList: FunctionComponent<{
  jobs: TranslationHistoryJob[];
  state: TranslationState;
  label: string;
  /** The rows come from an earlier load that could not be updated. */
  stale?: boolean;
  selectedJobId?: string | null;
}> = ({ jobs, state, label, stale = false, selectedJobId }) => (
  <>
    <div className={styles.jobsHead} aria-hidden="true">
      <span>Subtitle</span>
      <span>Back end</span>
      <span className={styles.right}>Tokens</span>
      <span className={styles.right}>Speed</span>
      <span className={styles.right}>Cost</span>
      <span className={styles.right}>Status</span>
      <span />
    </div>
    <ul className={styles.jobs} aria-label={label} data-stale={stale}>
      {jobs.map((job) => (
        <JobRow
          key={job.id}
          job={job}
          state={state}
          selectedJobId={selectedJobId}
        />
      ))}
    </ul>
  </>
);

function matchesHistoryQuery(
  job: TranslationHistoryJob,
  state: TranslationState,
  query: string,
): boolean {
  const term = query.trim().toLowerCase();
  if (!term) {
    return true;
  }
  const engine = state.instances.find(
    (item) => item.id === job.engine_instance_id,
  );
  const fields: string[] = [
    job.media_title || "",
    job.source_label || "",
    language(job.source_language),
    language(job.target_language),
    job.error_class || "",
    job.error_detail || "",
    engine ? engineName(engine) : (job.plugin_id ?? ""),
  ];
  for (const item of job.connections) {
    fields.push(item.backend_type);
    fields.push(
      connectionTypeLabel(engine, item.backend_type, item.connection_id),
    );
    fields.push(...item.models);
  }
  return fields.some((value) => value.toLowerCase().includes(term));
}

/** What is being translated now, and what was: each job with its back end, tokens, cost and outcome. */
const ActivityPanel: FunctionComponent<{
  state: TranslationState;
  /** The tab is the one on screen. A hidden tab keeps what it has and stops asking for more. */
  active?: boolean;
  /** Whether the server lists the jobs that have not started yet. */
  canQueue?: boolean;
  /** Optional job id or history row id from `?job=` to expand and focus. */
  selectedJobId?: string | null;
  /** Switch directly to the Engine tab when helping the user get started. */
  onOpenEngine?: () => void;
}> = ({
  state,
  active = true,
  canQueue = false,
  selectedJobId,
  onOpenEngine,
}) => {
  const [filter, setFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [length, setLength] = useState(PAGE);
  const [bulkActionError, setBulkActionError] = useState<string | null>(null);
  const bulkCancelMutation = useBulkCancelTranslationJobs();
  const bulkRetryMutation = useBulkRetryTranslationJobs();
  const running = useTranslationHistory("running", PAGE, active ? 2000 : false);
  const history = useTranslationHistory(
    filter === "all" ? null : filter,
    length,
    active ? 30_000 : false,
  );
  const queue = useTranslationQueue(canQueue, active);
  const waiting = queue.data?.data ?? [];
  const now = running.data?.data ?? [];
  const runningSig = running.data
    ? now.map((item) => item.job_id).join(",")
    : null;
  const waitingSig = queue.data
    ? waiting.map((item) => `${item.job_id}:${item.status}`).join(",")
    : null;
  const prevRunningSig = useRef<string | null>(null);
  const prevWaitingSig = useRef<string | null>(null);

  useEffect(() => {
    if (runningSig === null) {
      return;
    }
    if (
      prevRunningSig.current !== null &&
      prevRunningSig.current !== runningSig
    ) {
      void queryClient.invalidateQueries({
        queryKey: [QueryKeys.Translation, "history"],
      });
      void queryClient.invalidateQueries({
        queryKey: [QueryKeys.Translation, "queue"],
      });
      void queryClient.invalidateQueries({
        queryKey: [QueryKeys.Translation, "summary"],
      });
    }
    prevRunningSig.current = runningSig;
  }, [runningSig]);

  useEffect(() => {
    if (waitingSig === null) {
      return;
    }
    if (
      prevWaitingSig.current !== null &&
      prevWaitingSig.current !== waitingSig
    ) {
      void queryClient.invalidateQueries({
        queryKey: [QueryKeys.Translation, "history"],
      });
      void queryClient.invalidateQueries({
        queryKey: [QueryKeys.Translation, "summary"],
      });
    }
    prevWaitingSig.current = waitingSig;
  }, [waitingSig]);

  // A running job is shown once, in the section above.
  const past = (history.data?.data ?? []).filter(
    (job) => job.status !== "running",
  );
  const visiblePast = past.filter((job) =>
    matchesHistoryQuery(job, state, search),
  );
  const total = history.data?.total ?? 0;
  const waitingTotal = queue.data?.total ?? waiting.length;
  const hasAwaitingRetry = waiting.some(
    (item) => item.status === "awaiting_retry",
  );
  const bulkBusy = bulkCancelMutation.isPending || bulkRetryMutation.isPending;

  const handleBulkRetry = async () => {
    setBulkActionError(null);
    try {
      await bulkRetryMutation.mutateAsync({ scope: "awaiting_retry" });
    } catch (error) {
      setBulkActionError(
        actionErrorMessage(error, "Could not retry waiting translations."),
      );
    }
  };

  const handleBulkCancel = async () => {
    setBulkActionError(null);
    try {
      await bulkCancelMutation.mutateAsync({ scope: "waiting" });
    } catch (error) {
      setBulkActionError(
        actionErrorMessage(error, "Could not cancel waiting translations."),
      );
    }
  };

  return (
    <div>
      {(now.length > 0 || running.isError) && (
        <section className={styles.section}>
          <div className={styles.sectionHead}>
            <h2 className={styles.sectionTitle}>Translating now</h2>
            {now.length > 0 && (
              <span className={styles.sectionCount}>
                {`${now.length} active`}
              </span>
            )}
          </div>
          {running.isError && (
            <LoadProblem
              what="The running jobs"
              stale={now.length > 0}
              busy={running.isFetching}
              onRetry={() => void running.refetch()}
            />
          )}
          {now.length > 0 && (
            <ul
              className={styles.activeList}
              aria-label="Translating now"
              data-stale={running.isError}
            >
              {now.map((item) => (
                <ActiveJobCard
                  key={item.id}
                  job={item}
                  state={state}
                  selectedJobId={selectedJobId}
                />
              ))}
            </ul>
          )}
        </section>
      )}

      {(waiting.length > 0 || queue.isError) && (
        <section className={styles.section}>
          <div className={styles.sectionHead}>
            <h2 className={styles.sectionTitle}>Waiting</h2>
            {waiting.length > 0 && (
              <div className={styles.historyControls}>
                <span className={styles.sectionCount}>
                  {`${waitingTotal.toLocaleString("en-US")} queued`}
                </span>
                {hasAwaitingRetry && (
                  <Button
                    size="compact-xs"
                    variant="default"
                    loading={bulkRetryMutation.isPending}
                    disabled={bulkBusy}
                    leftSection={
                      <FontAwesomeIcon icon={faRotateRight} size="xs" />
                    }
                    onClick={() => void handleBulkRetry()}
                  >
                    Retry waiting
                  </Button>
                )}
                <Button
                  size="compact-xs"
                  variant="subtle"
                  color="red"
                  loading={bulkCancelMutation.isPending}
                  disabled={bulkBusy}
                  leftSection={<FontAwesomeIcon icon={faXmark} size="xs" />}
                  onClick={() => void handleBulkCancel()}
                >
                  Cancel all waiting
                </Button>
              </div>
            )}
          </div>
          {bulkActionError && (
            <p className={styles.actionError} role="alert">
              {bulkActionError}
            </p>
          )}
          {queue.isError && (
            <LoadProblem
              what="The waiting jobs"
              stale={waiting.length > 0}
              busy={queue.isFetching}
              onRetry={() => void queue.refetch()}
            />
          )}
          <ul
            className={styles.jobs}
            aria-label="Waiting"
            data-stale={queue.isError}
            hidden={waiting.length === 0}
          >
            {waiting.map((item, index) => (
              <WaitingRow
                key={item.job_id}
                item={item}
                index={index}
                state={state}
              />
            ))}
          </ul>
          {(queue.data?.total ?? 0) > waiting.length && (
            <p className={styles.sectionHint}>
              {`And ${(queue.data?.total ?? 0) - waiting.length} more.`}
            </p>
          )}
        </section>
      )}

      <section className={styles.section}>
        <div className={styles.sectionHead}>
          <h2 className={styles.sectionTitle}>History</h2>
          <div className={styles.historyControls}>
            {(past.length > 0 || search.length > 0) && (
              <TextInput
                size="xs"
                value={search}
                onChange={(event) => setSearch(event.currentTarget.value)}
                placeholder="Filter by title, back end, or model"
                aria-label="Filter history"
                leftSection={
                  <FontAwesomeIcon icon={faMagnifyingGlass} size="xs" />
                }
              />
            )}
            <SegmentedControl
              size="xs"
              aria-label="Show"
              data={FILTERS}
              value={filter}
              onChange={(next) => {
                setFilter(next);
                setLength(PAGE);
              }}
            />
          </div>
        </div>
        {history.isLoading ? (
          <div aria-busy="true" style={{ display: "grid", gap: 8 }}>
            {[0, 1, 2, 3].map((item) => (
              <Skeleton key={item} height={44} radius="sm" />
            ))}
          </div>
        ) : (
          <>
            {/* A failed load is said first, whatever is under it: rows, or an answer that there are none. */}
            {history.isError && (
              <LoadProblem
                what="The history"
                stale={history.data !== undefined}
                busy={history.isFetching}
                onRetry={() => void history.refetch()}
              />
            )}
            {history.data !== undefined &&
              visiblePast.length === 0 &&
              (filter === "all" && !search.trim() ? (
                <EmptyState
                  icon={faLanguage}
                  title="Nothing has been translated yet"
                  body="Translated subtitles show up here, each with the back end that did it and what it cost."
                  action={
                    state.engine == null && onOpenEngine ? (
                      <Button
                        variant="default"
                        size="xs"
                        onClick={onOpenEngine}
                      >
                        Open Engine setup
                      </Button>
                    ) : undefined
                  }
                />
              ) : (
                <div className={styles.quiet}>No jobs match this filter.</div>
              ))}
            {visiblePast.length > 0 && (
              <>
                <JobList
                  jobs={visiblePast}
                  state={state}
                  label="History"
                  stale={history.isError}
                  selectedJobId={selectedJobId}
                />
                {total > length && length < MOST && !search.trim() && (
                  <Button
                    mt="md"
                    variant="default"
                    loading={history.isFetching}
                    onClick={() =>
                      setLength((value) => Math.min(value + PAGE, MOST))
                    }
                  >
                    Show more
                  </Button>
                )}
                {total > MOST && length >= MOST && !search.trim() && (
                  <p className={styles.sectionHint}>
                    Showing the newest {MOST} of {total.toLocaleString("en-US")}{" "}
                    jobs.
                  </p>
                )}
              </>
            )}
          </>
        )}
      </section>
    </div>
  );
};

export default ActivityPanel;

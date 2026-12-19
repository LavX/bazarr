import { FunctionComponent, useEffect, useRef, useState } from "react";
import {
  Alert,
  Button,
  Group,
  Modal,
  Progress,
  Skeleton,
  Stack,
  Text,
} from "@mantine/core";
import { showNotification } from "@mantine/notifications";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CONSENT,
  usePluginApplyUpdate,
  usePluginInstall,
  usePluginInstallation,
  usePluginInstallConsent,
  usePluginInstallLocal,
  usePluginLocalInstallConsent,
  usePluginRollback,
  usePluginRollbackPreview,
  usePluginUpdateConsent,
} from "@/apis/hooks/plugins";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import type { PluginRollbackResult } from "@/apis/raw/plugins";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import { notification } from "@/modules/notification";
import { InstallSummary, PluginCostCaps } from "./InstallSummary";
import { consentChanged, needsPassword, reasonOf } from "./refusal";
import { installedFacts, UpdateDelta } from "./UpdateDelta";
import styles from "./PluginConsent.module.scss";

/**
 * What the dialog is asked about: one plugin and one action. An install names the catalog entry it
 * would install. An update names only the plugin, because the server knows which release it moves to.
 */
export type PluginConsentTarget =
  | {
      action: "install";
      pluginId: string;
      name?: string;
      source: string;
      version: string;
      /** The kind of the plugin, when the caller knows it. A subtitle provider whose closure adds no other kind installs without the dialog. */
      kind?: string;
      /**
       * How the action is worded to the person. A new release of an installed plugin is sent as an install
       * of that release, and a caller that does so says "update", so every prompt and failure does too.
       */
      wording?: "install" | "update";
    }
  | {
      action: "install_local";
      pluginId: string;
      name?: string;
      file: File;
    }
  | { action: "update"; pluginId: string; name?: string }
  | {
      action: "rollback";
      pluginId: string;
      name?: string;
      /** The previous version the card offered. The fresh preview may change it. */
      version: string;
    };

export interface PluginConsentProps {
  /** What is being asked, or null while nothing is. */
  target: PluginConsentTarget | null;
  onClose: () => void;
  /** Called once the install or the update has finished, before the dialog closes. */
  onDone?: (target: PluginConsentTarget) => void;
  /** Called when the dialog has finished closing, for a page that has to put focus somewhere itself. */
  onClosed?: () => void;
  /** The spending caps to show for an AI engine. Left out, no spending line is shown. */
  costCaps?: PluginCostCaps;
  /** Use the same consent and password gate when an install belongs to another setting. */
  onInstall?: (digest: string) => Promise<void>;
  /** Optional progress suffix shown in the modal title during sequential installs, e.g. "1 of 3". */
  stepLabel?: string;
  /** Whether more plugins remain after this one in a sequential install queue. */
  hasMoreInQueue?: boolean;
  /** Called when an install/update/rollback attempt fails inside the dialog. */
  onError?: (target: PluginConsentTarget, message: string) => void;
  /** Called to stop the entire sequential install queue from inside the dialog. */
  onStopQueue?: () => void;
}

/** How a target is worded to the person: its own action, unless the caller said otherwise. */
export function wordingOf(
  target: PluginConsentTarget,
): "install" | "update" | "roll back" {
  if (target.action === "install") {
    return target.wording ?? "install";
  }
  if (target.action === "install_local") {
    return "install";
  }
  return target.action === "rollback" ? "roll back" : "update";
}

const FAILED = {
  install:
    "The install did not finish. Check the Activity tab of the Plugin Hub for the reason.",
  update:
    "The update did not finish. Check the Activity tab of the Plugin Hub for the reason.",
  "roll back":
    "The roll back did not finish. Try again or check the plugin log.",
} as const;

/**
 * The consent dialog for an install or an update. It shows what the server says the action adds and
 * sends the digest of exactly that set back with the request, so a set that changed in between is
 * refused rather than installed unseen. Nothing is sent before the person confirms.
 *
 * It needs no page around it: the Plugin Hub mounts it, and so can any page that offers an install.
 */
const PluginConsent: FunctionComponent<PluginConsentProps> = ({
  target,
  onClose,
  onDone,
  onClosed,
  costCaps,
  onInstall,
  stepLabel,
  hasMoreInQueue = false,
  onError,
  onStopQueue,
}) => {
  const client = useQueryClient();
  const runGated = useGatedAction();
  const [activeJobId, setActiveJobId] = useState<number | null>(null);
  const runIdRef = useRef(0);
  const onJobQueued = (jobId: number) => {
    setActiveJobId(jobId);
  };
  const install = usePluginInstall({ inlineErrors: true, onJobQueued });
  const installLocal = usePluginInstallLocal({
    inlineErrors: true,
    onJobQueued,
  });
  const applyUpdate = usePluginApplyUpdate({ inlineErrors: true, onJobQueued });
  const rollback = usePluginRollback();

  const jobsQuery = useQuery({
    queryKey: [QueryKeys.System, QueryKeys.Jobs],
    queryFn: () => withInlineErrors(() => api.system.jobs()),
    enabled: activeJobId !== null,
    refetchInterval: 1500,
    retry: false,
  });
  const activeJob =
    activeJobId !== null
      ? (jobsQuery.data ?? []).find((job) => job.job_id === activeJobId)
      : undefined;
  const activePercent =
    activeJob &&
    activeJob.is_progress &&
    Number.isFinite(activeJob.progress_max) &&
    activeJob.progress_max > 0 &&
    Number.isFinite(activeJob.progress_value)
      ? Math.max(
          0,
          Math.min(
            100,
            Math.round(
              (activeJob.progress_value / activeJob.progress_max) * 100,
            ),
          ),
        )
      : null;
  // The dialog keeps showing what it was asked about while it fades out.
  const shown = useRef(target);
  if (target) {
    shown.current = target;
  }
  const current = target ?? shown.current;
  const installing = target?.action === "install" ? target : null;
  const installingLocal = target?.action === "install_local" ? target : null;
  const updating = target?.action === "update" ? target : null;
  const rollingBack = target?.action === "rollback" ? target : null;
  const summaryQuery = usePluginInstallConsent(
    installing
      ? {
          source: installing.source,
          id: installing.pluginId,
          version: installing.version,
        }
      : null,
  );
  const localSummaryQuery = usePluginLocalInstallConsent(
    installingLocal?.file ?? null,
  );
  const deltaQuery = usePluginUpdateConsent(updating?.pluginId ?? null);
  const rollbackQuery = usePluginRollbackPreview(rollingBack?.pluginId ?? null);
  const installedQuery = usePluginInstallation(
    updating?.pluginId ?? rollingBack?.pluginId ?? null,
  );
  const query = installing
    ? summaryQuery
    : installingLocal
      ? localSummaryQuery
      : rollingBack
        ? rollbackQuery
        : deltaQuery;

  const [problem, setProblem] = useState("");
  // One flag for the whole run: the password question and the job. Until it is over the buttons stay
  // off, so a second request cannot start on top.
  const [busy, setBusy] = useState(false);
  const running = useRef(false);

  // Reset transient error/job state whenever the modal advances to a new target in a queue.
  const targetPluginId = target?.pluginId ?? null;
  useEffect(() => {
    setProblem("");
    setActiveJobId(null);
  }, [targetPluginId]);

  const reportLoadErrorIfNeeded = () => {
    if (target && query.isError) {
      const loadMessage =
        reasonOf(query.error) ||
        (rollingBack
          ? "The previous release could not be loaded, so this roll back cannot be confirmed yet."
          : "What this would add could not be loaded, so it cannot be agreed to yet.");
      onError?.(target, loadMessage);
    }
  };

  const close = () => {
    reportLoadErrorIfNeeded();
    setProblem("");
    setActiveJobId(null);
    onClose();
  };

  const stopQueue = () => {
    reportLoadErrorIfNeeded();
    setProblem("");
    setActiveJobId(null);
    onStopQueue?.();
  };

  const runInBackground = () => {
    runIdRef.current += 1;
    running.current = false;
    setBusy(false);
    close();
  };

  const summaryData = installing
    ? summaryQuery.data
    : installingLocal
      ? localSummaryQuery.data
      : undefined;
  const digest =
    installing || installingLocal
      ? summaryData?.digest
      : rollingBack
        ? rollbackQuery.data?.consent?.digest
        : deltaQuery.data?.digest;
  // What the person confirms is what is on screen: the set is shown only once everything it is drawn
  // from has arrived, and the buttons that agree to it wait for the same moment.
  const complete =
    !query.isPending &&
    !((updating || rollingBack) && installedQuery.isPending) &&
    !(rollingBack && installedQuery.isFetching);
  const rollbackPreview = rollbackQuery.data;
  const ready =
    !query.isError &&
    !query.isFetching &&
    complete &&
    (rollingBack
      ? Boolean(
          rollbackPreview?.previous_version &&
          rollbackPreview.confirmation_identity &&
          !rollbackPreview.blocked_reason &&
          (!rollbackPreview.consent ||
            (digest &&
              rollbackPreview.consent.plugin.to_version ===
                rollbackPreview.previous_version)),
        )
      : Boolean(digest));

  const run = async () => {
    if (!target || !ready || running.current) {
      return;
    }
    const thisRun = runIdRef.current + 1;
    runIdRef.current = thisRun;
    running.current = true;
    setBusy(true);
    setActiveJobId(null);
    setProblem("");
    let rollbackResult: PluginRollbackResult | undefined;
    const send = async () => {
      if (target.action === "rollback") {
        rollbackResult = await rollback.mutateAsync({
          id: target.pluginId,
          version: rollbackPreview!.previous_version!,
          // eslint-disable-next-line camelcase -- API transport field.
          confirmation_identity: rollbackPreview!.confirmation_identity!,
          ...(digest ? { consent: digest } : {}),
        });
        return;
      }
      if (!digest) {
        throw new Error("Review the consent before confirming.");
      }
      if (target.action === "install") {
        if (onInstall) {
          await onInstall(digest);
          return;
        }
        await install.mutateAsync({
          source: target.source,
          id: target.pluginId,
          version: target.version,
          consent: digest,
        });
      } else if (target.action === "install_local") {
        await installLocal.mutateAsync({
          file: target.file,
          consent: digest,
        });
      } else {
        await applyUpdate.mutateAsync({ id: target.pluginId, consent: digest });
      }
    };
    const action = `${wordingOf(target)} ${target.name ?? target.pluginId}`;
    try {
      // Installing runs code on this machine, so the server asks for the password first where a login
      // is set up. The gate asks before the request goes out.
      let confirmed: boolean;
      try {
        confirmed = await runGated(send, action);
      } catch (error) {
        if (!needsPassword(error)) {
          throw error;
        }
        // The server wanted a confirmation the page believed it still had: the gate asks now, and the
        // request goes out once more behind the answer.
        confirmed = await runGated(send, action);
      }
      if (!confirmed) {
        return;
      }
      if (rollbackResult) {
        const name = target.name ?? target.pluginId;
        showNotification(
          notification.info(
            rollbackResult.status === "activated"
              ? "Rolled back"
              : "Rollback awaiting restart",
            rollbackResult.status === "activated"
              ? `${name} v${rollbackResult.version} is now active.`
              : `${name} v${rollbackResult.version} is staged. Restart Bazarr+ when you are ready to activate it.`,
          ),
        );
      }
      onDone?.(target);
      if (runIdRef.current === thisRun) {
        close();
      }
    } catch (error) {
      if (runIdRef.current !== thisRun) {
        return;
      }
      // A refusal can come twice. An install is refused at the request with a 409. An update is
      // accepted and then refused by its job, and an install is checked again when its job starts.
      // Either way what was shown may no longer be what the action would add, so the set and its
      // digest are read again, and the person confirms what is shown next.
      void client.invalidateQueries({
        queryKey: [QueryKeys.Plugins, CONSENT],
      });
      if (consentChanged(error)) {
        const message =
          reasonOf(error) ||
          (rollingBack
            ? "The previous release or its access has changed. Review it again before confirming."
            : "What this would add has changed since it was shown to you. Review it again before you agree.");
        setProblem(message);
        onError?.(target, message);
        return;
      }
      const message = reasonOf(error) || FAILED[wordingOf(target)];
      setProblem(message);
      onError?.(target, message);
    } finally {
      if (runIdRef.current === thisRun) {
        running.current = false;
        setBusy(false);
        setActiveJobId(null);
      }
    }
  };

  const name = current?.name ?? current?.pluginId ?? "";
  const verb =
    current?.action === "rollback"
      ? "Roll back"
      : current && wordingOf(current) === "update"
        ? "Update"
        : "Install";
  const baseTitle = current ? `${verb} ${name}?` : "";
  const title =
    baseTitle && stepLabel ? `${baseTitle} (${stepLabel})` : baseTitle;

  return (
    <Modal
      opened={target !== null}
      onClose={busy ? () => undefined : close}
      withCloseButton={!busy}
      closeButtonProps={{ "aria-label": "Close" }}
      onExitTransitionEnd={onClosed}
      closeOnEscape={!busy}
      closeOnClickOutside={!busy}
      centered
      size="lg"
      // Focus starts on the heading, not on a button, so nothing is one keypress from agreeing.
      title={
        <span className={styles.heading} tabIndex={-1} data-autofocus>
          {title}
        </span>
      }
    >
      {target && (
        <Stack gap="md">
          {!complete ? (
            <div
              role="status"
              aria-busy="true"
              aria-label={
                rollingBack
                  ? "Loading the previous release"
                  : "Loading what this would add"
              }
              className={styles.body}
            >
              <Skeleton height={14} width="60%" />
              <Skeleton height={14} />
              <Skeleton height={14} width="80%" />
            </div>
          ) : query.isError ? (
            <Alert color="red" role="alert">
              {reasonOf(query.error) ||
                (rollingBack
                  ? "The previous release could not be loaded, so this roll back cannot be confirmed yet."
                  : "What this would add could not be loaded, so it cannot be agreed to yet.")}
            </Alert>
          ) : (
            <div className={styles.body}>
              {(installing || installingLocal) && summaryData && (
                <InstallSummary summary={summaryData} costCaps={costCaps} />
              )}
              {updating && deltaQuery.data && (
                <UpdateDelta
                  delta={deltaQuery.data}
                  before={installedFacts(installedQuery.data)}
                />
              )}
              {rollingBack && rollbackPreview && (
                <>
                  {rollbackPreview.previous_version && (
                    <p>
                      Previous release: v{rollbackPreview.previous_version}.
                    </p>
                  )}
                  {rollbackPreview.previous_version &&
                    rollbackPreview.previous_version !==
                      rollingBack.version && (
                      <Alert color="yellow" role="alert">
                        The previous release changed from v{rollingBack.version}{" "}
                        to v{rollbackPreview.previous_version}. Review this
                        release before confirming.
                      </Alert>
                    )}
                  {rollbackPreview.blocked_reason ||
                  !rollbackPreview.previous_version ? (
                    <Alert color="red" role="alert">
                      {rollbackPreview.blocked_reason ||
                        "No previous release is available."}
                    </Alert>
                  ) : (
                    <>
                      <p>
                        This switches the plugin back to its previous release
                        and its retained data.{" "}
                        {rollbackPreview.restores_settings
                          ? "It restores this plugin's previous settings and discards edits made since the update."
                          : "No previous settings copy is available. The release checks the settings currently saved."}
                      </p>
                      <p className={styles.quiet}>
                        The release becomes active now if this plugin supports
                        it. Otherwise it waits until you restart Bazarr+.
                      </p>
                      {rollbackPreview.consent ? (
                        <UpdateDelta
                          delta={rollbackPreview.consent}
                          before={installedFacts(installedQuery.data)}
                          action="roll back"
                        />
                      ) : (
                        <p className={styles.quiet}>
                          This roll back adds no new destination, permission,
                          program or plugin.
                        </p>
                      )}
                    </>
                  )}
                </>
              )}
            </div>
          )}
          {busy && activeJobId !== null && (
            <Stack gap={4} role="status" aria-live="polite">
              <Progress
                value={activePercent ?? 100}
                animated
                size="sm"
                aria-label={activeJob?.progress_message || "Running in Jobs"}
              />
              <Text size="xs" c="dimmed">
                {activeJob?.progress_message ||
                  "Running in Jobs. You can continue in the background and track progress in the Jobs drawer."}
              </Text>
            </Stack>
          )}
          {problem && (
            <Alert color="red" role="alert">
              {problem}
            </Alert>
          )}
          <Group justify="flex-end">
            {busy && activeJobId !== null ? (
              <Button variant="default" onClick={runInBackground}>
                Run in background
              </Button>
            ) : (
              <>
                {onStopQueue && hasMoreInQueue && (
                  <Button
                    variant="subtle"
                    color="gray"
                    onClick={stopQueue}
                    disabled={busy}
                  >
                    Stop remaining
                  </Button>
                )}
                <Button variant="default" onClick={close} disabled={busy}>
                  {hasMoreInQueue
                    ? "Skip"
                    : query.isError && stepLabel
                      ? "Close"
                      : "Cancel"}
                </Button>
              </>
            )}
            {query.isError ? (
              <Button
                variant="default"
                onClick={() => void query.refetch()}
                loading={query.isFetching}
              >
                Try again
              </Button>
            ) : (
              <Button
                onClick={() => void run()}
                loading={busy}
                disabled={!ready}
              >
                {verb}
              </Button>
            )}
          </Group>
        </Stack>
      )}
    </Modal>
  );
};

export default PluginConsent;

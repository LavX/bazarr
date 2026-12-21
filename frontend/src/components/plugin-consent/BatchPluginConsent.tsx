import { FunctionComponent, useEffect, useMemo, useRef, useState } from "react";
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
import { usePluginInstall } from "@/apis/hooks/plugins";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import type { PluginConsentSummary } from "@/apis/raw/plugins";
import { StatusBadge } from "@/components/hub/StatusBadge";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import { permissionLabel } from "./format";
import type { PluginConsentTarget } from "./PluginConsent";
import { needsPassword, reasonOf } from "./refusal";
import styles from "./BatchPluginConsent.module.scss";

export type BatchInstallTarget = Extract<
  PluginConsentTarget,
  { action: "install" }
>;

export interface BatchPluginConsentProps {
  /** Plugins to review and install together. Empty array closes the dialog. */
  targets: BatchInstallTarget[];
  onClose: () => void;
  onPluginDone?: (target: BatchInstallTarget) => void;
  onPluginError?: (target: BatchInstallTarget, message: string) => void;
}

type ConsentLoadState =
  | { status: "loading" }
  | { status: "ready"; summary: PluginConsentSummary }
  | { status: "error"; error: string };

type PluginRunState =
  | { status: "waiting" }
  | { status: "installing" }
  | { status: "installed" }
  | { status: "failed"; error: string }
  | { status: "cancelled" };

function targetKey(target: BatchInstallTarget): string {
  return `${target.source}:${target.pluginId}:${target.version}`;
}

function summarizePlugin(summary: PluginConsentSummary): string {
  const parts: string[] = [];
  if (summary.permissions.length > 0) {
    parts.push(
      summary.permissions.map((p) => permissionLabel(p.name)).join(", "),
    );
  } else {
    parts.push("No extra host permissions");
  }
  if (summary.destinations.length > 0) {
    parts.push(
      `${summary.destinations.length} network ${summary.destinations.length === 1 ? "destination" : "destinations"}`,
    );
  }
  if (summary.binaries.length > 0) {
    parts.push(
      `${summary.binaries.length} bundled ${summary.binaries.length === 1 ? "program" : "programs"}`,
    );
  }
  return parts.join("; ");
}

/**
 * Combined consent review and one-click mass-install dialog for selecting
 * multiple plugins at once. Loads every plugin's real catalog consent summary
 * in parallel, displays deduplicated permissions, network destinations, extra
 * dependencies, and bundled programs, then installs every ready plugin with
 * its server-issued consent digest.
 */
const BatchPluginConsent: FunctionComponent<BatchPluginConsentProps> = ({
  targets,
  onClose,
  onPluginDone,
  onPluginError,
}) => {
  const opened = targets.length > 0;
  const runGated = useGatedAction();
  const install = usePluginInstall({ inlineErrors: true });

  const [loadMap, setLoadMap] = useState<Record<string, ConsentLoadState>>({});
  const [runMap, setRunMap] = useState<Record<string, PluginRunState>>({});
  const [phase, setPhase] = useState<"review" | "running" | "finished">(
    "review",
  );
  const [reloadTick, setReloadTick] = useState(0);
  const [activeIndex, setActiveIndex] = useState(0);
  const [stopping, setStopping] = useState(false);

  const loadRunRef = useRef(0);
  const cancelRef = useRef(false);
  const runningRef = useRef(false);

  const targetsSignature = useMemo(
    () => targets.map(targetKey).join("|"),
    [targets],
  );

  // Load consent summaries for all targets in parallel whenever opened or retried.
  useEffect(() => {
    if (targets.length === 0) {
      loadRunRef.current += 1;
      setLoadMap({});
      setRunMap({});
      setPhase("review");
      setActiveIndex(0);
      setStopping(false);
      cancelRef.current = false;
      runningRef.current = false;
      return;
    }

    const thisLoad = loadRunRef.current + 1;
    loadRunRef.current = thisLoad;
    setPhase("review");
    setRunMap({});
    setActiveIndex(0);
    setStopping(false);
    cancelRef.current = false;

    const initial: Record<string, ConsentLoadState> = {};
    for (const target of targets) {
      initial[target.pluginId] = { status: "loading" };
    }
    setLoadMap(initial);

    void Promise.allSettled(
      targets.map((target) =>
        withInlineErrors(() =>
          api.plugins.installConsent(
            target.source,
            target.pluginId,
            target.version,
          ),
        ),
      ),
    ).then((results) => {
      if (loadRunRef.current !== thisLoad) {
        return;
      }
      const next: Record<string, ConsentLoadState> = {};
      results.forEach((result, idx) => {
        const target = targets[idx];
        if (result.status === "fulfilled") {
          next[target.pluginId] = { status: "ready", summary: result.value };
        } else {
          next[target.pluginId] = {
            status: "error",
            error:
              reasonOf(result.reason) ||
              "Could not load what this plugin adds.",
          };
        }
      });
      setLoadMap(next);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- keyed on targetsSignature and reloadTick.
  }, [targetsSignature, reloadTick]);

  const isLoading =
    opened &&
    targets.some((target) => {
      const state = loadMap[target.pluginId];
      return !state || state.status === "loading";
    });

  const readyItems = useMemo(() => {
    const list: Array<{
      target: BatchInstallTarget;
      summary: PluginConsentSummary;
    }> = [];
    for (const target of targets) {
      const state = loadMap[target.pluginId];
      if (state?.status === "ready") {
        list.push({ target, summary: state.summary });
      }
    }
    return list;
  }, [targets, loadMap]);

  const loadErrorItems = useMemo(() => {
    const list: Array<{ target: BatchInstallTarget; error: string }> = [];
    for (const target of targets) {
      const state = loadMap[target.pluginId];
      if (state?.status === "error") {
        list.push({ target, error: state.error });
      }
    }
    return list;
  }, [targets, loadMap]);

  const combined = useMemo(() => {
    const permissions = new Set<string>();
    const destinations = new Set<string>();
    const extraDependencies = new Set<string>();
    const binaries = new Set<string>();
    const selectedIds = new Set(targets.map((t) => t.pluginId));
    let hasUnfixedNetwork = false;

    for (const { summary } of readyItems) {
      for (const perm of summary.permissions) {
        permissions.add(permissionLabel(perm.name));
      }
      for (const dest of summary.destinations) {
        destinations.add(dest);
      }
      if (
        summary.destinations.length === 0 &&
        summary.permissions.some((perm) => perm.name === "network")
      ) {
        hasUnfixedNetwork = true;
      }
      for (const member of summary.members) {
        if (member.id !== summary.plugin.id && !selectedIds.has(member.id)) {
          extraDependencies.add(`${member.name} v${member.version}`);
        }
      }
      for (const bin of summary.binaries) {
        binaries.add(bin.artifact || bin.process);
      }
    }

    return {
      permissions: [...permissions].sort((a, b) => a.localeCompare(b)),
      destinations: [...destinations].sort((a, b) => a.localeCompare(b)),
      extraDependencies: [...extraDependencies].sort((a, b) =>
        a.localeCompare(b),
      ),
      binaries: [...binaries].sort((a, b) => a.localeCompare(b)),
      hasUnfixedNetwork,
    };
  }, [readyItems, targets]);

  const title = useMemo(() => {
    if (targets.length === 0) {
      return "";
    }
    const hasUpdate = targets.some((t) => t.wording === "update");
    const hasInstall = targets.some((t) => t.wording !== "update");
    if (hasUpdate && hasInstall) {
      return `Install and update ${targets.length} plugins?`;
    }
    if (hasUpdate) {
      return `Update ${targets.length} plugins?`;
    }
    return `Install ${targets.length} plugins?`;
  }, [targets]);

  const handleClose = () => {
    if (phase === "running") {
      return;
    }
    for (const item of loadErrorItems) {
      onPluginError?.(item.target, item.error);
    }
    onClose();
  };

  const handleInstallAll = async () => {
    if (runningRef.current || isLoading || readyItems.length === 0) {
      return;
    }
    runningRef.current = true;
    cancelRef.current = false;
    setStopping(false);

    const runBatch = async () => {
      setPhase("running");
      const initialRun: Record<string, PluginRunState> = {};
      for (const { target } of readyItems) {
        initialRun[target.pluginId] = { status: "waiting" };
      }
      setRunMap(initialRun);

      let anyFailed = loadErrorItems.length > 0;
      let anyCancelled = false;

      for (const item of loadErrorItems) {
        onPluginError?.(item.target, item.error);
      }

      for (let i = 0; i < readyItems.length; i += 1) {
        const { target, summary } = readyItems[i];
        if (cancelRef.current) {
          anyCancelled = true;
          setRunMap((prev) => ({
            ...prev,
            [target.pluginId]: { status: "cancelled" },
          }));
          continue;
        }

        setActiveIndex(i);
        setRunMap((prev) => ({
          ...prev,
          [target.pluginId]: { status: "installing" },
        }));

        try {
          await install.mutateAsync({
            source: target.source,
            id: target.pluginId,
            version: target.version,
            consent: summary.digest,
          });
          setRunMap((prev) => ({
            ...prev,
            [target.pluginId]: { status: "installed" },
          }));
          onPluginDone?.(target);
        } catch (error) {
          if (i === 0 && needsPassword(error)) {
            throw error;
          }
          anyFailed = true;
          const message =
            reasonOf(error) ||
            "The install did not finish. Check the Activity tab of the Plugin Hub for the reason.";
          setRunMap((prev) => ({
            ...prev,
            [target.pluginId]: { status: "failed", error: message },
          }));
          onPluginError?.(target, message);
        }
      }

      if (!anyFailed && !anyCancelled) {
        setPhase("review");
        onClose();
      } else {
        setPhase("finished");
      }
    };

    const actionLabel = `install ${readyItems.length} plugins`;
    try {
      let confirmed: boolean;
      try {
        confirmed = await runGated(runBatch, actionLabel);
      } catch (error) {
        if (!needsPassword(error)) {
          throw error;
        }
        confirmed = await runGated(runBatch, actionLabel);
      }
      if (!confirmed) {
        setPhase("review");
      }
    } catch {
      setPhase("finished");
    } finally {
      runningRef.current = false;
    }
  };

  const completedCount = readyItems.filter(({ target }) => {
    const status = runMap[target.pluginId]?.status;
    return (
      status === "installed" || status === "failed" || status === "cancelled"
    );
  }).length;
  const activeTarget = readyItems[activeIndex]?.target;
  const progressPercent =
    readyItems.length > 0
      ? Math.round((completedCount / readyItems.length) * 100)
      : 0;

  return (
    <Modal
      opened={opened}
      onClose={handleClose}
      withCloseButton={phase !== "running"}
      closeButtonProps={{ "aria-label": "Close" }}
      closeOnEscape={phase !== "running"}
      closeOnClickOutside={phase !== "running"}
      centered
      size="lg"
      title={
        <span className={styles.heading} tabIndex={-1} data-autofocus>
          {title}
        </span>
      }
    >
      {opened && (
        <Stack gap="md">
          {isLoading ? (
            <Stack
              gap="xs"
              role="status"
              aria-busy="true"
              aria-label="Loading plugin consent summaries"
            >
              <Skeleton height={16} width="55%" />
              <Skeleton height={16} />
              <Skeleton height={16} width="80%" />
              <Skeleton height={44} />
            </Stack>
          ) : (
            <>
              {readyItems.length > 0 && (
                <div className={styles.summaryBlock}>
                  <div className={styles.summaryRow}>
                    <span className={styles.summaryLabel}>
                      Combined permissions
                    </span>
                    <span className={styles.summaryValue}>
                      {combined.permissions.length > 0
                        ? combined.permissions.join(", ")
                        : "No extra host permissions requested."}
                    </span>
                  </div>
                  <div className={styles.summaryRow}>
                    <span className={styles.summaryLabel}>
                      Network destinations
                    </span>
                    <span className={styles.summaryValue}>
                      {combined.destinations.length > 0
                        ? combined.destinations.join(", ")
                        : combined.hasUnfixedNetwork
                          ? "Network access enabled (destinations are not fixed)."
                          : "Nothing is sent from this machine."}
                    </span>
                  </div>
                  {combined.extraDependencies.length > 0 && (
                    <div className={styles.summaryRow}>
                      <span className={styles.summaryLabel}>
                        Additional plugins required
                      </span>
                      <span className={styles.summaryValue}>
                        {combined.extraDependencies.join(", ")}
                      </span>
                    </div>
                  )}
                  {combined.binaries.length > 0 && (
                    <div className={styles.summaryRow}>
                      <span className={styles.summaryLabel}>
                        Bundled programs
                      </span>
                      <span className={styles.summaryValue}>
                        {combined.binaries.join(", ")}
                      </span>
                    </div>
                  )}
                </div>
              )}

              {loadErrorItems.length > 0 && phase === "review" && (
                <Alert color="red" role="alert">
                  {readyItems.length > 0
                    ? `${loadErrorItems.length} of ${targets.length} plugins could not load consent details and will be excluded. You can still install the remaining ${readyItems.length}.`
                    : "None of the selected plugins could load consent details."}
                </Alert>
              )}

              {phase === "running" && activeTarget && (
                <Stack gap={4} role="status" aria-live="polite">
                  <Progress
                    value={progressPercent}
                    animated
                    size="sm"
                    aria-label={`Installing ${Math.min(activeIndex + 1, readyItems.length)} of ${readyItems.length}`}
                  />
                  <Text size="xs" c="dimmed">
                    Installing {Math.min(activeIndex + 1, readyItems.length)} of{" "}
                    {readyItems.length}:{" "}
                    {activeTarget.name ?? activeTarget.pluginId}
                  </Text>
                </Stack>
              )}

              <ul className={styles.pluginList}>
                {targets.map((target) => {
                  const loadState = loadMap[target.pluginId];
                  const runState = runMap[target.pluginId];
                  const name = target.name ?? target.pluginId;
                  return (
                    <li key={target.pluginId} className={styles.pluginRow}>
                      <div className={styles.pluginRowHeader}>
                        <div className={styles.pluginRowTitle}>
                          <span className={styles.pluginName}>{name}</span>
                          <span className={styles.pluginVersion}>
                            v{target.version}
                          </span>
                        </div>
                        {runState ? (
                          runState.status === "waiting" ? (
                            <StatusBadge tone="neutral" label="Waiting" />
                          ) : runState.status === "installing" ? (
                            <StatusBadge tone="info" label="Installing" />
                          ) : runState.status === "installed" ? (
                            <StatusBadge tone="success" label="Installed" />
                          ) : runState.status === "cancelled" ? (
                            <StatusBadge tone="neutral" label="Cancelled" />
                          ) : (
                            <StatusBadge tone="danger" label="Failed" />
                          )
                        ) : loadState?.status === "error" ? (
                          <StatusBadge tone="danger" label="Failed" />
                        ) : null}
                      </div>
                      {loadState?.status === "ready" && (
                        <span className={styles.pluginMeta}>
                          {summarizePlugin(loadState.summary)}
                        </span>
                      )}
                      {loadState?.status === "error" && (
                        <span className={styles.pluginError} role="alert">
                          {loadState.error}
                        </span>
                      )}
                      {runState?.status === "failed" && (
                        <span className={styles.pluginError} role="alert">
                          {runState.error}
                        </span>
                      )}
                    </li>
                  );
                })}
              </ul>
            </>
          )}

          <Group justify="flex-end">
            {phase === "running" ? (
              <Button
                variant="default"
                onClick={() => {
                  cancelRef.current = true;
                  setStopping(true);
                }}
                disabled={stopping}
              >
                {stopping ? "Stopping after current..." : "Stop remaining"}
              </Button>
            ) : phase === "finished" ? (
              <Button onClick={handleClose}>Close</Button>
            ) : (
              <>
                <Button variant="default" onClick={handleClose}>
                  Cancel
                </Button>
                {loadErrorItems.length > 0 && (
                  <Button
                    variant="default"
                    onClick={() => setReloadTick((n) => n + 1)}
                    disabled={isLoading}
                  >
                    Try again
                  </Button>
                )}
                <Button
                  onClick={() => void handleInstallAll()}
                  disabled={isLoading || readyItems.length === 0}
                >
                  Install all ({readyItems.length})
                </Button>
              </>
            )}
          </Group>
        </Stack>
      )}
    </Modal>
  );
};

export default BatchPluginConsent;

import { FC, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Anchor,
  Button,
  Checkbox,
  Group,
  Skeleton,
  Stack,
  Text,
} from "@mantine/core";
import { AxiosError } from "axios";
import {
  usePluginCatalog,
  usePluginInstallations,
  usePluginRefreshCatalog,
} from "@/apis/hooks/plugins";
import type {
  ProviderHubCatalogEntry,
  ProviderHubInstallation,
} from "@/apis/raw/providerHub";
import { StatusBadge } from "@/components/hub/StatusBadge";
import { compareSemverParts, parseManifest } from "@/components/hub/utils";
import BatchPluginConsent, {
  type BatchInstallTarget,
} from "@/components/plugin-consent/BatchPluginConsent";
import PluginConsent, {
  type PluginConsentTarget,
} from "@/components/plugin-consent/PluginConsent";
import StepLayout from "@/pages/Setup/StepLayout";
import {
  NOTHING_WRITTEN,
  type WizardStepProps,
} from "@/pages/Setup/steps/types";
import { useReportStepBusy } from "@/pages/Setup/useStepBusy";
import { partitionCatalogPlugins, pluginKindOf } from "./recommended";
import styles from "./PluginsStep.module.scss";

type PluginInstallState =
  | { status: "installed" }
  | { status: "skipped" }
  | { status: "failed"; error: string };

const MANAGED_SERVICES_GUIDE_URL =
  "https://lavx.github.io/bazarr/guides/managed-services.html";

function blockedReasonOf(entry: ProviderHubCatalogEntry): string | null {
  const reason = entry.blocked_reason;
  if (typeof reason === "string" && reason.trim().length > 0) {
    return reason.trim();
  }
  return null;
}

function isOciBlocker(reason: string): boolean {
  return /oci daemon runtime|managed container/i.test(reason);
}

function descriptionOf(entry: ProviderHubCatalogEntry): string | undefined {
  const manifest = parseManifest(entry);
  const desc = manifest?.description;
  if (typeof desc === "string" && desc.trim().length > 0) {
    return desc.trim();
  }
  return undefined;
}

function describeCatalogError(error: unknown): string {
  if (error instanceof AxiosError) {
    const data = error.response?.data as { message?: string } | undefined;
    if (data?.message) {
      return data.message;
    }
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return "Bazarr+ could not load the plugin catalog.";
}

function targetFromEntry(
  entry: ProviderHubCatalogEntry,
  wording?: "install" | "update",
): BatchInstallTarget {
  return {
    action: "install",
    pluginId: entry.provider_id,
    name: entry.name || entry.provider_id,
    source: entry.source ?? "official_plugins",
    version: entry.version,
    kind: pluginKindOf(entry) || undefined,
    ...(wording ? { wording } : {}),
  };
}

function installedVersionOf(
  installation: ProviderHubInstallation | undefined,
): string | null {
  const version = installation?.active_version || installation?.staged_version;
  return typeof version === "string" && version.trim().length > 0
    ? version.trim()
    : null;
}

/**
 * Optional onboarding step that lets users install recommended plugins (and
 * browse other non-translator plugins from the active catalog) through the
 * real Plugin Hub consent flow. Selecting one plugin opens PluginConsent;
 * selecting two or more opens BatchPluginConsent for a single combined review
 * and one-click mass install.
 */
const PluginsStep: FC<WizardStepProps> = ({ onNext, onBack, onWritten }) => {
  const catalogQuery = usePluginCatalog();
  const installationsQuery = usePluginInstallations();
  const refreshCatalog = usePluginRefreshCatalog({ inlineErrors: true });
  const refreshTriggeredRef = useRef(false);

  // Best-effort refresh once on mount so the wizard offers the latest catalog
  // releases; failures stay silent so offline/dev setups are never disrupted.
  useEffect(() => {
    if (refreshTriggeredRef.current) {
      return;
    }
    refreshTriggeredRef.current = true;
    refreshCatalog.mutate(undefined, { onError: () => undefined });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- run once on mount.
  }, []);

  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [statuses, setStatuses] = useState<Record<string, PluginInstallState>>(
    {},
  );
  const [installedThisVisit, setInstalledThisVisit] = useState(false);

  const [singleTarget, setSingleTarget] = useState<BatchInstallTarget | null>(
    null,
  );
  const [batchTargets, setBatchTargets] = useState<BatchInstallTarget[]>([]);
  const singleDoneRef = useRef(false);
  const singleErrorRef = useRef<string | null>(null);

  const modalOpen = singleTarget !== null || batchTargets.length > 0;
  useReportStepBusy(modalOpen);

  const installationsById = useMemo(() => {
    const map = new Map<string, ProviderHubInstallation>();
    for (const inst of installationsQuery.data ?? []) {
      if (inst.provider_id) {
        map.set(inst.provider_id, inst);
      }
    }
    return map;
  }, [installationsQuery.data]);

  const { recommended, more } = useMemo(
    () => partitionCatalogPlugins(catalogQuery.data?.entries ?? []),
    [catalogQuery.data?.entries],
  );

  const allEntriesById = useMemo(() => {
    const map = new Map<string, ProviderHubCatalogEntry>();
    for (const entry of [...recommended, ...more]) {
      map.set(entry.provider_id, entry);
    }
    return map;
  }, [recommended, more]);

  const isUpdateAvailableFor = useCallback(
    (entry: ProviderHubCatalogEntry): boolean => {
      if (statuses[entry.provider_id]?.status === "installed") {
        return false;
      }
      const inst = installationsById.get(entry.provider_id);
      if (!inst) {
        return false;
      }
      const currentVersion = installedVersionOf(inst);
      if (!currentVersion || !entry.version) {
        return false;
      }
      return compareSemverParts(entry.version, currentVersion) > 0;
    },
    [installationsById, statuses],
  );

  const isUpToDateInstalled = useCallback(
    (entry: ProviderHubCatalogEntry): boolean => {
      if (statuses[entry.provider_id]?.status === "installed") {
        return true;
      }
      if (!installationsById.has(entry.provider_id)) {
        return false;
      }
      return !isUpdateAvailableFor(entry);
    },
    [installationsById, statuses, isUpdateAvailableFor],
  );

  const installableRecommended = useMemo(
    () =>
      recommended.filter(
        (entry) =>
          !isUpToDateInstalled(entry) && blockedReasonOf(entry) === null,
      ),
    [recommended, isUpToDateInstalled],
  );

  const effectiveSelected = useMemo(() => {
    const next = new Set<string>();
    for (const id of selectedIds) {
      const entry = allEntriesById.get(id);
      if (
        entry &&
        !isUpToDateInstalled(entry) &&
        blockedReasonOf(entry) === null
      ) {
        next.add(id);
      }
    }
    return next;
  }, [selectedIds, isUpToDateInstalled, allEntriesById]);

  const allRecommendedSelected =
    installableRecommended.length > 0 &&
    installableRecommended.every((entry) =>
      effectiveSelected.has(entry.provider_id),
    );

  const togglePlugin = useCallback(
    (providerId: string) => {
      const entry = allEntriesById.get(providerId);
      if (
        modalOpen ||
        !entry ||
        isUpToDateInstalled(entry) ||
        blockedReasonOf(entry) !== null
      ) {
        return;
      }
      setSelectedIds((prev) => {
        const next = new Set(prev);
        if (next.has(providerId)) {
          next.delete(providerId);
        } else {
          next.add(providerId);
        }
        return next;
      });
    },
    [modalOpen, isUpToDateInstalled, allEntriesById],
  );

  const selectRecommended = useCallback(() => {
    if (modalOpen) {
      return;
    }
    setSelectedIds((prev) => {
      const next = new Set(prev);
      for (const entry of installableRecommended) {
        next.add(entry.provider_id);
      }
      return next;
    });
  }, [modalOpen, installableRecommended]);

  const clearSelection = useCallback(() => {
    if (modalOpen) {
      return;
    }
    setSelectedIds(new Set());
  }, [modalOpen]);

  const startInstall = useCallback(() => {
    if (modalOpen || effectiveSelected.size === 0) {
      return;
    }
    const ordered: BatchInstallTarget[] = [];
    for (const entry of [...recommended, ...more]) {
      if (effectiveSelected.has(entry.provider_id)) {
        ordered.push(
          targetFromEntry(
            entry,
            isUpdateAvailableFor(entry) ? "update" : "install",
          ),
        );
      }
    }
    if (ordered.length === 0) {
      return;
    }
    if (ordered.length === 1) {
      singleDoneRef.current = false;
      singleErrorRef.current = null;
      setSingleTarget(ordered[0]);
    } else {
      setBatchTargets(ordered);
    }
  }, [modalOpen, effectiveSelected, recommended, more, isUpdateAvailableFor]);

  const markPluginInstalled = useCallback(
    (pluginId: string) => {
      setInstalledThisVisit(true);
      onWritten?.();
      setStatuses((prev) => ({
        ...prev,
        [pluginId]: { status: "installed" },
      }));
      setSelectedIds((prev) => {
        if (!prev.has(pluginId)) {
          return prev;
        }
        const next = new Set(prev);
        next.delete(pluginId);
        return next;
      });
    },
    [onWritten],
  );

  const markPluginFailed = useCallback((pluginId: string, message: string) => {
    setStatuses((prev) => ({
      ...prev,
      [pluginId]: { status: "failed", error: message },
    }));
  }, []);

  const handleSingleDone = useCallback(
    (target: PluginConsentTarget) => {
      singleDoneRef.current = true;
      markPluginInstalled(target.pluginId);
    },
    [markPluginInstalled],
  );

  const handleSingleError = useCallback(
    (_target: PluginConsentTarget, message: string) => {
      singleErrorRef.current = message;
    },
    [],
  );

  const handleSingleClose = useCallback(() => {
    if (singleTarget && !singleDoneRef.current) {
      const err = singleErrorRef.current;
      setStatuses((prev) => ({
        ...prev,
        [singleTarget.pluginId]: err
          ? { status: "failed", error: err }
          : { status: "skipped" },
      }));
    }
    setSingleTarget(null);
  }, [singleTarget]);

  const handleBatchDone = useCallback(
    (target: BatchInstallTarget) => {
      markPluginInstalled(target.pluginId);
    },
    [markPluginInstalled],
  );

  const handleBatchError = useCallback(
    (target: BatchInstallTarget, message: string) => {
      markPluginFailed(target.pluginId, message);
    },
    [markPluginFailed],
  );

  const handleBatchClose = useCallback(() => {
    setBatchTargets([]);
  }, []);

  const handleContinue = () => {
    if (installedThisVisit) {
      onNext();
    } else {
      onNext(NOTHING_WRITTEN);
    }
  };

  const renderCard = (entry: ProviderHubCatalogEntry) => {
    const id = entry.provider_id;
    const name = entry.name || id;
    const description = descriptionOf(entry);
    const installedVersion = installedVersionOf(installationsById.get(id));
    const hasUpdate = isUpdateAvailableFor(entry);
    const isInstalled = isUpToDateInstalled(entry);
    const blockedReason = isInstalled ? null : blockedReasonOf(entry);
    const isBlocked = blockedReason !== null;
    const isSelected = effectiveSelected.has(id);
    const installState = statuses[id];
    const disabled = isInstalled || isBlocked || modalOpen;

    return (
      <label
        key={id}
        className={[
          styles.item,
          isSelected && !isInstalled && !isBlocked ? styles.itemSelected : "",
          disabled ? styles.itemDisabled : "",
        ]
          .filter(Boolean)
          .join(" ")}
      >
        <Checkbox
          checked={isInstalled || isSelected}
          disabled={disabled}
          onChange={() => togglePlugin(id)}
          aria-label={name}
          mt={2}
        />
        <div className={styles.itemBody}>
          <div className={styles.itemHeader}>
            <span className={styles.itemName}>{name}</span>
            {hasUpdate && installedVersion && entry.version ? (
              <span className={styles.itemVersion}>
                v{installedVersion} -&gt; v{entry.version}
              </span>
            ) : entry.version ? (
              <span className={styles.itemVersion}>v{entry.version}</span>
            ) : null}
            {isInstalled ? (
              <StatusBadge tone="success" label="Installed" />
            ) : isBlocked ? (
              <StatusBadge tone="neutral" label="Unavailable" />
            ) : installState?.status === "skipped" ? (
              <StatusBadge tone="neutral" label="Skipped" />
            ) : installState?.status === "failed" ? (
              <StatusBadge tone="danger" label="Failed" />
            ) : hasUpdate ? (
              <StatusBadge tone="warning" label="Update available" />
            ) : null}
          </div>
          {description && (
            <span className={styles.itemDescription}>{description}</span>
          )}
          {blockedReason && (
            <span className={styles.itemNote} role="note">
              {isOciBlocker(blockedReason) ? (
                <>
                  Needs <code>BAZARR_MANAGED_CONTAINERS=true</code> and Docker
                  access (bridge network).{" "}
                  <Anchor
                    href={MANAGED_SERVICES_GUIDE_URL}
                    target="_blank"
                    rel="noopener noreferrer"
                    size="xs"
                    onClick={(event) => event.stopPropagation()}
                  >
                    Managed container setup guide
                  </Anchor>
                </>
              ) : (
                blockedReason
              )}
            </span>
          )}
          {installState?.status === "failed" && (
            <span className={styles.itemError} role="alert">
              {installState.error}
            </span>
          )}
        </div>
      </label>
    );
  };

  const hasCatalogEntries = recommended.length > 0 || more.length > 0;

  return (
    <StepLayout
      layout="wide"
      stickyActions
      title="Plugins"
      description="Install optional plugins to add AI subtitle repair, per-title context memory, external metadata sources, and automation workflows. You can also manage plugins any time in the Plugin Hub."
      actions={
        <Group justify="space-between" w="100%">
          <div>
            {onBack && (
              <Button variant="default" onClick={onBack} disabled={modalOpen}>
                Back
              </Button>
            )}
          </div>
          <Group gap="sm">
            {effectiveSelected.size > 0 ? (
              <>
                <Button
                  variant="default"
                  onClick={handleContinue}
                  disabled={modalOpen}
                >
                  Continue
                </Button>
                <Button onClick={startInstall} disabled={modalOpen}>
                  Install selected ({effectiveSelected.size})
                </Button>
              </>
            ) : (
              <Button onClick={handleContinue} disabled={modalOpen}>
                Continue
              </Button>
            )}
          </Group>
        </Group>
      }
    >
      <Stack gap="lg">
        {catalogQuery.isPending ? (
          <Stack gap="sm" role="status" aria-busy="true">
            <Skeleton height={48} />
            <Skeleton height={48} />
            <Skeleton height={48} />
          </Stack>
        ) : catalogQuery.isError ? (
          <Alert color="red" title="Could not load the plugin catalog">
            <Stack gap="sm">
              <Text size="sm">{describeCatalogError(catalogQuery.error)}</Text>
              <div>
                <Button
                  size="xs"
                  variant="default"
                  onClick={() => void catalogQuery.refetch()}
                  loading={catalogQuery.isFetching}
                >
                  Try again
                </Button>
              </div>
            </Stack>
          </Alert>
        ) : !hasCatalogEntries ? (
          <Alert color="blue" title="No optional plugins listed">
            <Text size="sm">
              The active plugin catalog does not list any additional plugins
              right now. You can continue setup and install plugins later from
              the Plugin Hub.
            </Text>
          </Alert>
        ) : (
          <>
            <div className={styles.toolbar}>
              <Group gap="sm">
                <Button
                  size="xs"
                  variant="light"
                  onClick={selectRecommended}
                  disabled={
                    modalOpen ||
                    installableRecommended.length === 0 ||
                    allRecommendedSelected
                  }
                >
                  Select recommended
                </Button>
                {effectiveSelected.size > 0 && (
                  <Button
                    size="xs"
                    variant="subtle"
                    color="gray"
                    onClick={clearSelection}
                    disabled={modalOpen}
                  >
                    Clear selection
                  </Button>
                )}
              </Group>
              <Text size="sm" c="dimmed">
                {effectiveSelected.size > 0
                  ? `${effectiveSelected.size} selected`
                  : refreshCatalog.isPending
                    ? "Checking for latest versions..."
                    : "Select plugins to review and install"}
              </Text>
            </div>

            {recommended.length > 0 && (
              <section
                className={styles.section}
                aria-labelledby="wizard-plugins-recommended"
              >
                <h3
                  id="wizard-plugins-recommended"
                  className={styles.sectionHeading}
                >
                  Recommended
                </h3>
                <div className={styles.grid}>{recommended.map(renderCard)}</div>
              </section>
            )}

            {more.length > 0 && (
              <section
                className={styles.section}
                aria-labelledby="wizard-plugins-more"
              >
                <h3 id="wizard-plugins-more" className={styles.sectionHeading}>
                  More plugins
                </h3>
                <div className={styles.grid}>{more.map(renderCard)}</div>
              </section>
            )}
          </>
        )}
      </Stack>

      <PluginConsent
        target={singleTarget}
        onClose={handleSingleClose}
        onDone={handleSingleDone}
        onError={handleSingleError}
      />

      <BatchPluginConsent
        targets={batchTargets}
        onClose={handleBatchClose}
        onPluginDone={handleBatchDone}
        onPluginError={handleBatchError}
      />
    </StepLayout>
  );
};

export default PluginsStep;

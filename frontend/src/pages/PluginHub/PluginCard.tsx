import { FunctionComponent } from "react";
import { Anchor, Button, Tooltip } from "@mantine/core";
import type { IconDefinition } from "@fortawesome/fontawesome-svg-core";
import { faGithub } from "@fortawesome/free-brands-svg-icons";
import {
  faArrowUp,
  faArrowUpRightFromSquare,
  faBell,
  faBookOpen,
  faCheck,
  faCircleCheck,
  faCircleInfo,
  faCodeBranch,
  faCubes,
  faDiagramProject,
  faDownload,
  faEye,
  faFolderOpen,
  faLanguage,
  faMicrochip,
  faMicrophone,
  faPuzzlePiece,
  faRotate,
  faServer,
  faTriangleExclamation,
  faWandMagicSparkles,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { capabilityLabel } from "@/components/hub/CapabilityStatus";
import { HubCard } from "@/components/hub/HubCard";
import { ProviderStatusBadge } from "@/components/hub/StatusBadge";
import { TrustBadge } from "@/components/hub/TrustBadge";
import { kindLabel } from "@/components/plugin-consent/format";
import { isGitHubUrl } from "./components/PluginDetailsModal";
import { PluginMenu } from "./components/PluginMenu";
import {
  FailureNote,
  PluginStatusBadge,
  ReviewNotice,
  RuntimeLine,
} from "./components/PluginState";
import {
  isAwaitingRestart,
  isInstalled,
  isRemoving,
  PluginRow,
  SandboxFacts,
  sandboxNote as sandboxNoteOf,
} from "./model";
import { PluginStatus, pluginStatus } from "./status";
import pageStyles from "./PluginHub.module.scss";
import styles from "@/components/hub/hub.module.scss";

export interface PluginCardProps {
  row: PluginRow;
  sandbox: (SandboxFacts & { label?: string; pending?: boolean }) | undefined;
  onInstall: (row: PluginRow) => void;
  onUpdate: (row: PluginRow) => void;
  /** This plugin's update is being applied. */
  updating: boolean;
  /** This plugin's install or update was sent to run in the background and has not settled yet. */
  inBackground?: boolean;
  /** Another plugin's install or update is going ahead, so this one waits its turn. */
  blocked?: boolean;
  /** What the open jobs are doing, by plugin id. */
  openJobs: Map<string, Set<string>>;
  /** A request for this plugin (turn on or off, repair, remove) is on its way. */
  working: boolean;
  /** A request for another plugin is on its way. */
  elsewhere: boolean;
  /** The review notice of this plugin is being dismissed. */
  dismissing: boolean;
  /** Its update is held until the person agrees to what it adds. */
  needsConsent: boolean;
  onToggle: (row: PluginRow) => void;
  onRepair: (row: PluginRow) => void;
  onRollback: (row: PluginRow) => void;
  onLog: (row: PluginRow) => void;
  onRemove: (row: PluginRow) => void;
  onDismissReview: (row: PluginRow) => void;
  onDetails: (row: PluginRow) => void;
}

const KIND_ICONS = new Map<string, IconDefinition>([
  ["translator", faLanguage],
  ["translator_backend", faMicrochip],
  ["transcriber", faMicrophone],
  ["post_processor", faWandMagicSparkles],
  ["sync_engine", faRotate],
  ["ocr_engine", faEye],
  ["notifier", faBell],
  ["media_source", faFolderOpen],
  ["workflow", faDiagramProject],
  ["extension", faCubes],
  ["service", faServer],
]);

function kindIcon(kind: string): IconDefinition {
  return KIND_ICONS.get(kind) ?? faPuzzlePiece;
}

/** The mark of plugins from the official Bazarr+ catalog. */
const OfficialMark: FunctionComponent = () => (
  <Tooltip label="From the official Bazarr+ plugin catalog">
    <span
      className={`${styles.pill} ${styles["tone-success"]}`}
      role="status"
      aria-label="Official"
    >
      <FontAwesomeIcon icon={faCircleCheck} className={styles.pillIcon} />
      <span>Official</span>
    </span>
  </Tooltip>
);

const Action: FunctionComponent<PluginCardProps> = ({
  row,
  onInstall,
  onUpdate,
  updating,
  inBackground = false,
  blocked = false,
  working,
  elsewhere,
  openJobs,
}) => {
  const { entry } = row;
  const jobActions = openJobs.get(row.id);
  const hasInstallJob = Boolean(
    jobActions?.has("install") || jobActions?.has("activate"),
  );
  const hasUpdateJob = Boolean(
    jobActions?.has("stage_update") || hasInstallJob,
  );
  // Something is already being done to this plugin, so an install or update does not start on top of it.
  const occupied = working || (jobActions?.size ?? 0) > 0;
  // A row that only records a failed install is not an installation: the install is offered again.
  const installation = isInstalled(row.installation) ? row.installation : null;
  if (installation && isRemoving(installation)) {
    return (
      <Tooltip label="This plugin is being removed. Wait for it to finish.">
        <span className={styles.hubCardPendingText}>Removing</span>
      </Tooltip>
    );
  }
  if (installation && isAwaitingRestart(installation)) {
    return (
      <Tooltip
        label={
          installation.staged_action === "rollback"
            ? "Restart Bazarr+ to activate the rollback"
            : "Restart Bazarr+ to finish this change"
        }
      >
        <span className={styles.hubCardPendingText}>
          {installation.staged_action === "rollback"
            ? "Rollback awaiting restart"
            : "Awaiting restart"}
        </span>
      </Tooltip>
    );
  }
  if (installation && row.update) {
    const updateInProgress = updating || inBackground || hasUpdateJob;
    return (
      <Button
        size="xs"
        variant="light"
        color="yellow"
        loading={updateInProgress}
        disabled={!updateInProgress && (blocked || occupied || elsewhere)}
        title={
          updateInProgress
            ? "This plugin is being updated. Wait for it to finish."
            : blocked || elsewhere
              ? "Another plugin is being changed. Wait for it to finish."
              : occupied
                ? "Something is being done to this plugin. Wait for it to finish."
                : undefined
        }
        onClick={() => onUpdate(row)}
        leftSection={<FontAwesomeIcon icon={faArrowUp} />}
        aria-label={`Update ${row.name} to ${row.update}`}
      >
        Update to {row.update}
      </Button>
    );
  }
  if (installation) {
    return (
      <Button
        size="xs"
        variant="light"
        color="green"
        disabled
        leftSection={<FontAwesomeIcon icon={faCheck} />}
      >
        Installed
      </Button>
    );
  }
  if (entry?.blocked_reason) {
    return (
      <Tooltip label={entry.blocked_reason} multiline w={260}>
        <Button
          size="xs"
          variant="light"
          color="gray"
          data-disabled
          aria-disabled
          onClick={(event) => event.preventDefault()}
          aria-label={`${row.name} is unavailable: ${entry.blocked_reason}`}
        >
          Unavailable
        </Button>
      </Tooltip>
    );
  }
  if (!entry) {
    return (
      <Button size="xs" variant="light" color="gray" disabled>
        Unavailable
      </Button>
    );
  }
  const installInProgress = updating || inBackground || hasInstallJob;
  return (
    <Button
      size="xs"
      variant="light"
      loading={installInProgress}
      disabled={!installInProgress && (blocked || occupied)}
      title={
        installInProgress
          ? "This plugin is being installed. Wait for it to finish."
          : blocked
            ? "Another plugin is being changed. Wait for it to finish."
            : occupied
              ? "Something is being done to this plugin. Wait for it to finish."
              : undefined
      }
      onClick={() => onInstall(row)}
      leftSection={<FontAwesomeIcon icon={faDownload} />}
      aria-label={`Install ${row.name}`}
    >
      Install
    </Button>
  );
};

/** One plugin: identity, creator, summary, actionable notices, links, and its one action. */
export const PluginCard: FunctionComponent<PluginCardProps> = (props) => {
  const { row, sandbox } = props;
  const { installation, facts } = row;
  const sandboxNote = sandboxNoteOf(
    facts.permissions,
    sandbox,
    facts.runtimeArtifact,
  );
  const status: PluginStatus | null = pluginStatus(row, props.openJobs);
  const installed = isInstalled(installation) ? installation : null;
  const busy = props.working || (props.openJobs.get(row.id)?.size ?? 0) > 0;
  const unreadyCapabilities = (installed?.capabilities ?? []).filter(
    (item) => !item.ready,
  );

  const metaParts = [
    `v${row.version}`,
    facts.author ? `by ${facts.author}` : null,
    installation?.origin === "local"
      ? "Local package"
      : !row.official
        ? `from ${row.sourceName}`
        : null,
    kindLabel(row.kind),
  ].filter(Boolean);

  return (
    <HubCard
      icon={kindIcon(row.kind)}
      name={
        <>
          {row.name}
          {row.official && (
            <>
              {" "}
              <OfficialMark />
            </>
          )}
        </>
      }
      meta={metaParts.join(", ")}
      menu={
        installed ? (
          <PluginMenu
            row={row}
            enabledDependents={row.enabledDependents}
            busy={busy || props.updating || props.inBackground === true}
            elsewhere={props.elsewhere || props.blocked === true}
            onToggle={props.onToggle}
            onRepair={props.onRepair}
            onRollback={props.onRollback}
            onLog={props.onLog}
            onRemove={props.onRemove}
            onDetails={props.onDetails}
          />
        ) : undefined
      }
      description={facts.description || undefined}
      note={
        installation?.trust_note ??
        (row.installation && !isInstalled(row.installation)
          ? (row.installation.last_error ??
            "The last install did not finish. You can try it again.")
          : undefined)
      }
      extra={
        <>
          {installed && <RuntimeLine runtime={installed.runtime} />}
          {unreadyCapabilities.length > 0 && (
            <ul
              className={pageStyles.capabilityAlerts}
              aria-label="Unmet requirements"
            >
              {unreadyCapabilities.map((item) => (
                <li
                  key={item.capability}
                  className={pageStyles.capabilityAlert}
                >
                  <FontAwesomeIcon
                    icon={faTriangleExclamation}
                    className={pageStyles.capabilityAlertIcon}
                    aria-hidden="true"
                  />
                  <span>
                    <span className={pageStyles.capabilityAlertName}>
                      {capabilityLabel(item.capability)}
                    </span>
                    {item.reason ? `: ${item.reason}` : ": Not ready"}
                  </span>
                </li>
              ))}
            </ul>
          )}
          {status?.cause && (
            <FailureNote cause={status.cause} onLog={() => props.onLog(row)} />
          )}
          {installed?.review_pending && (
            <ReviewNotice
              name={row.name}
              installation={installed}
              sandbox={sandbox}
              dismissing={props.dismissing}
              onDismiss={() => props.onDismissReview(row)}
            />
          )}
          {(row.extendsName || row.dependents.length > 0) && (
            <ul className={pageStyles.relations} aria-label="Dependencies">
              {row.extendsName && <li>{`Extends ${row.extendsName}`}</li>}
              {row.dependents.length > 0 && (
                <li>{`Needed by ${row.dependents.join(", ")}`}</li>
              )}
            </ul>
          )}
          {sandboxNote && (
            <div className={pageStyles.note} role="note">
              <FontAwesomeIcon icon={faCircleInfo} aria-hidden="true" />
              <span>{sandboxNote}</span>
            </div>
          )}
          {!installed &&
            row.entry?.blocked_reason &&
            /oci daemon runtime|managed container/i.test(
              row.entry.blocked_reason,
            ) && (
              <div className={pageStyles.note} role="note">
                <FontAwesomeIcon icon={faCircleInfo} aria-hidden="true" />
                <span>
                  Needs <code>BAZARR_MANAGED_CONTAINERS=true</code> and Docker
                  access (bridge network).{" "}
                  <Anchor
                    inherit
                    href="https://lavx.github.io/bazarr/guides/managed-services.html"
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    Managed container setup guide
                  </Anchor>
                </span>
              </div>
            )}
        </>
      }
      links={
        <div className={pageStyles.cardLinksRow}>
          <div className={pageStyles.cardLinksGroup}>
            {facts.docsUrl && (
              <Anchor
                href={facts.docsUrl}
                target="_blank"
                rel="noopener noreferrer"
                className={pageStyles.cardLink}
                aria-label={`Docs for ${row.name}`}
              >
                <FontAwesomeIcon icon={faBookOpen} aria-hidden="true" />
                <span>Docs</span>
              </Anchor>
            )}
            {facts.repositoryUrl && (
              <Anchor
                href={facts.repositoryUrl}
                target="_blank"
                rel="noopener noreferrer"
                className={pageStyles.cardLink}
                aria-label={`${
                  isGitHubUrl(facts.repositoryUrl) ? "GitHub" : "Source"
                } repository for ${row.name}`}
              >
                <FontAwesomeIcon
                  icon={
                    isGitHubUrl(facts.repositoryUrl) ? faGithub : faCodeBranch
                  }
                  aria-hidden="true"
                />
                <span>
                  {isGitHubUrl(facts.repositoryUrl) ? "GitHub" : "Source"}
                </span>
              </Anchor>
            )}
            {facts.homepageUrl && (
              <Anchor
                href={facts.homepageUrl}
                target="_blank"
                rel="noopener noreferrer"
                className={pageStyles.cardLink}
                aria-label={`Website for ${row.name}`}
              >
                <FontAwesomeIcon
                  icon={faArrowUpRightFromSquare}
                  aria-hidden="true"
                />
                <span>Website</span>
              </Anchor>
            )}
          </div>
          <button
            type="button"
            className={pageStyles.detailsButton}
            onClick={() => props.onDetails(row)}
            aria-label={`Details for ${row.name}`}
          >
            Details
          </button>
        </div>
      }
      pills={
        <>
          {installation &&
            (isAwaitingRestart(installation) || !status ? (
              <ProviderStatusBadge
                state={installation.state}
                pendingRestart={isAwaitingRestart(installation)}
                activeVersion={installation.active_version}
                stagedAction={installation.staged_action}
                needsRepair={installation.needs_repair}
              />
            ) : (
              <PluginStatusBadge status={status} />
            ))}
          {props.needsConsent && (
            <span className={`${styles.pill} ${styles["tone-warning"]}`}>
              <span className={styles.pillDot} aria-hidden="true" />
              Needs your consent
            </span>
          )}
          {installation?.origin === "local" && (
            <span className={`${styles.pill} ${styles["tone-neutral"]}`}>
              Local
            </span>
          )}
          {!row.official && installation?.origin !== "local" && (
            <TrustBadge trusted={row.trusted} />
          )}
        </>
      }
      action={<Action {...props} />}
    />
  );
};

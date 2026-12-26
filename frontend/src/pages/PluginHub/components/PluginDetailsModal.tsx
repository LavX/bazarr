import { FunctionComponent, useRef } from "react";
import { Anchor, Button, Modal } from "@mantine/core";
import { faGithub } from "@fortawesome/free-brands-svg-icons";
import {
  faArrowUpRightFromSquare,
  faBookOpen,
  faCircleCheck,
  faCircleInfo,
  faCodeBranch,
  faShieldHalved,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  capabilityLabel,
  CapabilityStatus,
} from "@/components/hub/CapabilityStatus";
import { kindLabel, permissionLabel } from "@/components/plugin-consent/format";
import {
  isInstalled,
  permissionMark,
  PluginRow,
  SandboxFacts,
  sandboxNote as sandboxNoteOf,
} from "@/pages/PluginHub/model";
import styles from "@/components/hub/hub.module.scss";
import pageStyles from "@/pages/PluginHub/PluginHub.module.scss";

export function isGitHubUrl(url: string): boolean {
  try {
    const host = new URL(url).hostname.toLowerCase();
    return host === "github.com" || host === "www.github.com";
  } catch {
    return false;
  }
}

export interface PluginDetailsModalProps {
  row: PluginRow | null;
  sandbox: (SandboxFacts & { label?: string; pending?: boolean }) | undefined;
  onClose: () => void;
  onClosed?: () => void;
}

/** Calm inspection sheet holding full capabilities, dependencies, permissions, and links. */
export const PluginDetailsModal: FunctionComponent<PluginDetailsModalProps> = ({
  row,
  sandbox,
  onClose,
  onClosed,
}) => {
  const shown = useRef(row);
  if (row) {
    shown.current = row;
  }
  const current = row ?? shown.current;
  const facts = current?.facts;
  const installation = current?.installation ?? null;
  const installed = isInstalled(installation) ? installation : null;
  const sandboxNote = facts
    ? sandboxNoteOf(facts.permissions, sandbox, facts.runtimeArtifact)
    : null;
  const hasLinks = Boolean(
    facts?.docsUrl || facts?.repositoryUrl || facts?.homepageUrl,
  );
  const hasLiveCapabilities = Boolean(
    installed?.capabilities && installed.capabilities.length > 0,
  );
  const hasCapabilities = Boolean(
    current &&
    facts &&
    (hasLiveCapabilities ||
      facts.extendsId ||
      facts.requires.length > 0 ||
      current.dependents.length > 0),
  );

  const metaParts =
    current && facts
      ? [
          `v${current.version}`,
          facts.author ? `by ${facts.author}` : null,
          kindLabel(current.kind),
          installation?.origin === "local"
            ? "Local package"
            : `from ${current.sourceName}`,
        ].filter(Boolean)
      : [];

  return (
    <Modal
      opened={row !== null}
      onClose={onClose}
      closeButtonProps={{ "aria-label": "Close" }}
      onExitTransitionEnd={onClosed}
      centered
      size="lg"
      title={
        current ? (
          <span
            className={`${pageStyles.detailsTitle} ${pageStyles.dialogHeading}`}
            tabIndex={-1}
            data-autofocus
          >
            <span>{current.name}</span>{" "}
            {current.official && (
              <span className={`${styles.pill} ${styles["tone-success"]}`}>
                <FontAwesomeIcon
                  icon={faCircleCheck}
                  className={styles.pillIcon}
                />
                <span>Official</span>
              </span>
            )}
          </span>
        ) : (
          ""
        )
      }
    >
      {current && facts && (
        <div className={pageStyles.detailsBody}>
          <p className={pageStyles.detailsMeta}>{metaParts.join(", ")}</p>

          {facts.description && (
            <p className={pageStyles.detailsDescription}>{facts.description}</p>
          )}

          {hasLinks && (
            <div className={pageStyles.detailsLinks}>
              {facts.docsUrl && (
                <Anchor
                  href={facts.docsUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className={pageStyles.cardLink}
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
                >
                  <FontAwesomeIcon
                    icon={faArrowUpRightFromSquare}
                    aria-hidden="true"
                  />
                  <span>Website</span>
                </Anchor>
              )}
            </div>
          )}

          {hasCapabilities && (
            <section className={pageStyles.detailsSection}>
              <h3 className={pageStyles.detailsSectionTitle}>
                Capabilities and dependencies
              </h3>
              {hasLiveCapabilities && installed && (
                <CapabilityStatus capabilities={installed.capabilities} />
              )}
              {(facts.extendsId ||
                (!hasLiveCapabilities && facts.requires.length > 0) ||
                current.dependents.length > 0) && (
                <ul className={pageStyles.relations} aria-label="Dependencies">
                  {current.extendsName && (
                    <li>
                      {`Extends ${current.extendsName}${
                        facts.extendsCapability
                          ? ` (${capabilityLabel(facts.extendsCapability)})`
                          : ""
                      }`}
                    </li>
                  )}
                  {!hasLiveCapabilities && facts.requires.length > 0 && (
                    <li>
                      {`Requires ${facts.requires.map(capabilityLabel).join(", ")}`}
                    </li>
                  )}
                  {current.dependents.length > 0 && (
                    <li>{`Needed by ${current.dependents.join(", ")}`}</li>
                  )}
                </ul>
              )}
            </section>
          )}

          <section className={pageStyles.detailsSection}>
            <h3 className={pageStyles.detailsSectionTitle}>
              Permissions and sandbox
            </h3>
            {facts.permissions.length > 0 ? (
              <ul
                className={pageStyles.permissionsList}
                aria-label="Plugin permissions"
              >
                {facts.permissions.map((name) => {
                  const mark = permissionMark(
                    name,
                    sandbox,
                    facts.runtimeArtifact,
                  );
                  const explanation =
                    mark === "enforced"
                      ? "This host holds the plugin to this permission."
                      : "The plugin declares this permission, and the host does not confine it.";
                  return (
                    <li key={name} className={pageStyles.permissionRow}>
                      <span className={pageStyles.permissionName}>
                        <FontAwesomeIcon
                          icon={
                            mark === "enforced" ? faShieldHalved : faCircleInfo
                          }
                          className={
                            mark === "enforced"
                              ? pageStyles.permissionIconEnforced
                              : pageStyles.permissionIconDeclared
                          }
                          aria-hidden="true"
                        />
                        <span>
                          {permissionLabel(name)}: {mark}
                        </span>
                      </span>
                      <span className={pageStyles.permissionHint}>
                        {explanation}
                      </span>
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p className={pageStyles.quiet}>
                No special host permissions declared.
              </p>
            )}
            {sandboxNote && (
              <div className={pageStyles.note} role="note">
                <FontAwesomeIcon icon={faCircleInfo} aria-hidden="true" />
                <span>{sandboxNote}</span>
              </div>
            )}
          </section>

          <div className={pageStyles.detailsFooter}>
            <Button variant="default" size="xs" onClick={onClose}>
              Close
            </Button>
          </div>
        </div>
      )}
    </Modal>
  );
};

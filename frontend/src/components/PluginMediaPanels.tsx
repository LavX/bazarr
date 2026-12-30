import {
  FunctionComponent,
  KeyboardEvent,
  useCallback,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import { faChevronDown, faChevronUp } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  mediaPanelsQueryKey,
  usePluginMediaPanels,
} from "@/apis/hooks/plugins";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import type {
  MediaPanelItem,
  MediaPanelTarget,
  MediaPanelType,
} from "@/apis/raw/plugins";
import {
  extractPluginErrorCode,
  extractPluginErrorMessage,
  parsePanelActionMessage,
  type PluginIframeMessageContext,
  PluginIframePanel,
  resolvePluginUiUrl,
} from "@/components/PluginIframePanel";
import styles from "./PluginMediaPanels.module.scss";

export { mediaPanelsQueryKey };

interface MediaPanelSectionProps {
  panel: MediaPanelItem;
  target: MediaPanelTarget;
  headingId: string;
  contentId: string;
  defaultExpanded: boolean;
  bare?: boolean;
  fillHeight?: boolean;
}

const MediaPanelSection: FunctionComponent<MediaPanelSectionProps> = ({
  panel,
  target,
  headingId,
  contentId,
  defaultExpanded,
  bare = false,
  fillHeight = false,
}) => {
  const [expanded, setExpanded] = useState(defaultExpanded);

  const handleMessage = useCallback(
    (context: PluginIframeMessageContext) => {
      const parsed = parsePanelActionMessage(context);
      if (!parsed) {
        return;
      }
      const { id, reply } = context;
      // Always post the host-bound target from this page; ignore any target field from the iframe.
      void withInlineErrors(() =>
        api.plugins.runMediaPanelAction(panel.plugin_id, {
          action: parsed.action,
          target,
          ...(parsed.params !== undefined ? { params: parsed.params } : {}),
        }),
      )
        .then((result) => reply(id, true, result ?? null, null))
        .catch((error: unknown) => {
          reply(
            id,
            false,
            null,
            extractPluginErrorMessage(error, "Plugin action failed."),
            extractPluginErrorCode(error),
          );
        });
    },
    [panel.plugin_id, target],
  );

  const label = panel.label || panel.plugin_id;
  const initData = useMemo(() => ({ name: label }), [label]);
  const resolvedUrl = resolvePluginUiUrl(
    panel.url,
    panel.version ?? null,
    panel.plugin_id,
  );
  const frameKey = `${panel.plugin_id}:${resolvedUrl}:${target.media_type}:${target.entity ?? ""}:${target.id}:${target.arr_instance_id ?? ""}`;

  if (bare) {
    return (
      <div
        className={fillHeight ? styles.modalBody : styles.body}
        data-testid={`plugin-media-panel-${panel.plugin_id}`}
      >
        <PluginIframePanel
          key={frameKey}
          pluginId={panel.plugin_id}
          panelKind="media"
          title={label}
          url={panel.url}
          version={panel.version ?? null}
          initData={initData}
          target={target}
          allowDirty={false}
          testId={
            fillHeight
              ? `plugin-media-modal-frame-${panel.plugin_id}`
              : undefined
          }
          className={fillHeight ? styles.modalFrame : styles.frame}
          onMessage={handleMessage}
        />
      </div>
    );
  }

  return (
    <section
      className={styles.section}
      aria-labelledby={headingId}
      data-testid={`plugin-media-panel-${panel.plugin_id}`}
    >
      <h3 className={styles.heading}>
        <button
          type="button"
          className={styles.toggle}
          aria-expanded={expanded}
          aria-controls={contentId}
          onClick={() => setExpanded((prev) => !prev)}
        >
          <span id={headingId} className={styles.label}>
            {label}
          </span>
          <span className={styles.toggleMeta} aria-hidden="true">
            <span>{expanded ? "Collapse" : "Expand"}</span>
            <FontAwesomeIcon
              icon={expanded ? faChevronUp : faChevronDown}
              className={styles.chevron}
            />
          </span>
        </button>
      </h3>
      {expanded && (
        <div id={contentId} className={styles.body}>
          <PluginIframePanel
            key={frameKey}
            pluginId={panel.plugin_id}
            panelKind="media"
            title={label}
            url={panel.url}
            version={panel.version ?? null}
            initData={initData}
            target={target}
            allowDirty={false}
            className={styles.frame}
            onMessage={handleMessage}
          />
        </div>
      )}
    </section>
  );
};

interface PluginMediaPanelsProps {
  mediaType: MediaPanelType;
  itemId: number | null | undefined;
  arrInstanceId?: number | null;
  entity?: "league" | "group";
  /** Whether panels start expanded. Defaults to false for inline detail pages. */
  defaultExpanded?: boolean;
  /** When true, render flush full-height workspace layout (and horizontal tabs when multiple panels exist). */
  inModal?: boolean;
}

/** Renders sandboxed media panels registered by enabled plugins, or null when none exist. */
const PluginMediaPanels: FunctionComponent<PluginMediaPanelsProps> = ({
  mediaType,
  itemId,
  arrInstanceId,
  entity,
  defaultExpanded = false,
  inModal = false,
}) => {
  const idPrefix = useId();
  const [selectedPluginId, setSelectedPluginId] = useState<string | null>(null);
  const tabRefs = useRef<Map<string, HTMLButtonElement>>(new Map());
  const validItemId = typeof itemId === "number" && Number.isFinite(itemId);

  const { data: panels } = usePluginMediaPanels(mediaType, validItemId);

  const target = useMemo<MediaPanelTarget | null>(() => {
    if (!validItemId) {
      return null;
    }
    /* eslint-disable camelcase -- backend API contract */
    return {
      media_type: mediaType,
      id: itemId,
      arr_instance_id: arrInstanceId ?? null,
      ...(mediaType === "sports" && entity === "league"
        ? { entity: "league" }
        : mediaType === "source" && entity === "group"
          ? { entity: "group" }
          : {}),
    };
    /* eslint-enable camelcase */
  }, [arrInstanceId, entity, itemId, mediaType, validItemId]);

  const handleTabKeyDown = useCallback(
    (event: KeyboardEvent<HTMLButtonElement>) => {
      if (!panels || panels.length < 2) {
        return;
      }
      const currentIndex = Math.max(
        0,
        panels.findIndex((panel) => panel.plugin_id === selectedPluginId),
      );
      let nextIndex: number | null = null;
      if (event.key === "ArrowRight") {
        nextIndex = (currentIndex + 1) % panels.length;
      } else if (event.key === "ArrowLeft") {
        nextIndex = (currentIndex - 1 + panels.length) % panels.length;
      } else if (event.key === "Home") {
        nextIndex = 0;
      } else if (event.key === "End") {
        nextIndex = panels.length - 1;
      }
      if (nextIndex === null) {
        return;
      }
      event.preventDefault();
      const nextPluginId = panels[nextIndex].plugin_id;
      setSelectedPluginId(nextPluginId);
      tabRefs.current.get(nextPluginId)?.focus();
    },
    [panels, selectedPluginId],
  );

  if (!target || !panels || panels.length === 0) {
    return null;
  }

  if (inModal) {
    if (panels.length === 1) {
      const panel = panels[0];
      return (
        <div className={styles.modalRoot} data-testid="plugin-media-panels">
          <MediaPanelSection
            key={panel.plugin_id}
            panel={panel}
            target={target}
            headingId={`${idPrefix}-0`}
            contentId={`${idPrefix}-0-content`}
            defaultExpanded={defaultExpanded}
            bare
            fillHeight
          />
        </div>
      );
    }

    const activeIndex = Math.max(
      0,
      panels.findIndex((panel) => panel.plugin_id === selectedPluginId),
    );
    const activePanel = panels[activeIndex];
    const activeTabId = `${idPrefix}-tab-${activeIndex}`;
    const tabPanelId = `${idPrefix}-tabpanel`;

    return (
      <div className={styles.modalRoot} data-testid="plugin-media-panels">
        <div
          role="tablist"
          aria-label="Plugin panels"
          className={styles.tabList}
        >
          {panels.map((panel, index) => {
            const label = panel.label || panel.plugin_id;
            const isSelected = index === activeIndex;
            return (
              <button
                key={panel.plugin_id}
                ref={(node) => {
                  if (node) {
                    tabRefs.current.set(panel.plugin_id, node);
                  } else {
                    tabRefs.current.delete(panel.plugin_id);
                  }
                }}
                type="button"
                role="tab"
                id={`${idPrefix}-tab-${index}`}
                aria-selected={isSelected}
                aria-controls={tabPanelId}
                tabIndex={isSelected ? 0 : -1}
                className={
                  isSelected ? `${styles.tab} ${styles.tabActive}` : styles.tab
                }
                onKeyDown={handleTabKeyDown}
                onClick={() => setSelectedPluginId(panel.plugin_id)}
              >
                {label}
              </button>
            );
          })}
        </div>
        <div
          role="tabpanel"
          id={tabPanelId}
          aria-labelledby={activeTabId}
          className={styles.modalTabPanel}
        >
          <MediaPanelSection
            key={activePanel.plugin_id}
            panel={activePanel}
            target={target}
            headingId={activeTabId}
            contentId={tabPanelId}
            defaultExpanded={defaultExpanded}
            bare
            fillHeight
          />
        </div>
      </div>
    );
  }

  return (
    <div className={styles.root} data-testid="plugin-media-panels">
      {panels.map((panel, index) => (
        <MediaPanelSection
          key={panel.plugin_id}
          panel={panel}
          target={target}
          headingId={`${idPrefix}-${index}`}
          contentId={`${idPrefix}-${index}-content`}
          defaultExpanded={defaultExpanded}
        />
      ))}
    </div>
  );
};

export default PluginMediaPanels;

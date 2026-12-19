import { FunctionComponent, useCallback, useId, useMemo } from "react";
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
}

const MediaPanelSection: FunctionComponent<MediaPanelSectionProps> = ({
  panel,
  target,
  headingId,
}) => {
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

  return (
    <section
      className={styles.section}
      aria-labelledby={headingId}
      data-testid={`plugin-media-panel-${panel.plugin_id}`}
    >
      <h3 id={headingId} className={styles.heading}>
        {label}
      </h3>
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
    </section>
  );
};

interface PluginMediaPanelsProps {
  mediaType: MediaPanelType;
  itemId: number | null | undefined;
  arrInstanceId?: number | null;
  entity?: "league";
}

/** Renders sandboxed media panels registered by enabled plugins, or null when none exist. */
const PluginMediaPanels: FunctionComponent<PluginMediaPanelsProps> = ({
  mediaType,
  itemId,
  arrInstanceId,
  entity,
}) => {
  const idPrefix = useId();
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
        : {}),
    };
    /* eslint-enable camelcase */
  }, [arrInstanceId, entity, itemId, mediaType, validItemId]);

  if (!target || !panels || panels.length === 0) {
    return null;
  }

  return (
    <div className={styles.root} data-testid="plugin-media-panels">
      {panels.map((panel, index) => (
        <MediaPanelSection
          key={panel.plugin_id}
          panel={panel}
          target={target}
          headingId={`${idPrefix}-${index}`}
        />
      ))}
    </div>
  );
};

export default PluginMediaPanels;

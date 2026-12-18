import { FunctionComponent, useCallback, useId, useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import type {
  MediaPanelItem,
  MediaPanelTarget,
  MediaPanelType,
} from "@/apis/raw/plugins";
import {
  asRecord,
  extractPluginErrorCode,
  extractPluginErrorMessage,
  type PluginIframeMessageContext,
  PluginIframePanel,
  resolvePluginUiUrl,
} from "@/components/PluginIframePanel";
import styles from "./PluginMediaPanels.module.scss";

const MEDIA_PANELS_STALE_TIME = 30_000;
const VALID_PANEL_ACTION_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;

export function mediaPanelsQueryKey(mediaType: MediaPanelType) {
  return [QueryKeys.Plugins, "media-panels", mediaType] as const;
}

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
    ({ type, record, id, validId, reply }: PluginIframeMessageContext) => {
      if (type !== "bazarr:plugin-panel-action" || !validId) {
        return;
      }
      const rawAction =
        typeof record.action === "string"
          ? record.action
          : typeof record.actionId === "string"
            ? record.actionId
            : "";
      const action = rawAction.trim();
      if (!VALID_PANEL_ACTION_RE.test(action)) {
        reply(id, false, null, "Invalid plugin action.");
        return;
      }
      const params =
        record.params !== undefined && record.params !== null
          ? asRecord(record.params)
          : undefined;
      // Always post the host-bound target from this page; ignore any target field from the iframe.
      void withInlineErrors(() =>
        api.plugins.runMediaPanelAction(panel.plugin_id, {
          action,
          target,
          ...(params !== undefined ? { params } : {}),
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
  const resolvedUrl = resolvePluginUiUrl(panel.url, panel.version ?? null);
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

  const { data: panels } = useQuery({
    queryKey: mediaPanelsQueryKey(mediaType),
    queryFn: ({ signal }) =>
      withInlineErrors(() => api.plugins.fetchMediaPanels(mediaType, signal)),
    enabled: validItemId,
    staleTime: MEDIA_PANELS_STALE_TIME,
    retry: false,
  });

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

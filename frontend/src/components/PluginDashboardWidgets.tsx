import { FunctionComponent, useCallback, useId, useMemo } from "react";
import clsx from "clsx";
import { usePluginUiSlots } from "@/apis/hooks/plugins";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import type { PluginWidgetSlot } from "@/apis/raw/plugins";
import {
  extractPluginErrorCode,
  extractPluginErrorMessage,
  parsePanelActionMessage,
  type PluginIframeMessageContext,
  PluginIframePanel,
  resolvePluginUiUrl,
} from "@/components/PluginIframePanel";
import styles from "./PluginDashboardWidgets.module.scss";

const WIDGET_HEIGHT_MIN = 160;
const WIDGET_HEIGHT_MAX = 480;
const WIDGET_HEIGHT_DEFAULT = 240;

function clampWidgetHeight(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return WIDGET_HEIGHT_DEFAULT;
  }
  return Math.min(
    WIDGET_HEIGHT_MAX,
    Math.max(WIDGET_HEIGHT_MIN, Math.round(value)),
  );
}

interface WidgetTileProps {
  widget: PluginWidgetSlot;
  titleId: string;
}

const WidgetTile: FunctionComponent<WidgetTileProps> = ({
  widget,
  titleId,
}) => {
  const handleMessage = useCallback(
    (context: PluginIframeMessageContext) => {
      const parsed = parsePanelActionMessage(context);
      if (!parsed) {
        return;
      }
      const { id, reply } = context;
      /* eslint-disable camelcase -- backend API contract */
      void withInlineErrors(() =>
        api.plugins.runPanelAction(widget.plugin_id, {
          panel_kind: "dashboard_widget",
          panel_id: widget.id,
          action: parsed.action,
          ...(parsed.params !== undefined ? { params: parsed.params } : {}),
        }),
      )
        /* eslint-enable camelcase */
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
    [widget.id, widget.plugin_id],
  );

  const label = widget.label || widget.plugin_name || widget.plugin_id;
  const pluginName = widget.plugin_name || widget.plugin_id;
  const initData = useMemo(
    () => ({ label, panelId: widget.id }),
    [label, widget.id],
  );
  const resolvedUrl = resolvePluginUiUrl(
    widget.url,
    widget.version,
    widget.plugin_id,
  );
  const height = clampWidgetHeight(widget.height);

  return (
    <article
      className={clsx(styles.tile, widget.size === "full" && styles.tileFull)}
      aria-labelledby={titleId}
      data-testid={`plugin-dashboard-widget-${widget.plugin_id}-${widget.id}`}
      data-size={widget.size}
    >
      <div className={styles.tileHeader}>
        <h3 id={titleId} className={styles.tileTitle} title={label}>
          {label}
        </h3>
        <span className={styles.tilePlugin} title={pluginName}>
          {pluginName}
        </span>
      </div>
      <PluginIframePanel
        key={`${widget.plugin_id}:${widget.id}:${resolvedUrl}`}
        pluginId={widget.plugin_id}
        panelKind="dashboard_widget"
        panelId={widget.id}
        title={label}
        url={widget.url}
        version={widget.version}
        initData={initData}
        allowDirty={false}
        height={height}
        className={styles.frame}
        onMessage={handleMessage}
      />
    </article>
  );
};

/** Renders active, enabled plugin dashboard widgets on Discover home, or null when none exist. */
const PluginDashboardWidgets: FunctionComponent = () => {
  const headingId = useId();
  const { data } = usePluginUiSlots();
  const widgets = data?.widgets ?? [];

  if (widgets.length === 0) {
    return null;
  }

  return (
    <section
      className={styles.section}
      aria-labelledby={headingId}
      data-testid="plugin-dashboard-widgets"
    >
      <h2 id={headingId} className={styles.heading}>
        Plugins
      </h2>
      <div className={styles.grid}>
        {widgets.map((widget) => (
          <WidgetTile
            key={`${widget.plugin_id}:${widget.id}`}
            widget={widget}
            titleId={`${headingId}-${widget.plugin_id}-${widget.id}`}
          />
        ))}
      </div>
    </section>
  );
};

export default PluginDashboardWidgets;

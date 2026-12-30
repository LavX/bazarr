const UNITS = ["B", "KB", "MB", "GB"];

/** A size in bytes in the unit a person reads, "12.4 MB". */
export function formatBytes(bytes: number): string {
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const text =
    unit === 0 || value >= 100
      ? Math.round(value).toString()
      : value.toFixed(1);
  return `${text.replace(/\.0$/, "")} ${UNITS[unit]}`;
}

/** A dollar amount with its cents, "$12.50". */
export function formatDollars(amount: number): string {
  return `$${amount.toFixed(2)}`;
}

const PERMISSION_LABELS: Record<string, string> = {
  network: "Network access",
  media_read: "Read your media folders",
  media_write: "Modify or replace media files in the target media folder",
  data_dir: "Keep its own data folder",
  binaries: "Run programs it ships",
  docker: "Docker access",
  interactive_login: "Sign in interactively",
};

/** What a permission means in words. A permission this page does not know is shown as the host named it. */
export function permissionLabel(name: string): string {
  return PERMISSION_LABELS[name] ?? name;
}

const KIND_LABELS: Record<string, string> = {
  translator: "Translator",
  translator_backend: "Translator back end",
  transcriber: "Transcriber",
  post_processor: "Post-processor",
  sync_engine: "Sync engine",
  ocr_engine: "OCR engine",
  notifier: "Notifier",
  media_source: "Media source",
  workflow: "Workflow",
  extension: "Extension",
  service: "Service",
  subtitle_provider: "Subtitle provider",
};

/** What a kind of plugin is called. */
export function kindLabel(kind: string): string {
  return KIND_LABELS[kind] ?? kind.replace(/_/g, " ");
}

const hasOwn = Object.prototype.hasOwnProperty;

const UI_PANEL_LABELS: Record<string, string> = {
  settings_panel: "Custom settings panel",
  media_panel: "Media detail panel",
  "media_panel:episode": "Episode detail panel",
  "media_panel:sports_event": "Sports event detail panel",
};

/** What a declared plugin UI panel means in words. Unknown keys are formatted cleanly. */
export function uiPanelLabel(panel: string): string {
  if (hasOwn.call(UI_PANEL_LABELS, panel)) {
    return UI_PANEL_LABELS[panel];
  }
  if (panel.startsWith("page:")) {
    const id = panel.slice("page:".length).trim();
    return id ? `Sidebar page (${id})` : "Sidebar page";
  }
  if (panel.startsWith("dashboard_widget:")) {
    const id = panel.slice("dashboard_widget:".length).trim();
    return id ? `Dashboard widget (${id})` : "Dashboard widget";
  }
  const words = panel.split(/[_-]+/).filter(Boolean).join(" ");
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : panel;
}

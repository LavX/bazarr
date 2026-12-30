import {
  type FocusEvent,
  Fragment,
  type KeyboardEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
} from "react";
import { ActionIcon, Badge, Group, Menu, Tooltip } from "@mantine/core";
import {
  faBook,
  faBookmark,
  faClipboardCheck,
  faClock,
  faCopy,
  faDownload,
  faKeyboard,
  faLanguage,
  faLink,
  faPlug,
  faPlus,
  faRedo,
  faSave,
  faScissors,
  faSearch,
  faSpinner,
  faTrash,
  faUndo,
  faUpload,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useEditorTranslationAvailability } from "@/apis/hooks";
import {
  actionMatchesFormats,
  actionMatchesMediaTypes,
  groupPluginActions,
  usePluginActions,
} from "@/apis/hooks/pluginTools";
import type { PluginSubtitleAction } from "@/apis/raw/pluginTools";
import { useManualPick } from "@/components/forms/TranslationPick";

type ToolbarAction =
  | "save"
  | "saveAs"
  | "upload"
  | "download"
  | "undo"
  | "redo"
  | "search"
  | "qc"
  | "timing"
  | "translate"
  | "reference"
  | "addCue"
  | "split"
  | "merge"
  | "delete";

interface EditorToolbarProps {
  onAction: (action: ToolbarAction) => void;
  dirty: boolean;
  canUndo: boolean;
  canRedo: boolean;
  format: string;
  language: string;
  mediaType?: string;
  onSelectPluginAction?: (action: PluginSubtitleAction) => void;
  pluginActionDisabled?: boolean;
  canSaveAs?: boolean;
  saveDisabled?: boolean;
  translating?: boolean;
  allowTranslate?: boolean;
  referenceActive?: boolean;
  bookmarkFilterActive?: boolean;
  bookmarkCount?: number;
  onToggleBookmarkFilter?: () => void;
  onShowShortcuts?: () => void;
}

function Divider() {
  return (
    <div
      style={{
        width: 1,
        height: 20,
        background: "var(--bz-border-interactive)",
        flexShrink: 0,
      }}
    />
  );
}

export default function EditorToolbar({
  onAction,
  dirty,
  canUndo,
  canRedo,
  format,
  language,
  mediaType,
  onSelectPluginAction,
  pluginActionDisabled = false,
  canSaveAs = true,
  saveDisabled,
  translating,
  allowTranslate = true,
  referenceActive,
  bookmarkFilterActive,
  bookmarkCount = 0,
  onToggleBookmarkFilter,
  onShowShortcuts,
}: EditorToolbarProps) {
  // The editor's own gate answer, not the configured engine's: the toolbar's
  // translate posts to the editor endpoint, which asks about the AI Subtitle
  // Translator service whatever the settings page selected.
  const translation = useEditorTranslationAvailability();
  // The panel also starts a translation on a back end or engine picked by hand, which the gate for the
  // selected engine says nothing about: it opens while anything can be picked.
  const manual = useManualPick();
  const canTranslate = translation.available || manual.choices.length > 0;
  const { data: pluginActions } = usePluginActions();
  const previewGroups = useMemo(() => {
    const actions = pluginActions?.subtitle_actions ?? [];
    const formats = format ? [format] : [];
    const matching = actions.filter((action) => {
      if (!action.supports_preview) return false;
      if (mediaType && !actionMatchesMediaTypes(action, [mediaType])) {
        return false;
      }
      return actionMatchesFormats(action, formats);
    });
    return groupPluginActions(matching);
  }, [format, mediaType, pluginActions]);

  const toolbarRef = useRef<HTMLDivElement | null>(null);

  const getToolbarButtons = useCallback((): HTMLButtonElement[] => {
    const root = toolbarRef.current;
    if (!root) return [];
    return Array.from(
      root.querySelectorAll<HTMLButtonElement>("button:not(:disabled)"),
    ).filter((btn) => btn.closest('[role="menu"]') === null);
  }, []);

  const syncRovingTabIndex = useCallback(
    (activeButton?: HTMLButtonElement | null) => {
      const buttons = getToolbarButtons();
      if (buttons.length === 0) return;
      const target =
        (activeButton && buttons.includes(activeButton)
          ? activeButton
          : buttons.find((btn) => btn.tabIndex === 0)) ?? buttons[0];
      for (const btn of buttons) {
        btn.tabIndex = btn === target ? 0 : -1;
      }
    },
    [getToolbarButtons],
  );

  useEffect(() => {
    syncRovingTabIndex();
  }, [
    syncRovingTabIndex,
    canUndo,
    canRedo,
    canSaveAs,
    saveDisabled,
    translating,
    canTranslate,
    previewGroups.length,
    bookmarkCount,
  ]);

  const handleToolbarFocusCapture = useCallback(
    (event: FocusEvent<HTMLDivElement>) => {
      const target = event.target as HTMLElement | null;
      if (target instanceof HTMLButtonElement) {
        syncRovingTabIndex(target);
      }
    },
    [syncRovingTabIndex],
  );

  const handleToolbarKeyDown = useCallback(
    (event: KeyboardEvent<HTMLDivElement>) => {
      if (
        event.key !== "ArrowRight" &&
        event.key !== "ArrowLeft" &&
        event.key !== "Home" &&
        event.key !== "End"
      ) {
        return;
      }
      const target = event.target as HTMLElement | null;
      if (!(target instanceof HTMLButtonElement)) return;
      const buttons = getToolbarButtons();
      const idx = buttons.indexOf(target);
      if (idx === -1) return;

      event.preventDefault();
      let nextIndex = idx;
      if (event.key === "ArrowRight") {
        nextIndex = (idx + 1) % buttons.length;
      } else if (event.key === "ArrowLeft") {
        nextIndex = (idx - 1 + buttons.length) % buttons.length;
      } else if (event.key === "Home") {
        nextIndex = 0;
      } else if (event.key === "End") {
        nextIndex = buttons.length - 1;
      }
      const nextButton = buttons[nextIndex];
      syncRovingTabIndex(nextButton);
      nextButton.focus();
    },
    [getToolbarButtons, syncRovingTabIndex],
  );

  return (
    <Group
      ref={toolbarRef}
      role="toolbar"
      aria-label="Editor toolbar"
      aria-orientation="horizontal"
      onFocusCapture={handleToolbarFocusCapture}
      onKeyDown={handleToolbarKeyDown}
      gap="xs"
      wrap="nowrap"
      justify="space-between"
      style={{
        height: 40,
        background: "var(--bz-surface-base)",
        borderBottom: "1px solid var(--bz-border-card)",
        padding: "0 12px",
        flexShrink: 0,
      }}
    >
      <Group gap="xs" wrap="nowrap">
        {/* File ops */}
        <Group gap={4} wrap="nowrap">
          <Tooltip label="Save (Ctrl+S)" position="bottom" withArrow>
            <div style={{ position: "relative", display: "inline-flex" }}>
              <ActionIcon
                size="sm"
                variant="subtle"
                color="gray"
                disabled={saveDisabled}
                onClick={() => onAction("save")}
                aria-label="Save"
              >
                <FontAwesomeIcon icon={faSave} />
              </ActionIcon>
              {dirty && (
                <div
                  style={{
                    position: "absolute",
                    top: 2,
                    right: 2,
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    background: "#f59e0b",
                    pointerEvents: "none",
                  }}
                />
              )}
            </div>
          </Tooltip>
          <Tooltip label="Upload" position="bottom" withArrow>
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              onClick={() => onAction("upload")}
              aria-label="Upload"
            >
              <FontAwesomeIcon icon={faUpload} />
            </ActionIcon>
          </Tooltip>
          <Tooltip label="Download" position="bottom" withArrow>
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              onClick={() => onAction("download")}
              aria-label="Download"
            >
              <FontAwesomeIcon icon={faDownload} />
            </ActionIcon>
          </Tooltip>
          {canSaveAs && (
            <Tooltip
              label="Save As (different language)"
              position="bottom"
              withArrow
            >
              <ActionIcon
                size="sm"
                variant="subtle"
                color="gray"
                onClick={() => onAction("saveAs")}
                aria-label="Save As"
              >
                <FontAwesomeIcon icon={faCopy} />
              </ActionIcon>
            </Tooltip>
          )}
        </Group>

        <Divider />

        {/* Edit ops */}
        <Group gap={4} wrap="nowrap">
          <Tooltip label="Undo (Ctrl+Z)" position="bottom" withArrow>
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              disabled={!canUndo}
              onClick={() => onAction("undo")}
              aria-label="Undo"
            >
              <FontAwesomeIcon icon={faUndo} />
            </ActionIcon>
          </Tooltip>
          <Tooltip label="Redo (Ctrl+Y)" position="bottom" withArrow>
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              disabled={!canRedo}
              onClick={() => onAction("redo")}
              aria-label="Redo"
            >
              <FontAwesomeIcon icon={faRedo} />
            </ActionIcon>
          </Tooltip>
          <Tooltip label="Search/Replace (Ctrl+F)" position="bottom" withArrow>
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              onClick={() => onAction("search")}
              aria-label="Search/Replace"
            >
              <FontAwesomeIcon icon={faSearch} />
            </ActionIcon>
          </Tooltip>
          <Tooltip label="Quality Control" position="bottom" withArrow>
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              onClick={() => onAction("qc")}
              aria-label="Quality Control"
            >
              <FontAwesomeIcon icon={faClipboardCheck} />
            </ActionIcon>
          </Tooltip>
          <Tooltip label="Timing Tools" position="bottom" withArrow>
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              onClick={() => onAction("timing")}
              aria-label="Timing Tools"
            >
              <FontAwesomeIcon icon={faClock} />
            </ActionIcon>
          </Tooltip>
        </Group>

        <Divider />

        {/* Cue ops */}
        <Group gap={4} wrap="nowrap">
          <Tooltip
            label="Add Cue (Ctrl+Shift+Enter)"
            position="bottom"
            withArrow
          >
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              onClick={() => onAction("addCue")}
              aria-label="Add Cue"
            >
              <FontAwesomeIcon icon={faPlus} />
            </ActionIcon>
          </Tooltip>
          <Tooltip label="Split Cue (Ctrl+Shift+S)" position="bottom" withArrow>
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              onClick={() => onAction("split")}
              aria-label="Split Cue"
            >
              <FontAwesomeIcon icon={faScissors} />
            </ActionIcon>
          </Tooltip>
          <Tooltip
            label="Merge Cues (Ctrl+Shift+M)"
            position="bottom"
            withArrow
          >
            <ActionIcon
              size="sm"
              variant="subtle"
              color="gray"
              onClick={() => onAction("merge")}
              aria-label="Merge Cues"
            >
              <FontAwesomeIcon icon={faLink} />
            </ActionIcon>
          </Tooltip>
          <Tooltip label="Delete Cue (Ctrl+Del)" position="bottom" withArrow>
            <ActionIcon
              size="sm"
              variant="subtle"
              color="red"
              onClick={() => onAction("delete")}
              aria-label="Delete Cue"
            >
              <FontAwesomeIcon icon={faTrash} />
            </ActionIcon>
          </Tooltip>
        </Group>

        <Divider />

        {/* Reference + AI ops */}
        <Group gap={4} wrap="nowrap">
          <Tooltip
            label="Reference Subtitle (Ctrl+Shift+R)"
            position="bottom"
            withArrow
          >
            <ActionIcon
              size="sm"
              variant="subtle"
              color={referenceActive ? "teal" : "gray"}
              onClick={() => onAction("reference")}
              aria-label="Reference Subtitle"
            >
              <FontAwesomeIcon icon={faBook} />
            </ActionIcon>
          </Tooltip>
          {allowTranslate && (
            <Tooltip
              label={canTranslate ? "AI Translate (Alt+T)" : translation.reason}
              position="bottom"
              withArrow
            >
              <ActionIcon
                size="sm"
                variant="subtle"
                color={translating ? "violet" : "gray"}
                // A natively disabled button never fires the pointer events a
                // tooltip needs, so the reason would never show. The closed gate
                // travels as data-disabled with a guarded click instead: the
                // tooltip opens and the click does nothing.
                data-disabled={!canTranslate || undefined}
                style={{
                  opacity: canTranslate ? undefined : 0.5,
                  cursor: canTranslate ? undefined : "not-allowed",
                }}
                onClick={() => {
                  if (!canTranslate) return;
                  onAction("translate");
                }}
                aria-label="AI Translate"
              >
                <FontAwesomeIcon
                  icon={translating ? faSpinner : faLanguage}
                  spin={translating}
                />
              </ActionIcon>
            </Tooltip>
          )}
          {previewGroups.length > 0 && (
            <Menu shadow="md" width={240} position="bottom-start" withinPortal>
              <Menu.Target>
                <Tooltip label="Plugin Tools" position="bottom" withArrow>
                  <ActionIcon
                    size="sm"
                    variant="subtle"
                    color="gray"
                    disabled={pluginActionDisabled}
                    aria-label="Plugin Tools"
                  >
                    <FontAwesomeIcon icon={faPlug} />
                  </ActionIcon>
                </Tooltip>
              </Menu.Target>
              <Menu.Dropdown>
                {previewGroups.map((bucket, index) => (
                  <Fragment key={bucket.group}>
                    {index > 0 && <Menu.Divider />}
                    <Menu.Label>{bucket.group}</Menu.Label>
                    {bucket.actions.map((action) => (
                      <Menu.Item
                        key={`${action.plugin_id}:${action.id}`}
                        leftSection={<FontAwesomeIcon icon={faPlug} />}
                        onClick={() => onSelectPluginAction?.(action)}
                      >
                        {action.label}
                      </Menu.Item>
                    ))}
                  </Fragment>
                ))}
              </Menu.Dropdown>
            </Menu>
          )}
        </Group>
      </Group>

      {/* Right side: filters, shortcuts, badges */}
      <Group gap="xs" wrap="nowrap">
        <Tooltip
          label={
            bookmarkCount > 0
              ? `Show bookmarked only (${bookmarkCount})`
              : "No bookmarks (Ctrl+B to bookmark)"
          }
          position="bottom"
          withArrow
        >
          <ActionIcon
            size="sm"
            variant="subtle"
            color={bookmarkFilterActive ? "yellow" : "gray"}
            onClick={onToggleBookmarkFilter}
            disabled={bookmarkCount === 0}
            aria-label="Filter bookmarked"
            aria-pressed={bookmarkFilterActive}
          >
            <FontAwesomeIcon icon={faBookmark} />
          </ActionIcon>
        </Tooltip>
        <Tooltip label="Keyboard shortcuts (?)" position="bottom" withArrow>
          <ActionIcon
            size="sm"
            variant="subtle"
            color="gray"
            onClick={onShowShortcuts}
            aria-label="Keyboard shortcuts"
          >
            <FontAwesomeIcon icon={faKeyboard} />
          </ActionIcon>
        </Tooltip>
        <Divider />
        <Badge size="sm" variant="filled" color="dark" radius="sm">
          {format.toUpperCase()}
        </Badge>
        <Badge size="sm" variant="filled" color="dark" radius="sm">
          {language}
        </Badge>
      </Group>
    </Group>
  );
}

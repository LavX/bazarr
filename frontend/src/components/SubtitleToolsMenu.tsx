import {
  FunctionComponent,
  ReactElement,
  ReactNode,
  useCallback,
  useMemo,
} from "react";
import {
  Divider,
  List,
  Menu,
  MenuProps,
  ScrollArea,
  Stack,
  Text,
  Tooltip,
} from "@mantine/core";
import {
  faAlignJustify,
  faCheck,
  faClock,
  faClosedCaptioning,
  faCloudUploadAlt,
  faCode,
  faDownload,
  faExchangeAlt,
  faEye,
  faEyeSlash,
  faFaceGrinStars,
  faFileExport,
  faFilm,
  faImage,
  faLanguage,
  faMagic,
  faMicrophone,
  faPaintBrush,
  faPencil,
  faPlay,
  faPlug,
  faRotateRight,
  faSearch,
  faSearchPlus,
  faSpellCheck,
  faStar,
  faTextHeight,
  faTrash,
  IconDefinition,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  useEmbeddedTrackExtract,
  useEmbeddedTrackOcr,
  usePermissions,
  useSubtitleAction,
} from "@/apis/hooks";
import {
  actionMatchesFormats,
  actionMatchesMediaTypes,
  extractSubtitleFormat,
  groupPluginActions,
  normalizeSubtitleFormat,
  usePluginActions,
} from "@/apis/hooks/pluginTools";
import type { PluginMediaType } from "@/apis/raw/pluginTools";
import { ColorToolModal } from "@/components/forms/ColorToolForm";
import { FrameRateModal } from "@/components/forms/FrameRateForm";
import {
  MissingTranslationModal,
  OCR_TRANSLATE_NOTE,
} from "@/components/forms/MissingTranslationForm";
import { ScoreOverrideModal } from "@/components/forms/ScoreOverrideForm";
import { TimeOffsetModal } from "@/components/forms/TimeOffsetForm";
import { TranslationModal } from "@/components/forms/TranslationForm";
import {
  PluginActionModal,
  type PluginActionTarget,
} from "@/components/modals/PluginActionModal";
import ResponsiveMenu from "@/components/ResponsiveMenu";
import { useModals } from "@/modules/modals";
import { ModalComponent } from "@/modules/modals/WithModal";
import { fromPython } from "@/utilities";
import { basename } from "@/utilities/files";
import {
  embeddedTrackLabel,
  isBitmapCodec,
  isOcrCodec,
  subtitleCodecLabel,
} from "@/utilities/subtitles";
import { SyncSubtitleModal } from "./forms/SyncSubtitleForm";
import { TwoPointFitModal } from "./forms/TwoPointFit";

export interface ToolOptions {
  key: string;
  icon: IconDefinition;
  name: string;
  modal?: ModalComponent<{
    selections: FormType.ModifySubtitle[];
  }>;
}

export interface ToolGroup {
  label: string;
  icon: IconDefinition;
  tools: ToolOptions[];
}

/** An embedded (in-container) track, its codec and optional 0-based stream index. */
export interface EmbeddedTrack {
  codec?: string | null;
  stream_index?: number | null;
}

/**
 * How the menu treats a row. An embedded track with an image-based codec
 * (PGS, VobSub, DVB) can only be copied out as it is; any other embedded
 * track, including one whose codec is not known yet, is text.
 */
export function embeddedMenuMode(
  embeddedTrack: EmbeddedTrack | undefined,
): "text" | "bitmap" | null {
  if (!embeddedTrack) {
    return null;
  }
  return isBitmapCodec(embeddedTrack.codec) ? "bitmap" : "text";
}

export function bitmapTrackNote(codec: string | null | undefined): string {
  const label = subtitleCodecLabel(codec) ?? "bitmap";
  if (isOcrCodec(codec)) {
    return `Image-based track (${label}): the tools, Translate, View, Edit and Download need text. OCR to text reads it into an SRT; Extract to file copies it out as it is, for players.`;
  }
  return `Image-based track (${label}): the tools, Translate, View, Edit and Download need text, and OCR cannot read ${label} tracks. Extract to file copies it out as it is, for players.`;
}

export const OCR_TOOLTIP =
  "Reads the image subtitles with Tesseract and writes an SRT next to the video. Italics are not preserved.";

export function useToolGroups() {
  return useMemo<ToolGroup[]>(
    () => [
      {
        label: "Sync & Timing",
        icon: faClock,
        tools: [
          {
            key: "sync",
            icon: faPlay,
            name: "Sync...",
            modal: SyncSubtitleModal,
          },
          {
            key: "change_frame_rate",
            icon: faFilm,
            name: "Change Frame Rate...",
            modal: FrameRateModal,
          },
          {
            key: "adjust_time",
            icon: faClock,
            name: "Adjust Times...",
            modal: TimeOffsetModal,
          },
          {
            key: "two_point_fit",
            icon: faAlignJustify,
            name: "Two-Point Fit...",
            modal: TwoPointFitModal,
          },
        ],
      },
      {
        label: "Cleanup & Style",
        icon: faMagic,
        tools: [
          {
            key: "remove_HI",
            icon: faClosedCaptioning,
            name: "Remove HI Tags",
          },
          {
            key: "remove_tags",
            icon: faCode,
            name: "Remove Style Tags",
          },
          {
            key: "emoji",
            icon: faFaceGrinStars,
            name: "Remove Emoji",
          },
          {
            key: "OCR_fixes",
            icon: faImage,
            name: "OCR Fixes",
          },
          {
            key: "common",
            icon: faMagic,
            name: "Common Fixes",
          },
          {
            key: "fix_uppercase",
            icon: faTextHeight,
            name: "Fix Uppercase",
          },
          {
            key: "reverse_rtl",
            icon: faExchangeAlt,
            name: "Reverse RTL",
          },
          {
            key: "add_color",
            icon: faPaintBrush,
            name: "Add Color...",
            modal: ColorToolModal,
          },
        ],
      },
    ],
    [],
  );
}

function useTools() {
  const groups = useToolGroups();
  return useMemo<ToolOptions[]>(() => groups.flatMap((g) => g.tools), [groups]);
}

interface Props {
  selections: FormType.ModifySubtitle[];
  children?: ReactElement;
  menu?: Omit<MenuProps, "children">;
  readOnly?: boolean;
  canSync?: boolean;
  canTranslate?: boolean;
  canSearch?: boolean;
  canManualSearch?: boolean;
  canTranscribe?: boolean;
  canUpload?: boolean;
  fileActions?: boolean;
  extraActions?: ReactNode;
  allowSearchExisting?: boolean;
  onAction?: (
    action:
      | "delete"
      | "search"
      | "manual-search"
      | "transcribe"
      | "upload"
      | "view"
      | "edit"
      | "compare-sync"
      | "rebuild"
      | "download"
      | "hide"
      | "pin-provisional",
  ) => void;
  canCompareSyncOutputs?: boolean;
  /**
   * View and Edit open one subtitle in the editor. Off where the caller has
   * no single subtitle to open (Mass Edit), so they show as unavailable
   * instead of closing the dialog and doing nothing.
   */
  canOpenInEditor?: boolean;
  // When true: hide the editing tool groups (sync, cleanup, style) and show
  // a Rebuild action at the top. Used for combined-subtitle artifact rows.
  isCombinedOutput?: boolean;
  // For missing subtitle translation
  missingLanguage?: Subtitle;
  translationSources?: Subtitle[];
  mediaId?: number;
  mediaType?: PluginMediaType;
  subtitleFormat?: string | null;
  // Owning Sonarr/Radarr instance id (#156) for the missing-subtitle translate
  // path, which builds its ModifySubtitle form explicitly from mediaId/mediaType.
  arrInstanceId?: number;
  /**
   * Set when the selection refers to an embedded (in-container) track. A text
   * track runs every tool through Extract to file; an image-based one offers
   * Extract to file only. The red slot hides the track instead of deleting a
   * file.
   */
  embeddedTrack?: EmbeddedTrack;
  /** How the Hide track confirmation names the track, "English (HI)". */
  trackLabel?: string;
  /** Human-readable media title for missing-subtitle action targets, e.g. "S01E03 In a Lonely Place". */
  mediaLabel?: string;
  /**
   * Every embedded track the Hide takes, one label each. Tracks are told
   * apart by language, HI and forced only, so an SRT and a PGS English track
   * go together. Defaults to the one track.
   */
  coveredTracks?: string[];
  /** True when the selected external subtitle is a provisional AI sidecar. */
  provisionalAi?: boolean;
}

const SubtitleToolsMenu: FunctionComponent<Props> = ({
  selections,
  children,
  menu,
  readOnly = false,
  canSync = true,
  canTranslate = true,
  canSearch = true,
  canManualSearch = false,
  canTranscribe = false,
  canUpload = false,
  fileActions = true,
  extraActions,
  allowSearchExisting = false,
  onAction,
  canCompareSyncOutputs = false,
  canOpenInEditor = true,
  isCombinedOutput = false,
  missingLanguage,
  translationSources,
  mediaId,
  mediaType,
  subtitleFormat,
  arrInstanceId,
  embeddedTrack,
  trackLabel,
  mediaLabel,
  coveredTracks,
  provisionalAi = false,
}) => {
  const { can } = usePermissions();
  const effectiveReadOnly = readOnly || !can("subtitles.write");
  const effectiveCanTranslate =
    !effectiveReadOnly && canTranslate && can("subtitles.translate");
  const { mutate } = useSubtitleAction();
  const extract = useEmbeddedTrackExtract();
  const ocr = useEmbeddedTrackOcr();
  // An embedded row's codec and stream index travel with every action on it:
  // two tracks of one language stay distinct and the backend picks the exact stream.
  const rowCodec =
    missingLanguage || !embeddedTrack ? undefined : embeddedTrack.codec;
  const rowStreamIndex =
    missingLanguage || !embeddedTrack ? undefined : embeddedTrack.stream_index;
  const actionSelections = useMemo(
    () =>
      rowCodec != null || rowStreamIndex != null
        ? selections.map((s) => ({
            ...s,
            ...(rowCodec ? { codec: rowCodec } : {}),
            ...(rowStreamIndex != null
              ? {
                  // eslint-disable-next-line camelcase
                  stream_index: rowStreamIndex,
                }
              : {}),
          }))
        : selections,
    [rowCodec, rowStreamIndex, selections],
  );

  const process = useCallback(
    (action: string) => {
      // Each selection is queued as its own backend job, so the request
      // returns at once and the job reports through the jobs drawer.
      actionSelections.forEach((s) => {
        const form: FormType.ModifySubtitle = {
          id: s.id,
          type: s.type,
          language: s.language,
          path: s.path,
          hi: s.hi,
          forced: s.forced,
          // eslint-disable-next-line camelcase
          arr_instance_id: s.arr_instance_id,
          codec: s.codec,
          // eslint-disable-next-line camelcase
          stream_index: s.stream_index,
        };
        mutate({ action, form: s.type === "source" ? s : form });
      });
    },
    [mutate, actionSelections],
  );

  const toolGroups = useToolGroups();
  const modals = useModals();
  const { data: pluginActions } = usePluginActions();

  // A manual score belongs to an existing subtitle file.
  const isSource = selections.some((selection) => selection.type === "source");
  const hasScoreItem = !isCombinedOutput && !missingLanguage && !isSource;

  const disabledTools = selections.length === 0;
  const isMissing = !!missingLanguage;
  const hasSources = (translationSources ?? []).length > 0;
  const embeddedMode = isMissing ? null : embeddedMenuMode(embeddedTrack);
  const isEmbedded = embeddedMode !== null;

  const pluginActionGroups = useMemo(() => {
    const actions = pluginActions?.subtitle_actions ?? [];
    if (actions.length === 0) return [];
    const mediaTypes =
      actionSelections.length > 0
        ? Array.from(new Set(actionSelections.map((s) => s.type)))
        : mediaType
          ? [mediaType]
          : [];
    if (mediaTypes.length === 0) return [];

    const formats = subtitleFormat
      ? [normalizeSubtitleFormat(subtitleFormat)]
      : Array.from(
          new Set(
            actionSelections
              .map((s) => extractSubtitleFormat(s.path))
              .filter((fmt): fmt is string => fmt !== null),
          ),
        );

    const matching = actions.filter((action) => {
      if (
        isMissing &&
        (action.requires_existing_subtitle ||
          action.op !== "run" ||
          mediaId === undefined)
      ) {
        return false;
      }
      if (!actionMatchesMediaTypes(action, mediaTypes)) {
        return false;
      }
      return actionMatchesFormats(action, formats);
    });
    return groupPluginActions(matching);
  }, [
    actionSelections,
    isMissing,
    mediaId,
    mediaType,
    pluginActions,
    subtitleFormat,
  ]);

  const showDirectTranslate =
    !isMissing && !isCombinedOutput && effectiveCanTranslate;
  const directTranslateDisabled = disabledTools || embeddedMode === "bitmap";
  const scoreDisabled =
    disabledTools || embeddedMode === "bitmap" || isEmbedded;

  const subPosition =
    menu?.position?.startsWith("bottom") || menu?.position?.startsWith("right")
      ? "right-start"
      : "left-start";

  const renderPluginActionGroups = () =>
    pluginActionGroups.map((group) => (
      <ResponsiveMenu.Sub
        key={`plugin-group:${group.group}`}
        label={group.group}
        leftSection={<FontAwesomeIcon icon={faPlug} />}
        subProps={{ position: subPosition }}
      >
        {group.actions.map((action) => {
          const actionDisabled = isMissing
            ? mediaId === undefined || !mediaType
            : disabledTools ||
              embeddedMode === "bitmap" ||
              (action.requires_existing_subtitle &&
                actionSelections.some((s) => !s.path));
          return (
            <Menu.Item
              key={`${action.plugin_id}:${action.id}`}
              disabled={actionDisabled}
              leftSection={<FontAwesomeIcon icon={faPlug} />}
              onClick={() => {
                if (actionDisabled) return;
                const langLabel = trackLabel ?? missingLanguage?.name;
                const missingTargetLabel =
                  mediaLabel && langLabel
                    ? `${mediaLabel} (${langLabel})`
                    : (mediaLabel ?? langLabel);
                const targets: PluginActionTarget[] = isMissing
                  ? [
                      {
                        mediaType: mediaType!,
                        id: mediaId!,
                        arrInstanceId,
                        label: missingTargetLabel,
                      },
                    ]
                  : actionSelections.map((s) => ({
                      mediaType: s.type,
                      id: s.id,
                      arrInstanceId: s.arr_instance_id,
                      subtitleRef: {
                        language: s.language,
                        hi: fromPython(s.hi),
                        forced: fromPython(s.forced),
                        ...(s.path ? { filename: basename(s.path) } : {}),
                      },
                      label: s.path ? basename(s.path) : s.language,
                      validateSource: s.validateSource
                        ? () => s.validateSource!()
                        : undefined,
                    }));
                modals.openContextModal(
                  PluginActionModal,
                  {
                    action,
                    targets,
                    initialTargetLanguage: isMissing
                      ? missingLanguage?.code2
                      : undefined,
                  },
                  { title: action.label },
                );
              }}
            >
              {action.label}
            </Menu.Item>
          );
        })}
      </ResponsiveMenu.Sub>
    ));

  if (isMissing) {
    if (effectiveReadOnly) {
      return children ?? null;
    }
    const hasMissingPrimary =
      (canSearch && onAction !== undefined) ||
      (canManualSearch && onAction !== undefined) ||
      effectiveCanTranslate ||
      (canTranscribe && onAction !== undefined) ||
      (canUpload && onAction !== undefined) ||
      (fileActions && onAction !== undefined && canOpenInEditor);

    return (
      <ResponsiveMenu
        withArrow
        withinPortal
        position="left-end"
        middlewares={{ flip: true, shift: { padding: 8 } }}
        sheetTitle={trackLabel ?? "Missing subtitle actions"}
        {...menu}
      >
        <Menu.Target>{children}</Menu.Target>
        <ResponsiveMenu.Dropdown>
          {canSearch && onAction !== undefined && (
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faSearch} />}
              onClick={() => {
                onAction("search");
              }}
            >
              Search
            </Menu.Item>
          )}
          {canManualSearch && onAction !== undefined && (
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faSearchPlus} />}
              onClick={() => {
                onAction("manual-search");
              }}
            >
              Manual Search...
            </Menu.Item>
          )}
          {effectiveCanTranslate && hasSources && (
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faLanguage} />}
              onClick={() => {
                if (!mediaType) return;
                const targetLabel = embeddedTrackLabel(missingLanguage!);
                modals.openContextModal(
                  MissingTranslationModal,
                  {
                    missingLanguage: missingLanguage!,
                    translationSources: translationSources!,
                    mediaId: mediaId!,
                    mediaType,
                    arrInstanceId,
                  },
                  {
                    title: `Translate to ${targetLabel}`,
                  },
                );
              }}
            >
              Translate...
            </Menu.Item>
          )}
          {effectiveCanTranslate && !hasSources && (
            <Menu.Item
              disabled
              leftSection={<FontAwesomeIcon icon={faLanguage} />}
            >
              No source subtitles to translate from
            </Menu.Item>
          )}
          {canTranscribe && onAction !== undefined && (
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faMicrophone} />}
              onClick={() => {
                onAction("transcribe");
              }}
            >
              Transcribe with WhisperAI...
            </Menu.Item>
          )}
          {canUpload && onAction !== undefined && (
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faCloudUploadAlt} />}
              onClick={() => {
                onAction("upload");
              }}
            >
              Upload...
            </Menu.Item>
          )}
          {fileActions && onAction !== undefined && canOpenInEditor && (
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faPencil} />}
              onClick={() => {
                onAction("edit");
              }}
            >
              {canUpload ? "Create in Editor" : "Create / Upload"}
            </Menu.Item>
          )}
          {pluginActionGroups.length > 0 && (
            <>
              {hasMissingPrimary && <Divider />}
              {renderPluginActionGroups()}
            </>
          )}
          {extraActions && (
            <>
              {(hasMissingPrimary || pluginActionGroups.length > 0) && (
                <Divider />
              )}
              {extraActions}
            </>
          )}
        </ResponsiveMenu.Dropdown>
      </ResponsiveMenu>
    );
  }

  if (effectiveReadOnly) {
    return (
      <ResponsiveMenu
        withArrow
        withinPortal
        position="left-end"
        middlewares={{ flip: true, shift: { padding: 8 } }}
        sheetTitle={trackLabel ?? "Subtitle actions"}
        {...menu}
      >
        <Menu.Target>{children}</Menu.Target>
        <ResponsiveMenu.Dropdown>
          {embeddedMode === "bitmap" && (
            <Text size="xs" c="dimmed" px="sm" py={6} maw={260}>
              {bitmapTrackNote(embeddedTrack?.codec)}
            </Text>
          )}
          {fileActions && (
            <>
              <Menu.Item
                disabled={
                  selections.length === 0 ||
                  onAction === undefined ||
                  embeddedMode === "bitmap" ||
                  !canOpenInEditor
                }
                leftSection={<FontAwesomeIcon icon={faEye}></FontAwesomeIcon>}
                onClick={() => {
                  onAction?.("view");
                }}
              >
                View
              </Menu.Item>
              <Menu.Item
                disabled={
                  selections.length === 0 ||
                  onAction === undefined ||
                  embeddedMode === "bitmap"
                }
                leftSection={
                  <FontAwesomeIcon icon={faDownload}></FontAwesomeIcon>
                }
                onClick={() => {
                  onAction?.("download");
                }}
              >
                Download
              </Menu.Item>
            </>
          )}
        </ResponsiveMenu.Dropdown>
      </ResponsiveMenu>
    );
  }

  return (
    <ResponsiveMenu
      withArrow
      withinPortal
      position="left-end"
      middlewares={{ flip: true, shift: { padding: 8 } }}
      sheetTitle={trackLabel ?? "Subtitle actions"}
      {...menu}
    >
      <Menu.Target>{children}</Menu.Target>
      <ResponsiveMenu.Dropdown>
        {embeddedMode === "bitmap" && (
          <Text size="xs" c="dimmed" px="sm" py={6} maw={260}>
            {bitmapTrackNote(embeddedTrack?.codec)}
          </Text>
        )}
        {isCombinedOutput && (
          <Menu.Item
            disabled={onAction === undefined}
            leftSection={<FontAwesomeIcon icon={faRotateRight} />}
            onClick={() => onAction?.("rebuild")}
          >
            Rebuild
          </Menu.Item>
        )}
        {embeddedMode === "bitmap" && isOcrCodec(embeddedTrack?.codec) && (
          // No confirmation: the job in Jobs is the feedback.
          <Tooltip label={OCR_TOOLTIP} position="left" multiline w={260}>
            <Menu.Item
              disabled={selections.length === 0}
              leftSection={<FontAwesomeIcon icon={faSpellCheck} />}
              onClick={() => {
                ocr.mutate({
                  ...selections[0],
                  codec: embeddedTrack?.codec ?? undefined,
                  // eslint-disable-next-line camelcase
                  stream_index: embeddedTrack?.stream_index ?? undefined,
                });
              }}
            >
              OCR to text...
            </Menu.Item>
          </Tooltip>
        )}
        {isEmbedded && (
          <Menu.Item
            disabled={selections.length === 0}
            leftSection={
              <FontAwesomeIcon icon={faFileExport}></FontAwesomeIcon>
            }
            onClick={() => {
              extract.mutate(actionSelections[0]);
            }}
          >
            Extract to file
          </Menu.Item>
        )}
        {showDirectTranslate && (
          <Menu.Item
            disabled={directTranslateDisabled}
            leftSection={<FontAwesomeIcon icon={faLanguage} />}
            onClick={() => {
              if (directTranslateDisabled) return;
              modals.openContextModal(TranslationModal, {
                selections: actionSelections,
              });
            }}
          >
            Translate...
          </Menu.Item>
        )}
        {canCompareSyncOutputs && (
          <Menu.Item
            disabled={onAction === undefined}
            leftSection={
              <FontAwesomeIcon icon={faExchangeAlt}></FontAwesomeIcon>
            }
            onClick={() => {
              onAction?.("compare-sync");
            }}
          >
            Compare Sync Outputs
          </Menu.Item>
        )}
        {/* View, Edit and Download read an embedded text track out of the
            video (?source=embedded); an image-based one has no text. */}
        {fileActions && (
          <>
            <Menu.Item
              disabled={
                selections.length === 0 ||
                onAction === undefined ||
                embeddedMode === "bitmap" ||
                !canOpenInEditor
              }
              leftSection={<FontAwesomeIcon icon={faEye}></FontAwesomeIcon>}
              onClick={() => {
                onAction?.("view");
              }}
            >
              View
            </Menu.Item>
            <Menu.Item
              disabled={
                onAction === undefined ||
                embeddedMode === "bitmap" ||
                !canOpenInEditor
              }
              leftSection={<FontAwesomeIcon icon={faPencil}></FontAwesomeIcon>}
              onClick={() => {
                onAction?.("edit");
              }}
            >
              {isCombinedOutput || selections.length > 0
                ? "Edit"
                : "Create / Upload"}
            </Menu.Item>
            {/* An embedded text track downloads as the file Save would write */}
            <Menu.Item
              disabled={
                selections.length === 0 ||
                onAction === undefined ||
                embeddedMode === "bitmap"
              }
              leftSection={
                <FontAwesomeIcon icon={faDownload}></FontAwesomeIcon>
              }
              onClick={() => {
                onAction?.("download");
              }}
            >
              Download
            </Menu.Item>
          </>
        )}
        {fileActions && !isSource && !isCombinedOutput && (
          <Menu.Item
            disabled={
              (selections.length !== 0 && !allowSearchExisting) ||
              onAction === undefined ||
              isEmbedded
            }
            leftSection={<FontAwesomeIcon icon={faSearch}></FontAwesomeIcon>}
            onClick={() => {
              onAction?.("search");
            }}
          >
            Search
          </Menu.Item>
        )}
        <Divider />
        {toolGroups.map((group) => {
          const groupTools = group.tools.filter(
            (tool) => !(tool.key === "sync" && !canSync),
          );
          if (groupTools.length === 0) return null;
          return (
            <ResponsiveMenu.Sub
              key={group.label}
              label={group.label}
              leftSection={<FontAwesomeIcon icon={group.icon} />}
              subProps={{ position: subPosition }}
            >
              {groupTools.map((tool) => {
                // An image-based track has no text for any tool. On a text
                // track every tool runs on the file Extract to file writes,
                // except Two-Point Fit, whose lines are picked from a file.
                const toolDisabled =
                  disabledTools ||
                  embeddedMode === "bitmap" ||
                  (isEmbedded && tool.key === "two_point_fit");
                return (
                  <Menu.Item
                    key={tool.key}
                    disabled={toolDisabled}
                    leftSection={
                      <FontAwesomeIcon icon={tool.icon}></FontAwesomeIcon>
                    }
                    onClick={() => {
                      if (toolDisabled) return;
                      if (tool.modal) {
                        modals.openContextModal(tool.modal, {
                          selections: actionSelections,
                        });
                      } else {
                        process(tool.key);
                      }
                    }}
                  >
                    {tool.name}
                  </Menu.Item>
                );
              })}
            </ResponsiveMenu.Sub>
          );
        })}
        {hasScoreItem && (
          <Menu.Item
            disabled={scoreDisabled}
            leftSection={<FontAwesomeIcon icon={faStar} />}
            onClick={() => {
              if (scoreDisabled) return;
              modals.openContextModal(ScoreOverrideModal, {
                selections: actionSelections,
              });
            }}
          >
            Set Score...
          </Menu.Item>
        )}
        {!effectiveReadOnly && provisionalAi && !isEmbedded && (
          <Menu.Item
            disabled={selections.length === 0 || onAction === undefined}
            leftSection={<FontAwesomeIcon icon={faCheck} />}
            onClick={() => {
              onAction?.("pin-provisional");
            }}
          >
            Keep AI subtitle
          </Menu.Item>
        )}
        {renderPluginActionGroups()}
        <Divider />
        {extraActions}
        {isEmbedded && (
          // Bazarr+ never rewrites a media file, so on an embedded row the red
          // slot hides the track rather than deleting anything.
          <Menu.Item
            disabled={selections.length === 0 || onAction === undefined}
            color="red"
            leftSection={<FontAwesomeIcon icon={faEyeSlash}></FontAwesomeIcon>}
            onClick={() => {
              const language =
                trackLabel ?? selections[0]?.language ?? "this language";
              const tracks = coveredTracks ?? [language];
              modals.openConfirmModal({
                title: "Hide this embedded track?",
                size: "lg",
                children: (
                  <Stack gap="sm">
                    <Text size="sm">
                      Bazarr+ will stop listing this track for this title and
                      will treat {language} as wanted again. The media file is
                      not changed.
                    </Text>
                    <List>
                      {tracks.map((track, index) => (
                        <List.Item
                          key={`${index}:${track}`}
                        >{`${track} (embedded track)`}</List.Item>
                      ))}
                    </List>
                    {tracks.length > 1 && (
                      <Text size="sm" c="dimmed">
                        Bazarr+ tells embedded tracks apart only by language, HI
                        and forced, so these {tracks.length} tracks are hidden
                        together.
                      </Text>
                    )}
                  </Stack>
                ),
                onConfirm: () => {
                  onAction?.("hide");
                },
                labels: { confirm: "Hide track", cancel: "Cancel" },
                confirmProps: { color: "red" },
              });
            }}
          >
            Hide track...
          </Menu.Item>
        )}
        {!isEmbedded && (
          <Menu.Item
            disabled={selections.length === 0 || onAction === undefined}
            color="red"
            leftSection={<FontAwesomeIcon icon={faTrash}></FontAwesomeIcon>}
            onClick={() => {
              modals.openConfirmModal({
                title: "The following subtitles will be deleted",
                size: "lg",
                children: (
                  <ScrollArea style={{ maxHeight: "20rem" }}>
                    <List>
                      {selections.map((s) => (
                        <List.Item my="md" key={s.path}>
                          {s.path}
                        </List.Item>
                      ))}
                    </List>
                  </ScrollArea>
                ),
                onConfirm: () => {
                  onAction?.("delete");
                },
                labels: { confirm: "Delete", cancel: "Cancel" },
                confirmProps: { color: "red" },
              });
            }}
          >
            Delete...
          </Menu.Item>
        )}
      </ResponsiveMenu.Dropdown>
    </ResponsiveMenu>
  );
};

export default SubtitleToolsMenu;

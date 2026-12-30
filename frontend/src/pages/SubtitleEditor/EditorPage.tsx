import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
} from "react";
import {
  Link,
  useBlocker,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router";
import {
  Alert,
  Anchor,
  Badge,
  Breadcrumbs,
  Button,
  Center,
  Group,
  Loader,
  Menu,
  Modal,
  Select,
  Stack,
  Text,
} from "@mantine/core";
import { showNotification } from "@mantine/notifications";
import { useQueryClient } from "@tanstack/react-query";
import { useLanguages } from "@/apis/hooks/languages";
import { usePermissions } from "@/apis/hooks/session";
import {
  useSubtitleContent,
  useSubtitleCreate,
  useSubtitleSave,
} from "@/apis/hooks/subtitles";
import { useTranslationRefusal } from "@/apis/hooks/system";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import type { PluginSubtitleAction } from "@/apis/raw/pluginTools";
import PluginPreviewDiffModal from "@/components/modals/PluginPreviewDiffModal";
import { useSearchSource } from "@/contexts/UniversalSearch";
import { notification } from "@/modules/notification";
import {
  readStoredValue,
  removeStoredValue,
  writeStoredValue,
} from "@/utilities/browserStorage";
import { Environment } from "@/utilities/env";
import { saveBlobAs } from "@/utilities/files";
import { isCombinedOutputLanguageKey } from "@/utilities/subtitles";
import { cueId } from "./parsers/uuid";
import DetailPane, { type DetailPaneHandle } from "./DetailPane";
import {
  computeCueWarnings,
  createAddCue,
  createDeleteCues,
  createEditText,
  createEditTiming,
  createInitialDocumentState,
  createMergeCues,
  createReplaceCues,
  createSplitCue,
  type CueWarning,
  DEFAULT_QC_PRESET,
  detectGaps,
  type QCPreset,
  subtitleDocumentReducer,
} from "./document";
import EditableCueTable from "./EditableCueTable";
import { queueEditorTranslation } from "./editorJobs";
import {
  buildEditorAutosaveKey,
  buildEditorSubtitlesUrl,
  createFieldsForLanguageKey,
  editorBreadcrumb,
  editorSearchWithoutSource,
  readEditorCodec,
  readEditorSource,
  readEditorStreamIndex,
  readEditorSubtitlesPath,
} from "./editorScope";
import EditorToolbar from "./EditorToolbar";
import JumpToCue from "./JumpToCue";
import LineTranslationWatcher, {
  type LineTranslationJob,
} from "./LineTranslationWatcher";
import { detectFormat, getParser, parseReplacementSubtitle } from "./parsers";
import QCPanel from "./QCPanel";
import SearchReplace from "./SearchReplace";
import { createSubtitleSearchSource } from "./searchSource";
import { getSerializer } from "./serializers";
import ShortcutSheet from "./ShortcutSheet";
import StatusBar from "./StatusBar";
import TimingToolsPanel from "./TimingToolsPanel";
import TranslatePanel from "./TranslatePanel";
import type { Cue, ParseResult, SubtitleFormat } from "./types";
import type { VideoPreviewHandle } from "./VideoPreview";
import VideoPreview from "./VideoPreview";
import WaveformTimeline from "./WaveformTimeline";

// Escape regex special chars so a plain (non-regex) search treats "." etc.
// as literal characters.
function escapeRegExp(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function parseSubtitleContent(data: { format: string; content: string }) {
  try {
    return getParser(data.format as SubtitleFormat).parse(data.content);
  } catch {
    return null;
  }
}

export function findActiveCueIndex(cues: Cue[], playbackTimeMs: number) {
  return cues.findIndex(
    (cue) => playbackTimeMs >= cue.startMs && playbackTimeMs <= cue.endMs,
  );
}

export function getActiveCueText(cues: Cue[], playbackTimeMs: number) {
  const index = findActiveCueIndex(cues, playbackTimeMs);
  return index >= 0 ? cues[index].text : undefined;
}

export default function EditorPage() {
  const { can } = usePermissions();
  const canTranslate = can("subtitles.translate");
  const { mediaType, mediaId, language } = useParams();
  const [searchParams] = useSearchParams();
  const rawArrInstanceId = searchParams.get("arr_instance_id");
  const arrInstanceId =
    rawArrInstanceId === null ? undefined : Number(rawArrInstanceId);
  const scopedArrInstanceId = Number.isNaN(arrInstanceId)
    ? undefined
    : arrInstanceId;
  // ?source=embedded opens the track inside the video in create mode. The
  // editor's own navigation always drops it, with the row's codec: after
  // Save, and on Save As or a language switch, it works on files.
  const source = readEditorSource(searchParams);
  const codec = readEditorCodec(searchParams);
  const streamIndex = readEditorStreamIndex(searchParams);
  const subtitlesPath = readEditorSubtitlesPath(searchParams);
  const editorSearch = editorSearchWithoutSource(searchParams);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  // The editor's translate controls read a cached status, so the gate can
  // have closed since it was read: a 409 is where the server's reason gets
  // a say.
  const showTranslationRefusal = useTranslationRefusal();
  const editorPath = useCallback(
    (targetLanguage: string) => {
      const path = `/subtitles/edit/${mediaType}/${mediaId}/${encodeURIComponent(targetLanguage)}`;
      const next = new URLSearchParams(editorSearch);
      if (targetLanguage !== language) {
        next.delete("subtitles_path");
      }
      const query = next.toString();
      return query ? `${path}?${query}` : path;
    },
    [editorSearch, language, mediaId, mediaType],
  );

  // Fetch subtitle content
  const {
    data: queryResult,
    isLoading,
    error,
    isPlaceholderData,
    refetch: refetchSubtitle,
  } = useSubtitleContent(
    mediaType,
    mediaId ? Number(mediaId) : undefined,
    language,
    scopedArrInstanceId,
    source,
    codec,
    undefined,
    streamIndex,
    subtitlesPath,
  );

  const subtitleKey = JSON.stringify([
    mediaType,
    mediaId,
    scopedArrInstanceId,
    language,
    source,
    codec,
    streamIndex,
    subtitlesPath,
  ]);
  const fetchedData = queryResult?.data;
  const fetchedParseResult = useMemo(
    () => (fetchedData ? parseSubtitleContent(fetchedData) : null),
    [fetchedData],
  );
  // Source serialization must use the metadata of the cues we adopted.
  // Refetches can update the query cache without replacing the editor draft.
  const [sourceDocument, setSourceDocument] = useState<{
    key: string;
    revision: number;
    data: NonNullable<typeof fetchedData>;
    parsed: ParseResult;
  } | null>(null);
  const loadedSource =
    sourceDocument?.key === subtitleKey ? sourceDocument : null;
  const sourceRevision = loadedSource?.revision;
  const data = loadedSource?.data ?? fetchedData;
  const parseResult = loadedSource?.parsed ?? fetchedParseResult;
  const [createdSuccessfully, setCreatedSuccessfully] = useState(false);
  // An embedded track answers exists: false with its text, so it opens in
  // create mode already filled in, and Save creates the file. Placeholder
  // data is the subtitle the editor just left, shown until this one answers:
  // it says nothing about whether this one exists.
  const isNewSubtitle =
    !isPlaceholderData && data?.exists === false && !createdSuccessfully;
  const fromEmbedded = data?.source === "embedded";

  // Combined outputs (en:combined-hu) stack languages at shared timestamps. For
  // ASS that means one positioned cue per language, so we suppress the QC
  // overlap warning for them instead of treating the stack as an error.
  const isCombined = isCombinedOutputLanguageKey(language);

  // Format derived from data
  const format = (data?.format as SubtitleFormat) ?? "srt";
  const encoding = data?.encoding ?? "utf-8";

  // Document state
  const [docState, dispatch] = useReducer(
    subtitleDocumentReducer,
    [],
    createInitialDocumentState,
  );

  // Track whether we've loaded data into the reducer
  const loadedRef = useRef(false);
  // Mirror loadedRef as state so effects that must run AFTER load completes
  // (e.g. draft recovery) re-evaluate once the document is loaded.
  const [loaded, setLoaded] = useState(false);
  const etagRef = useRef<string>("");
  const [saveConflictKey, setSaveConflictKey] = useState<string | null>(null);
  const [isReloading, setIsReloading] = useState(false);
  const reloadPendingRef = useRef(false);
  // A failed reload keeps the current draft, including results from actions
  // already started. Only adopting a new document invalidates those results.
  const reloadVersionRef = useRef(0);

  const loadFetchedDocument = useCallback(
    (result: NonNullable<typeof queryResult>, parsed: ParseResult) => {
      if (mediaType === "source") {
        etagRef.current = result.etag?.replace(/^"|"$/g, "") ?? "";
        setSourceDocument({
          key: subtitleKey,
          revision: reloadVersionRef.current,
          data: result.data,
          parsed,
        });
      }
      dispatch({ type: "LOAD", cues: parsed.cues });
    },
    [mediaType, subtitleKey],
  );

  // Reset when switching to a different subtitle. The track inside the video
  // and the file that shares its language key are two subtitles, and so are
  // two text tracks of one key with different codecs: moving from one to the
  // other must load the other, or the next Save would write the first one's
  // text under the second one's name.
  const hasSaveConflict = saveConflictKey === subtitleKey;
  // A preview belongs to this visit to the subtitle and the cues it submitted.
  const syncDocument = useMemo(
    () => ({ subtitleKey, cues: docState.cues }),
    [subtitleKey, docState.cues],
  );
  const currentSyncDocumentRef = useRef<typeof syncDocument | null>(null);
  useLayoutEffect(() => {
    currentSyncDocumentRef.current = syncDocument;
    return () => {
      currentSyncDocumentRef.current = null;
    };
  }, [syncDocument]);
  const prevSubtitleKeyRef = useRef(subtitleKey);
  useEffect(() => {
    if (prevSubtitleKeyRef.current !== subtitleKey) {
      loadedRef.current = false;
      setLoaded(false);
      setCreatedSuccessfully(false);
      setSaveConflictKey(null);
      prevSubtitleKeyRef.current = subtitleKey;
    }
  }, [subtitleKey]);

  // Load cues into document state when data arrives. Placeholder data is the
  // subtitle the editor just left, shown until the new one answers; it is
  // never loaded as the new one.
  const serverEtag = queryResult?.etag?.replace(/^"|"$/g, "");
  useEffect(() => {
    if (!queryResult || !fetchedParseResult || isPlaceholderData) return;
    const sourceReplaced =
      mediaType === "source" && serverEtag && serverEtag !== etagRef.current;
    if (
      !loadedRef.current ||
      (sourceReplaced && !docState.dirty && !hasSaveConflict)
    ) {
      if (loadedRef.current) reloadVersionRef.current += 1;
      loadFetchedDocument(queryResult, fetchedParseResult);
      loadedRef.current = true;
      setLoaded(true);
    }
  }, [
    queryResult,
    fetchedParseResult,
    isPlaceholderData,
    loadFetchedDocument,
    mediaType,
    serverEtag,
    docState.dirty,
    hasSaveConflict,
  ]);

  // Auto-save to localStorage on every change (debounced 2s)
  const autoSaveKey = buildEditorAutosaveKey(
    mediaType,
    mediaId,
    language,
    scopedArrInstanceId,
    source,
    codec,
    subtitlesPath,
  );

  useEffect(() => {
    // Only persist a draft when there are actual unsaved edits, so opening an
    // untouched file never writes a phantom draft to localStorage.
    if (!autoSaveKey || docState.cues.length === 0 || !docState.dirty) return;
    const timer = setTimeout(() => {
      if (
        sourceRevision !== undefined &&
        sourceRevision !== reloadVersionRef.current
      )
        return;
      try {
        const serialized = getSerializer(format).serialize({
          metadata: parseResult?.metadata ?? { format },
          cues: docState.cues,
        });
        writeStoredValue(
          autoSaveKey,
          JSON.stringify({
            content: serialized,
            format,
            cueCount: docState.cues.length,
            timestamp: Date.now(),
          }),
        );
      } catch {
        /* quota exceeded */
      }
    }, 2000);
    return () => clearTimeout(timer);
  }, [
    autoSaveKey,
    docState.cues,
    docState.dirty,
    format,
    parseResult?.metadata,
    sourceRevision,
  ]);

  // Auto-save recovery: check on load if there's a newer draft in localStorage
  const [recoveryAvailable, setRecoveryAvailable] = useState<{
    key: string;
    content: string;
    format: string;
    cueCount: number;
    timestamp: number;
  } | null>(null);

  useEffect(() => {
    if (!autoSaveKey || !loaded) {
      setRecoveryAvailable(null);
      return;
    }
    try {
      const raw = readStoredValue(autoSaveKey);
      if (!raw) {
        setRecoveryAvailable(null);
        return;
      }
      const saved = JSON.parse(raw);
      const age = Date.now() - saved.timestamp;
      if (age < 86400000 && saved.cueCount > 0) {
        // Less than 24 hours old. The key is part of the state: a draft from
        // another source must never be offered for this one.
        setRecoveryAvailable({ ...saved, key: autoSaveKey });
      } else {
        removeStoredValue(autoSaveKey);
        setRecoveryAvailable(null);
      }
    } catch {
      removeStoredValue(autoSaveKey!);
      setRecoveryAvailable(null);
    }
  }, [autoSaveKey, loaded]);

  const handleRecoverDraft = useCallback(() => {
    if (!recoveryAvailable || recoveryAvailable.key !== autoSaveKey) return;
    try {
      const result = getParser(
        recoveryAvailable.format as SubtitleFormat,
      ).parse(recoveryAvailable.content);
      dispatch({ type: "LOAD", cues: result.cues });
      dispatch({ type: "MARK_DIRTY" });
    } catch {
      /* ignore */
    }
    setRecoveryAvailable(null);
    if (autoSaveKey) removeStoredValue(autoSaveKey);
  }, [recoveryAvailable, autoSaveKey]);

  const handleDismissRecovery = useCallback(() => {
    setRecoveryAvailable(null);
    if (autoSaveKey) removeStoredValue(autoSaveKey);
  }, [autoSaveKey]);

  // Keep legacy ETags in sync on refetches, including after POST create.
  useEffect(() => {
    if (mediaType !== "source" && serverEtag) etagRef.current = serverEtag;
  }, [mediaType, serverEtag]);

  // Selection state
  const [selectedIndex, setSelectedIndex] = useState(0);
  const selectedCueIdRef = useRef<string | null>(null);
  const [multiSelect, setMultiSelect] = useState<Set<number>>(new Set());
  const [searchOpen, setSearchOpen] = useState(false);
  const [jumpOpen, setJumpOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [qcOpen, setQcOpen] = useState(false);
  const [timingOpen, setTimingOpen] = useState(false);
  const [translateOpen, setTranslateOpen] = useState(false);
  const [translating, setTranslating] = useState(false);
  const [qcPreset, setQcPreset] = useState<QCPreset>(DEFAULT_QC_PRESET);

  // Bookmark state (UI-only, not persisted to file)
  const [bookmarkedIds, setBookmarkedIds] = useState<Set<string>>(new Set());
  const [bookmarkFilterActive, setBookmarkFilterActive] = useState(false);

  // Reference subtitle for side-by-side view
  const [referenceCueList, setReferenceCueList] = useState<
    Array<{ startMs: number; endMs: number; text: string }>
  >([]);
  const [referenceLanguage, setReferenceLanguage] = useState<
    string | undefined
  >();
  const [referenceOpen, setReferenceOpen] = useState(false);
  // Every single-line translation still in flight. More than one can be: the
  // reader can start another line while the first is translating.
  const [lineTranslationJobs, setLineTranslationJobs] = useState<
    LineTranslationJob[]
  >([]);
  const [translatingLineCueId, setTranslatingLineCueId] = useState<
    string | null
  >();
  const refFileInputRef = useRef<HTMLInputElement>(null);

  // Audio track selection
  const [audioTracks, setAudioTracks] = useState<
    Array<{
      index: number;
      codec: string;
      language: string;
      title: string;
      channels: number;
      label: string;
    }>
  >([]);
  const [selectedAudioTrack, setSelectedAudioTrack] = useState(0);

  // Available subtitles for this media (for reference subtitle dropdown)
  const [availableSubtitles, setAvailableSubtitles] = useState<
    Array<{ language: string; format: string }>
  >([]);
  useEffect(() => {
    if (!mediaType || !mediaId) return;
    fetch(
      buildEditorSubtitlesUrl(
        Environment.baseUrl,
        mediaType,
        mediaId,
        scopedArrInstanceId,
      ),
      { headers: { "X-API-KEY": Environment.apiKey ?? "" } },
    )
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data?.subtitles) setAvailableSubtitles(data.subtitles);
      })
      .catch(() => {
        /* ignored */
      });
  }, [mediaType, mediaId, scopedArrInstanceId]);

  const toggleBookmark = useCallback((cueId: string) => {
    setBookmarkedIds((prev) => {
      const next = new Set(prev);
      if (next.has(cueId)) {
        next.delete(cueId);
      } else {
        next.add(cueId);
      }
      return next;
    });
  }, []);

  // Save mutations
  const saveMutation = useSubtitleSave();
  const sourceSaveDisabled =
    mediaType === "source" &&
    (!serverEtag || hasSaveConflict || saveMutation.isPending);
  const createMutation = useSubtitleCreate();

  // Save As modal state
  const [saveAsOpen, setSaveAsOpen] = useState(false);
  const [saveAsLang, setSaveAsLang] = useState<string | null>(null);

  // Available languages for Save As dropdown
  const { data: serverLanguages } = useLanguages();
  const languageOptions = useMemo(
    () =>
      (serverLanguages ?? [])
        .filter((l) => l.enabled)
        .map((l) => ({ value: l.code2, label: `${l.name} (${l.code2})` })),
    [serverLanguages],
  );

  // Total duration of all cues
  const totalDurationMs = useMemo(
    () =>
      docState.cues.reduce(
        (sum, c) => sum + Math.max(0, c.endMs - c.startMs),
        0,
      ),
    [docState.cues],
  );

  // Warnings
  const warnings = useMemo(() => {
    const map = new Map<number, CueWarning>();
    docState.cues.forEach((cue, i) => {
      const w = computeCueWarnings(
        cue,
        docState.cues[i - 1] ?? null,
        docState.cues[i + 1] ?? null,
        qcPreset,
        isCombined,
      );
      if (w) map.set(i, w);
    });
    return map;
  }, [docState.cues, qcPreset, isCombined]);

  // Ghost cues (gap detection)
  const ghostCues = useMemo(
    () => detectGaps(docState.cues, 1000),
    [docState.cues],
  );

  // Track selected cue by id so selection survives re-sorting
  const curSelectedCue =
    selectedIndex >= 0 && selectedIndex < docState.cues.length
      ? docState.cues[selectedIndex]
      : null;
  if (curSelectedCue) selectedCueIdRef.current = curSelectedCue.id;
  useEffect(() => {
    if (!selectedCueIdRef.current || docState.cues.length === 0) return;
    const cueAtIndex =
      selectedIndex >= 0 && selectedIndex < docState.cues.length
        ? docState.cues[selectedIndex]
        : null;
    if (cueAtIndex && cueAtIndex.id === selectedCueIdRef.current) return;
    const newIdx = docState.cues.findIndex(
      (c) => c.id === selectedCueIdRef.current,
    );
    if (newIdx >= 0 && newIdx !== selectedIndex) {
      setSelectedIndex(newIdx);
    }
  }, [docState.cues, selectedIndex]);

  // Navigation blocker for unsaved changes
  const blocker = useBlocker(docState.dirty);
  const pendingSaveNavRef = useRef<string | null>(null);

  // Browser beforeunload warning for unsaved changes
  useEffect(() => {
    if (!docState.dirty) return;
    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault();
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [docState.dirty]);

  // File input ref for upload
  const fileInputRef = useRef<HTMLInputElement>(null);
  const cursorPosRef = useRef<number>(0);
  const detailPaneRef = useRef<DetailPaneHandle>(null);
  const videoPreviewRef = useRef<VideoPreviewHandle>(null);
  const [, setVideoPlaying] = useState(false);
  const [userSeekMs, setUserSeekMs] = useState<number | null>(null);
  const [seekCounter, setSeekCounter] = useState(0);
  const [playbackTimeMs, setPlaybackTimeMs] = useState(0);
  // Mirror playbackTimeMs into a ref so callbacks (e.g. Add Cue) can read the
  // current position without being recreated on every playback tick.
  const playbackTimeMsRef = useRef(0);
  useEffect(() => {
    playbackTimeMsRef.current = playbackTimeMs;
  }, [playbackTimeMs]);
  const [shouldFocusTextarea, setShouldFocusTextarea] = useState(false);

  // Build a ParseResult from current state for serialization
  const buildParseResult = useCallback((): ParseResult => {
    return {
      metadata: parseResult?.metadata ?? { format },
      cues: docState.cues,
    };
  }, [docState.cues, parseResult?.metadata, format]);

  // The overwrite dialog. `via` is how the confirmed write goes: "create"
  // replaces exactly the file the create route refused (Save of a new or an
  // embedded subtitle), "put" overwrites the file the language resolves to
  // (Save As).
  const [overwriteConfirm, setOverwriteConfirm] = useState<{
    lang: string;
    content: string;
    via: "create" | "put";
  } | null>(null);
  const [activePluginAction, setActivePluginAction] =
    useState<PluginSubtitleAction | null>(null);

  const getSerializedBuffer = useCallback(() => {
    const uncommitted = detailPaneRef.current?.getUncommittedText();
    const cues =
      uncommitted !== null && uncommitted !== undefined
        ? docState.cues.map((cue, index) =>
            index === selectedIndex ? { ...cue, text: uncommitted } : cue,
          )
        : docState.cues;
    return getSerializer(format).serialize({
      metadata: parseResult?.metadata ?? { format },
      cues,
    });
  }, [docState.cues, format, parseResult?.metadata, selectedIndex]);

  const mediaTitle = data?.mediaTitle;
  const episodeTitle = data?.episodeTitle;
  const pluginPreviewMedia = useMemo(() => {
    const info: Record<string, unknown> = {};
    if (mediaType) info.type = mediaType;
    const numericId = mediaId ? Number(mediaId) : NaN;
    if (Number.isFinite(numericId)) info.id = numericId;
    if (mediaTitle) info.title = mediaTitle;
    if (episodeTitle) info["episode_title"] = episodeTitle;
    return Object.keys(info).length > 0 ? info : undefined;
  }, [episodeTitle, mediaId, mediaTitle, mediaType]);

  const activePluginActionLabel = activePluginAction?.label;
  const handleAcceptPluginPreview = useCallback(
    (updatedContent: string, summary?: string) => {
      try {
        const parsed = parseReplacementSubtitle(format, updatedContent);
        const uncommitted = detailPaneRef.current?.getUncommittedText();
        const hasUncommitted =
          uncommitted !== null &&
          uncommitted !== undefined &&
          selectedIndex >= 0 &&
          selectedIndex < docState.cues.length &&
          uncommitted !== docState.cues[selectedIndex].text;
        const nextCues =
          parsed.cues.length === docState.cues.length
            ? parsed.cues.map((cue, index) => {
                const prevCue = docState.cues[index];
                // If the plugin reverts an uncommitted draft back to the prior
                // committed text in the same batched render, rotate the cue id
                // so DetailPane refreshes its local textarea draft.
                const revertedUncommitted =
                  hasUncommitted &&
                  index === selectedIndex &&
                  cue.text === prevCue.text;
                return revertedUncommitted ? cue : { ...cue, id: prevCue.id };
              })
            : parsed.cues;
        if (hasUncommitted) {
          dispatch({
            type: "APPLY_OP",
            op: createEditText(selectedIndex, uncommitted),
          });
        }
        dispatch({ type: "APPLY_OP", op: createReplaceCues(nextCues) });
        setSelectedIndex((index) =>
          Math.min(index, Math.max(0, nextCues.length - 1)),
        );
        showNotification(
          notification.info(
            activePluginActionLabel ?? "Plugin action applied",
            summary || "Changes applied to the editor. Save to write the file.",
          ),
        );
        setActivePluginAction(null);
      } catch (err) {
        showNotification(
          notification.error(
            "Could not apply preview",
            err instanceof Error
              ? err.message
              : "The preview output could not be parsed.",
          ),
        );
      }
    },
    [activePluginActionLabel, docState.cues, format, selectedIndex],
  );

  // The file exists now, so the editor edits it. Opened on an embedded
  // track, the editor moves to the file's own URL: the next Save is a normal
  // PUT, and a reload shows the file instead of the track again. It also
  // moves when the file's key is not the one it was opened on: a track that
  // is both HI and forced saves as forced.
  const finishCreate = useCallback(
    (message: string, createdLanguage: string) => {
      dispatch({ type: "MARK_SAVED" });
      setCreatedSuccessfully(true); // Switch from create to edit mode
      if (autoSaveKey) {
        try {
          removeStoredValue(autoSaveKey);
        } catch {
          /* ignore */
        }
      }
      // Refetch content so we pick up the etag and confirm the file is
      // indexed in the DB (needed for subsequent PUT saves). The key without
      // the source reaches the file's entry and the track's.
      void queryClient.invalidateQueries({
        queryKey: [
          QueryKeys.Subtitles,
          "content",
          mediaType,
          Number(mediaId),
          language,
          scopedArrInstanceId,
        ],
      });
      showNotification({ message, color: "green", autoClose: 2000 });
      if (source || createdLanguage !== language) {
        // What the cache holds for the file may be from before this write:
        // the file page must read it as saved.
        queryClient.removeQueries({
          queryKey: [
            QueryKeys.Subtitles,
            "content",
            mediaType,
            Number(mediaId),
            createdLanguage,
            scopedArrInstanceId,
            null,
            null,
            null,
          ],
          exact: true,
        });
        requestAnimationFrame(() => {
          void navigate(editorPath(createdLanguage), { replace: true });
        });
      }
    },
    [
      autoSaveKey,
      queryClient,
      mediaType,
      mediaId,
      language,
      scopedArrInstanceId,
      source,
      navigate,
      editorPath,
    ],
  );

  // Save handler
  const handleSave = useCallback(() => {
    // Until the subtitle this URL names has loaded, the document is the one
    // the editor just left, and saving it here would write it under this name.
    if (
      !mediaType ||
      !mediaId ||
      !language ||
      isPlaceholderData ||
      sourceSaveDisabled
    ) {
      return;
    }

    // Commit any uncommitted text from the detail pane textarea before
    // serializing. This handles the case where the user typed text and
    // hit Ctrl+S without blurring the textarea.
    const uncommitted = detailPaneRef.current?.getUncommittedText();
    if (
      uncommitted !== null &&
      uncommitted !== undefined &&
      selectedIndex >= 0 &&
      selectedIndex < docState.cues.length
    ) {
      dispatch({
        type: "APPLY_OP",
        op: createEditText(selectedIndex, uncommitted),
      });
    }

    // Use a microtask to let the dispatch above settle before serializing.
    // The reducer is synchronous so docState updates in the same render,
    // but we need the updated cues. Instead, build the parse result manually
    // with the patched cue if needed.
    const cuesForSave =
      uncommitted !== null && uncommitted !== undefined
        ? docState.cues.map((c, i) =>
            i === selectedIndex ? { ...c, text: uncommitted } : c,
          )
        : docState.cues;

    const serialized = getSerializer(format).serialize({
      metadata: parseResult?.metadata ?? { format },
      cues: cuesForSave,
    });

    if (isNewSubtitle) {
      // New subtitle: use POST to create. The route takes a bare language
      // code, so an "en:hi" key sends en with the HI flag.
      const fields = createFieldsForLanguageKey(language);
      createMutation.mutate(
        {
          mediaType,
          mediaId: Number(mediaId),
          content: serialized,
          language: fields.language,
          format,
          forced: fields.forced,
          hi: fields.hi,
          arrInstanceId: scopedArrInstanceId,
        },
        {
          onSuccess: (created) =>
            finishCreate("Subtitle created", created.language),
          onError: (err) => {
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            const status = (err as any)?.response?.status;
            if (status === 409) {
              // A file with this name is already there: ask, as Save As does.
              setOverwriteConfirm({
                lang: language,
                content: serialized,
                via: "create",
              });
              return;
            }
            showNotification({
              title: "Error",
              message: `Create failed: ${(err as Error).message}`,
              color: "red",
              autoClose: 5000,
            });
          },
        },
      );
    } else {
      // Existing subtitle: use PUT to update
      saveMutation.mutate(
        {
          mediaType,
          mediaId: Number(mediaId),
          language,
          content: serialized,
          encoding,
          etag: etagRef.current || undefined,
          arrInstanceId: scopedArrInstanceId,
          subtitlesPath,
        },
        {
          onSuccess: (result) => {
            dispatch({ type: "MARK_SAVED" });
            if (result?.etag) {
              // Strip surrounding quotes from the ETag header value
              etagRef.current = result.etag.replace(/^"|"$/g, "");
            }
            if (autoSaveKey) {
              try {
                removeStoredValue(autoSaveKey);
              } catch {
                /* ignore */
              }
            }
            showNotification({
              message: "Saved",
              color: "green",
              autoClose: 2000,
            });
          },
          onError: (err) => {
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            const status = (err as any)?.response?.status;
            if (status === 412) {
              if (mediaType === "source") {
                if (
                  currentSyncDocumentRef.current?.subtitleKey === subtitleKey
                ) {
                  pendingSaveNavRef.current = null;
                  setSaveConflictKey(subtitleKey);
                }
                return;
              }

              // Preserve the legacy overwrite retry for Arr and Sports files.
              saveMutation.mutate(
                {
                  mediaType,
                  mediaId: Number(mediaId),
                  language,
                  content: serialized,
                  encoding,
                  etag: undefined,
                  arrInstanceId: scopedArrInstanceId,
                  subtitlesPath,
                },
                {
                  onSuccess: (result) => {
                    dispatch({ type: "MARK_SAVED" });
                    if (result?.etag) {
                      etagRef.current = result.etag.replace(/^"|"$/g, "");
                    }
                    if (autoSaveKey) {
                      try {
                        removeStoredValue(autoSaveKey);
                      } catch {
                        /* ignore */
                      }
                    }
                    showNotification({
                      message: "Saved (overwrite)",
                      color: "yellow",
                      autoClose: 2000,
                    });
                  },
                  onError: () => {
                    showNotification({
                      title: "Save Error",
                      message: "Save failed even after retry.",
                      color: "red",
                      autoClose: 5000,
                    });
                  },
                },
              );
              return;
            }
            const msg =
              status === 507
                ? "Disk full. Cannot save."
                : `Save failed: ${(err as Error).message}`;
            showNotification({
              title: "Save Error",
              message: msg,
              color: "red",
              autoClose: 5000,
            });
          },
        },
      );
    }
  }, [
    mediaType,
    mediaId,
    language,
    format,
    encoding,
    isNewSubtitle,
    isPlaceholderData,
    sourceSaveDisabled,
    subtitleKey,
    saveMutation,
    createMutation,
    autoSaveKey,
    selectedIndex,
    docState.cues,
    parseResult?.metadata,
    finishCreate,
    scopedArrInstanceId,
    subtitlesPath,
  ]);

  const handleReloadConflictedSubtitle = async () => {
    if (!hasSaveConflict || reloadPendingRef.current) return;
    detailPaneRef.current?.flushFocusedTiming();
    reloadPendingRef.current = true;
    setIsReloading(true);
    try {
      const { data: latest } = await refetchSubtitle({ throwOnError: true });
      if (currentSyncDocumentRef.current?.subtitleKey !== subtitleKey) return;
      if (!latest || !latest.etag || latest.data.exists === false) {
        throw new Error("Incomplete subtitle document");
      }
      const parsed = parseReplacementSubtitle(
        latest.data.format as SubtitleFormat,
        latest.data.content,
      );

      reloadVersionRef.current += 1;
      loadFetchedDocument(latest, parsed);
      setSelectedIndex(0);
      setMultiSelect(new Set());
      setLineTranslationJobs([]);
      setTranslatingLineCueId(undefined);
      setTranslating(false);
      setSaveConflictKey(null);
      setRecoveryAvailable(null);
      if (autoSaveKey) removeStoredValue(autoSaveKey);
    } catch {
      if (currentSyncDocumentRef.current?.subtitleKey === subtitleKey) {
        showNotification({
          title: "Could not reload the subtitle",
          message: "Your edits are still unsaved. Try reloading again.",
          color: "red",
        });
      }
    } finally {
      reloadPendingRef.current = false;
      setIsReloading(false);
    }
  };

  // Subtitle language switcher
  const [pendingLangSwitch, setPendingLangSwitch] = useState<string | null>(
    null,
  );
  const switchToLanguage = useCallback(
    (targetLang: string) => {
      // On an embedded track the file with the same key is somewhere else to
      // go: editorPath drops the source.
      if (targetLang === language && !source) return;
      if (docState.dirty) {
        setPendingLangSwitch(targetLang);
      } else {
        void navigate(editorPath(targetLang), {
          replace: true,
        });
      }
    },
    [language, source, docState.dirty, navigate, editorPath],
  );

  // Navigate after save completes (dirty becomes false while pendingLangSwitch is set)
  useEffect(() => {
    if (pendingSaveNavRef.current && !docState.dirty) {
      const target = pendingSaveNavRef.current;
      pendingSaveNavRef.current = null;
      requestAnimationFrame(() => {
        void navigate(editorPath(target), {
          replace: true,
        });
      });
    }
  }, [docState.dirty, navigate, editorPath]);

  const handleSwitchSave = useCallback(() => {
    if (!pendingLangSwitch || sourceSaveDisabled) return;
    pendingSaveNavRef.current = pendingLangSwitch;
    setPendingLangSwitch(null);
    handleSave();
  }, [pendingLangSwitch, sourceSaveDisabled, handleSave]);

  const handleSwitchDrop = useCallback(() => {
    if (!pendingLangSwitch) return;
    dispatch({ type: "MARK_SAVED" });
    setPendingLangSwitch(null);
    // Defer navigation so React processes MARK_SAVED first (dirty=false), avoiding the blocker
    requestAnimationFrame(() => {
      void navigate(editorPath(pendingLangSwitch), {
        replace: true,
      });
    });
  }, [pendingLangSwitch, navigate, editorPath]);

  // Save As handler (create new subtitle with different language)
  const handleSaveAs = useCallback(
    (targetLang: string) => {
      if (!mediaType || !mediaId || !targetLang) return;
      const serialized = getSerializer(format).serialize(buildParseResult());
      createMutation.mutate(
        {
          mediaType,
          mediaId: Number(mediaId),
          content: serialized,
          language: targetLang,
          format,
          forced: false,
          hi: false,
          arrInstanceId: scopedArrInstanceId,
        },
        {
          onSuccess: () => {
            setSaveAsOpen(false);
            setSaveAsLang(null);
            dispatch({ type: "MARK_SAVED" });
            requestAnimationFrame(() => {
              void navigate(editorPath(targetLang), { replace: true });
            });
          },
          onError: (err) => {
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            const status = (err as any)?.response?.status;
            if (status === 409) {
              // File already exists, ask to overwrite
              setOverwriteConfirm({
                lang: targetLang,
                content: serialized,
                via: "put",
              });
            } else {
              showNotification({
                title: "Error",
                message: `Save As failed: ${(err as Error).message}`,
                color: "red",
                autoClose: 5000,
              });
            }
          },
        },
      );
    },
    [
      mediaType,
      mediaId,
      format,
      buildParseResult,
      createMutation,
      navigate,
      editorPath,
      scopedArrInstanceId,
    ],
  );

  const handleOverwrite = useCallback(() => {
    if (!overwriteConfirm || !mediaType || !mediaId) return;
    const { lang, content, via } = overwriteConfirm;
    if (via === "create") {
      // Exactly the file the create route refused, <video>.<lang>.<ext>,
      // not whichever file the language key happens to resolve to.
      const fields = createFieldsForLanguageKey(lang);
      createMutation.mutate(
        {
          mediaType,
          mediaId: Number(mediaId),
          content,
          language: fields.language,
          format,
          forced: fields.forced,
          hi: fields.hi,
          arrInstanceId: scopedArrInstanceId,
          overwrite: true,
        },
        {
          onSuccess: (created) => {
            setOverwriteConfirm(null);
            finishCreate(`Overwritten ${lang} subtitle`, created.language);
          },
          onError: (err) => {
            setOverwriteConfirm(null);
            showNotification({
              title: "Error",
              message: `Overwrite failed: ${(err as Error).message}`,
              color: "red",
              autoClose: 5000,
            });
          },
        },
      );
      return;
    }
    saveMutation.mutate(
      {
        mediaType,
        mediaId: Number(mediaId),
        language: lang,
        content,
        encoding,
        arrInstanceId: scopedArrInstanceId,
      },
      {
        onSuccess: (result) => {
          setOverwriteConfirm(null);
          setSaveAsOpen(false);
          setSaveAsLang(null);
          dispatch({ type: "MARK_SAVED" });
          if (result?.etag) {
            etagRef.current = result.etag.replace(/^"|"$/g, "");
          }
          showNotification({
            message: `Overwritten ${lang} subtitle`,
            color: "green",
            autoClose: 2000,
          });
          requestAnimationFrame(() => {
            void navigate(editorPath(lang), { replace: true });
          });
        },
        onError: (err) => {
          setOverwriteConfirm(null);
          showNotification({
            title: "Error",
            message: `Overwrite failed: ${(err as Error).message}`,
            color: "red",
            autoClose: 5000,
          });
        },
      },
    );
  }, [
    overwriteConfirm,
    mediaType,
    mediaId,
    format,
    encoding,
    createMutation,
    saveMutation,
    finishCreate,
    navigate,
    editorPath,
    scopedArrInstanceId,
  ]);

  // Upload handler
  const handleUpload = useCallback(() => {
    fileInputRef.current?.click();
  }, []);

  const handleFileSelected = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const reloadVersion = reloadVersionRef.current;
      const reader = new FileReader();
      reader.onload = () => {
        if (reloadVersion !== reloadVersionRef.current) return;
        const text = reader.result as string;
        const detectedFormat = detectFormat(file.name);
        try {
          const result = getParser(detectedFormat).parse(text);
          dispatch({ type: "LOAD", cues: result.cues });
          dispatch({ type: "MARK_DIRTY" });
        } catch (err) {
          showNotification({
            title: "Upload Failed",
            message:
              err instanceof Error && err.message
                ? `Could not parse subtitle file: ${err.message}`
                : "Could not parse the uploaded subtitle file. Please check the file format.",
            color: "red",
            autoClose: 5000,
          });
        }
      };
      reader.onerror = () => {
        if (reloadVersion !== reloadVersionRef.current) return;
        showNotification({
          title: "Upload Failed",
          message: "Could not read the selected subtitle file.",
          color: "red",
          autoClose: 5000,
        });
      };
      reader.readAsText(file);
      // Reset so re-selecting the same file triggers change
      e.target.value = "";
    },
    [],
  );

  // Download handler
  const handleDownload = useCallback(() => {
    const serialized = getSerializer(format).serialize(buildParseResult());
    const blob = new Blob([serialized], { type: "text/plain;charset=utf-8" });
    const title =
      data?.mediaTitle?.replace(/[/\\?%*:|"<>]/g, "_") ?? "subtitle";
    const langPart = data?.language ?? language ?? "unknown";
    saveBlobAs(blob, `${title}.${langPart}.${format}`);
  }, [format, language, data?.mediaTitle, data?.language, buildParseResult]);

  // Toolbar action handler
  const handleToolbarAction = useCallback(
    (action: string) => {
      switch (action) {
        case "save":
          handleSave();
          break;
        case "upload":
          handleUpload();
          break;
        case "download":
          handleDownload();
          break;
        case "saveAs":
          setSaveAsOpen(true);
          break;
        case "undo":
          dispatch({ type: "UNDO" });
          break;
        case "redo":
          dispatch({ type: "REDO" });
          break;
        case "search":
          setSearchOpen((v) => !v);
          break;
        case "qc":
          setQcOpen((v) => !v);
          break;
        case "timing":
          setTimingOpen((v) => !v);
          break;
        case "translate":
          if (canTranslate) setTranslateOpen((v) => !v);
          break;
        case "reference":
          setReferenceOpen((v) => !v);
          break;
        case "addCue": {
          const currentPos = playbackTimeMsRef.current;
          const startMs =
            currentPos > 0
              ? currentPos
              : docState.cues.length > 0
                ? docState.cues[Math.max(0, selectedIndex)].endMs + 100
                : 0;
          const newCue: Cue = {
            id: cueId(),
            startMs,
            endMs: startMs + 3000,
            text: "",
          };
          // Insert at the right position based on time
          let insertIdx = docState.cues.findIndex((c) => c.startMs > startMs);
          if (insertIdx === -1) insertIdx = docState.cues.length;
          // addCue inserts after afterIdx, so we need afterIdx = insertIdx - 1
          dispatch({
            type: "APPLY_OP",
            op: createAddCue(insertIdx - 1, newCue),
          });
          setSelectedIndex(insertIdx);
          setShouldFocusTextarea(true);
          break;
        }
        case "delete": {
          const indices =
            multiSelect.size > 0
              ? Array.from(multiSelect)
              : selectedIndex >= 0
                ? [selectedIndex]
                : [];
          if (indices.length > 0) {
            dispatch({ type: "APPLY_OP", op: createDeleteCues(indices) });
            const minIdx = Math.min(...indices);
            setSelectedIndex(
              Math.min(minIdx, docState.cues.length - indices.length - 1),
            );
            setMultiSelect(new Set());
          }
          break;
        }
        case "split": {
          if (selectedIndex >= 0 && selectedIndex < docState.cues.length) {
            const cue = docState.cues[selectedIndex];
            // Use cursor position if available, otherwise midpoint
            const splitAt =
              cursorPosRef.current > 0 && cursorPosRef.current < cue.text.length
                ? cursorPosRef.current
                : Math.floor(cue.text.length / 2);
            dispatch({
              type: "APPLY_OP",
              op: createSplitCue(selectedIndex, splitAt),
            });
          }
          break;
        }
        case "merge": {
          const indices = Array.from(multiSelect).sort((a, b) => a - b);
          if (indices.length >= 2) {
            // Check consecutive
            let consecutive = true;
            for (let i = 1; i < indices.length; i++) {
              if (indices[i] !== indices[i - 1] + 1) {
                consecutive = false;
                break;
              }
            }
            if (consecutive) {
              dispatch({ type: "APPLY_OP", op: createMergeCues(indices) });
              setSelectedIndex(indices[0]);
              setMultiSelect(new Set());
            }
          }
          break;
        }
      }
    },
    [
      handleSave,
      handleUpload,
      handleDownload,
      selectedIndex,
      multiSelect,
      docState.cues,
      canTranslate,
    ],
  );

  // Detail pane handlers
  const handleTextChange = useCallback(
    (text: string) => {
      if (selectedIndex >= 0 && selectedIndex < docState.cues.length) {
        dispatch({ type: "APPLY_OP", op: createEditText(selectedIndex, text) });
      }
    },
    [selectedIndex, docState.cues.length],
  );

  const handleTimingChange = useCallback(
    (startMs: number, endMs: number) => {
      if (selectedIndex >= 0 && selectedIndex < docState.cues.length) {
        dispatch({
          type: "APPLY_OP",
          op: createEditTiming(selectedIndex, startMs, endMs),
        });
      }
    },
    [selectedIndex, docState.cues.length],
  );

  const handleAdvance = useCallback(() => {
    setSelectedIndex((prev) =>
      prev < docState.cues.length - 1 ? prev + 1 : prev,
    );
  }, [docState.cues.length]);

  // Search/Replace handlers
  const handleSearchNavigate = useCallback((cueIndex: number) => {
    if (!reloadPendingRef.current) setSelectedIndex(cueIndex);
  }, []);

  const subtitleSearch = useMemo(
    () => createSubtitleSearchSource(docState.cues, handleSearchNavigate),
    [docState.cues, handleSearchNavigate],
  );
  useSearchSource(subtitleSearch);

  const handleJumpToCue = useCallback((index: number) => {
    setSelectedIndex(index);
  }, []);

  const handleSearchReplace = useCallback(
    (cueIndex: number, startChar: number, endChar: number, newText: string) => {
      const cue = docState.cues[cueIndex];
      if (!cue) return;
      // Splice exactly at the highlighted offsets so the currently selected
      // match is replaced, not just the first occurrence in the cue.
      if (startChar < 0 || endChar > cue.text.length || startChar > endChar) {
        return;
      }
      const updatedText =
        cue.text.slice(0, startChar) + newText + cue.text.slice(endChar);
      dispatch({ type: "APPLY_OP", op: createEditText(cueIndex, updatedText) });
    },
    [docState.cues],
  );

  const handleSearchReplaceAll = useCallback(
    (
      pattern: string,
      replacement: string,
      caseSensitive: boolean,
      isRegex: boolean,
    ) => {
      // Honor the case-sensitivity toggle ("g" vs "gi") and, for plain (non
      // regex) search, escape special chars so "." etc. match literally.
      const source = isRegex ? pattern : escapeRegExp(pattern);
      const flags = caseSensitive ? "g" : "gi";
      let regex: RegExp;
      try {
        regex = new RegExp(source, flags);
      } catch {
        return;
      }
      // Batch all replacements into a single undoable operation
      const ops: ReturnType<typeof createEditText>[] = [];
      for (let i = 0; i < docState.cues.length; i++) {
        const cue = docState.cues[i];
        regex.lastIndex = 0;
        if (regex.test(cue.text)) {
          regex.lastIndex = 0;
          const newText = cue.text.replace(regex, replacement);
          ops.push(createEditText(i, newText));
        }
      }
      if (ops.length > 0) {
        dispatch({ type: "BATCH_OPS", ops });
      }
    },
    [docState.cues],
  );

  // QC fix handler
  const handleQCApplyFixes = useCallback(
    (ops: ReturnType<typeof createEditText>[]) => {
      if (ops.length > 0) {
        dispatch({ type: "BATCH_OPS", ops });
      }
    },
    [],
  );

  const handleQCNavigate = useCallback((cueIndex: number) => {
    setSelectedIndex(cueIndex);
  }, []);

  const handleTimingApplyBatch = useCallback(
    (ops: ReturnType<typeof createEditTiming>[]) => {
      if (ops.length > 0) {
        dispatch({ type: "BATCH_OPS", ops });
      }
    },
    [],
  );

  const handleWaveformTimingChange = useCallback(
    (index: number, startMs: number, endMs: number) => {
      if (reloadPendingRef.current) return;
      dispatch({
        type: "APPLY_OP",
        op: createEditTiming(index, startMs, endMs),
      });
    },
    [],
  );

  // User explicitly selects a cue (click in table, waveform, etc.)
  const handleUserSelect = useCallback(
    (index: number) => {
      if (reloadPendingRef.current) return;
      setSelectedIndex(index);
      if (index >= 0 && index < docState.cues.length) {
        setUserSeekMs(docState.cues[index].startMs);
        setSeekCounter((c) => c + 1);
      }
    },
    [docState.cues],
  );

  // Waveform seek: find cue at that time and seek video there
  const handleWaveformSeek = useCallback(
    (ms: number) => {
      if (reloadPendingRef.current) return;
      const idx = docState.cues.findIndex(
        (c) => ms >= c.startMs && ms <= c.endMs,
      );
      if (idx >= 0) setSelectedIndex(idx);
      setUserSeekMs(ms);
      setSeekCounter((c) => c + 1);
    },
    [docState.cues],
  );

  const handleApplyTranslation = useCallback(
    (translations: Map<number, string>) => {
      // If translating from reference cues, create all cues with reference timing
      if (
        referenceCueList.length > 0 &&
        translations.size > docState.cues.length
      ) {
        const newCues: Cue[] = [];
        translations.forEach((text, idx) => {
          if (idx < referenceCueList.length) {
            newCues.push({
              id: cueId(),
              startMs: referenceCueList[idx].startMs,
              endMs: referenceCueList[idx].endMs,
              text,
            });
          }
        });
        if (newCues.length > 0) {
          // Sort by time to ensure correct order regardless of Map iteration order
          newCues.sort((a, b) => a.startMs - b.startMs);
          dispatch({ type: "LOAD", cues: newCues });
          dispatch({ type: "MARK_DIRTY" });
          showNotification({
            title: "Translation applied",
            message: `Created ${newCues.length} translated cue(s)`,
            color: "green",
          });
        }
      } else {
        // Normal case: update existing editor cues
        const ops = Array.from(translations.entries())
          .filter(([idx]) => idx >= 0 && idx < docState.cues.length)
          .map(([idx, text]) => createEditText(idx, text));
        if (ops.length > 0) {
          dispatch({ type: "BATCH_OPS", ops });
          showNotification({
            title: "Translation applied",
            message: `Updated ${ops.length} cue(s)`,
            color: "green",
          });
        }
      }
      setTranslating(false);
    },
    [docState.cues, referenceCueList],
  );

  // Load reference subtitle from server
  const handleLoadReference = useCallback(
    async (lang: string) => {
      if (!mediaType || !mediaId) return;
      try {
        const result = await api.subtitles.getContent(
          mediaType,
          Number(mediaId),
          lang,
          scopedArrInstanceId,
        );
        if (result.data.exists === false || !result.data.content) {
          showNotification({
            title: "No content",
            message: `No subtitle found for ${lang}`,
            color: "yellow",
          });
          return;
        }
        const parsed = getParser(result.data.format as SubtitleFormat).parse(
          result.data.content,
        );
        setReferenceCueList(
          parsed.cues.map((c) => ({
            startMs: c.startMs,
            endMs: c.endMs,
            text: c.text,
          })),
        );
        setReferenceLanguage(lang);
        showNotification({
          message: `Loaded ${parsed.cues.length} reference cues (${lang})`,
          color: "teal",
          autoClose: 2000,
        });
      } catch {
        showNotification({
          title: "Error",
          message: "Failed to load reference subtitle",
          color: "red",
        });
      }
    },
    [mediaType, mediaId, scopedArrInstanceId],
  );

  // Import reference from file
  const handleImportReference = useCallback(() => {
    refFileInputRef.current?.click();
  }, []);

  const handleRefFileSelected = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        const text = reader.result as string;
        try {
          const fmt = detectFormat(file.name) ?? "srt";
          const parsed = getParser(fmt).parse(text);
          setReferenceCueList(
            parsed.cues.map((c) => ({
              startMs: c.startMs,
              endMs: c.endMs,
              text: c.text,
            })),
          );
          setReferenceLanguage(file.name);
        } catch {
          showNotification({
            title: "Parse error",
            message: "Could not parse reference file",
            color: "red",
          });
        }
      };
      reader.readAsText(file);
      e.target.value = "";
    },
    [],
  );

  // Use reference text: create new cue at reference timing, or update selected cue if it overlaps
  const handleUseReference = useCallback(() => {
    if (referenceCueList.length === 0) return;

    const pos = playbackTimeMs;
    const cue =
      selectedIndex >= 0 && selectedIndex < docState.cues.length
        ? docState.cues[selectedIndex]
        : null;
    let matches = referenceCueList.filter(
      (r) => r.startMs <= pos && r.endMs >= pos,
    );
    if (matches.length === 0 && cue) {
      matches = referenceCueList.filter(
        (r) => r.startMs < cue.endMs && r.endMs > cue.startMs,
      );
    }
    const text = matches.map((r) => r.text).join("\n");
    if (!text || matches.length === 0) return;

    const refStartMs = Math.min(...matches.map((r) => r.startMs));
    const refEndMs = Math.max(...matches.map((r) => r.endMs));

    // If selected cue overlaps the reference, update it in place
    if (cue && cue.startMs < refEndMs && cue.endMs > refStartMs) {
      dispatch({ type: "APPLY_OP", op: createEditText(selectedIndex, text) });
    } else {
      // Create new cue at reference timing
      const newCue: Cue = {
        id: cueId(),
        startMs: refStartMs,
        endMs: refEndMs,
        text,
      };
      let insertIdx = docState.cues.findIndex((c) => c.startMs > refStartMs);
      if (insertIdx === -1) insertIdx = docState.cues.length;
      dispatch({ type: "APPLY_OP", op: createAddCue(insertIdx - 1, newCue) });
      setSelectedIndex(insertIdx);
    }
  }, [selectedIndex, docState.cues, referenceCueList, playbackTimeMs]);

  // Translate single line via API
  const handleTranslateLine = useCallback(async () => {
    const cue =
      selectedIndex >= 0 && selectedIndex < docState.cues.length
        ? docState.cues[selectedIndex]
        : null;

    // Find reference at playback position first, then cue overlap
    const pos = playbackTimeMs;
    let refMatches = referenceCueList.filter(
      (r) => r.startMs <= pos && r.endMs >= pos,
    );
    if (refMatches.length === 0 && cue) {
      refMatches = referenceCueList.filter(
        (r) => r.startMs < cue.endMs && r.endMs > cue.startMs,
      );
    }

    const sourceText =
      refMatches.length > 0
        ? refMatches.map((r) => r.text).join("\n")
        : cue?.text || "";
    if (!sourceText.trim()) return;

    // Work out where the translated line lands: the selected cue when it
    // overlaps the reference, otherwise a new cue at the reference timing.
    // The new cue is only added once a job is actually queued, so a refused
    // or failed attempt leaves the subtitle unchanged.
    let insertion: Cue | null = null;
    if (refMatches.length > 0) {
      const refStartMs = Math.min(...refMatches.map((r) => r.startMs));
      const refEndMs = Math.max(...refMatches.map((r) => r.endMs));
      const overlaps = cue && cue.startMs < refEndMs && cue.endMs > refStartMs;
      if (!overlaps) {
        insertion = {
          id: cueId(),
          startMs: refStartMs,
          endMs: refEndMs,
          text: "",
        };
      }
    }

    const targetCueId = insertion?.id ?? cue?.id;
    if (!targetCueId) return;

    // Hold the initiating cue until the queue accepts the job, even when the
    // translated line will go into a cue that does not exist yet.
    setTranslatingLineCueId(cue?.id ?? null);
    const reloadVersion = reloadVersionRef.current;
    try {
      const queued = await queueEditorTranslation({
        lines: [{ position: 0, line: sourceText }],
        sourceLanguage: referenceLanguage || "",
        targetLanguage: language || "",
        title: data?.mediaTitle || "",
        mediaType: mediaType || "",
      });
      if (reloadVersion !== reloadVersionRef.current) return;
      if (queued.jobId) {
        if (insertion) {
          const currentCues =
            currentSyncDocumentRef.current?.cues ?? docState.cues;
          const nextIndex = currentCues.findIndex(
            (c) => c.startMs > insertion.startMs,
          );
          const insertIndex = nextIndex === -1 ? currentCues.length : nextIndex;
          dispatch({
            type: "APPLY_OP",
            op: createAddCue(insertIndex - 1, insertion),
          });
          setSelectedIndex(insertIndex);
        }
        // From here the job is what marks the cue as translating, and the hold
        // on the initiating cue is let go, so the next line can be started.
        setLineTranslationJobs((jobs) => [
          ...jobs,
          { jobId: queued.jobId, session: queued.session, cueId: targetCueId },
        ]);
      }
      setTranslatingLineCueId(undefined);
    } catch (error) {
      if (reloadVersion !== reloadVersionRef.current) return;
      // A stale status can leave the line translate clickable while the
      // gate is closed: a 409 shows the server's reason, and every other
      // failure keeps the shared client's own toast.
      showTranslationRefusal(error);
      setTranslatingLineCueId(undefined);
    }
  }, [
    selectedIndex,
    docState.cues,
    referenceCueList,
    playbackTimeMs,
    referenceLanguage,
    language,
    data,
    mediaType,
    showTranslationRefusal,
  ]);

  // Each single-line translation is a queued job like the panel's. Its end
  // arrives through the jobs cache, and only then is the result read.
  const applyTranslatedLine = useCallback(
    (cueId: string, line: string) => {
      if (
        sourceRevision !== undefined &&
        sourceRevision !== reloadVersionRef.current
      )
        return;
      if (!currentSyncDocumentRef.current?.cues.some((cue) => cue.id === cueId))
        return;
      dispatch({ type: "APPLY_OP", op: createEditText(cueId, line) });
    },
    [sourceRevision],
  );
  const finishLineTranslation = useCallback((jobId: number) => {
    setLineTranslationJobs((jobs) => jobs.filter((job) => job.jobId !== jobId));
  }, []);

  // Clear auto-focus flag after it fires
  useEffect(() => {
    if (shouldFocusTextarea) {
      // Reset on next tick so the DetailPane has time to pick it up
      const id = requestAnimationFrame(() => setShouldFocusTextarea(false));
      return () => cancelAnimationFrame(id);
    }
  }, [shouldFocusTextarea]);

  // Create cue from ghost gap
  const handleCreateFromGap = useCallback(
    (startMs: number, endMs: number, afterIndex: number) => {
      const newCue: Cue = {
        id: cueId(),
        startMs,
        endMs,
        text: "",
      };
      dispatch({ type: "APPLY_OP", op: createAddCue(afterIndex, newCue) });
      setSelectedIndex(afterIndex + 1);
    },
    [],
  );

  // Helper: nudge timing on selected cue
  const nudgeTiming = useCallback(
    (mode: "start" | "end" | "both", direction: number, large: boolean) => {
      if (selectedIndex < 0 || selectedIndex >= docState.cues.length) return;
      const cue = docState.cues[selectedIndex];
      const step = (large ? 1000 : 100) * direction;
      let newStart = cue.startMs;
      let newEnd = cue.endMs;
      if (mode === "start" || mode === "both")
        newStart = Math.max(0, newStart + step);
      if (mode === "end" || mode === "both")
        newEnd = Math.max(0, newEnd + step);
      if (newEnd < newStart) newEnd = newStart; // prevent negative duration
      dispatch({
        type: "APPLY_OP",
        op: createEditTiming(selectedIndex, newStart, newEnd),
      });
    },
    [selectedIndex, docState.cues],
  );

  // Keyboard shortcuts (Subtitle Edit conventions)
  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLDivElement>) => {
      const reloadVersion = reloadVersionRef.current;
      const afterBlur = (action: "addCue" | "merge" | "split") => {
        setTimeout(() => {
          if (
            !reloadPendingRef.current &&
            reloadVersion === reloadVersionRef.current
          ) {
            handleToolbarAction(action);
          }
        }, 0);
      };
      const target = e.target as HTMLElement;
      const isTextInput =
        target.tagName === "TEXTAREA" ||
        target.tagName === "INPUT" ||
        target.isContentEditable;

      const ctrl = e.ctrlKey || e.metaKey;

      // -- Global shortcuts (work even in text inputs) --

      // Ctrl+S: save
      if (e.key === "s" && ctrl) {
        e.preventDefault();
        handleSave();
        return;
      }

      // Ctrl+F: search/replace
      if (e.key === "f" && ctrl) {
        e.preventDefault();
        setSearchOpen((v) => !v);
        return;
      }

      // Alt+T: translate panel
      if (canTranslate && e.key === "t" && e.altKey && !ctrl && !e.shiftKey) {
        e.preventDefault();
        setTranslateOpen((v) => !v);
        return;
      }

      // Ctrl+Shift+R: reference panel
      if (e.key === "R" && ctrl && e.shiftKey) {
        e.preventDefault();
        setReferenceOpen((v) => !v);
        return;
      }

      // Ctrl+Shift+Space: toggle video play/pause
      if (e.key === " " && ctrl && e.shiftKey) {
        e.preventDefault();
        videoPreviewRef.current?.togglePlay();
        return;
      }

      // Alt+Left/Right: seek -5/+5 seconds
      if (e.key === "ArrowLeft" && e.altKey && !ctrl && !e.shiftKey) {
        e.preventDefault();
        videoPreviewRef.current?.seekRelative(-5000);
        return;
      }
      if (e.key === "ArrowRight" && e.altKey && !ctrl && !e.shiftKey) {
        e.preventDefault();
        videoPreviewRef.current?.seekRelative(5000);
        return;
      }

      // -- Timing nudge shortcuts (work even in text inputs, Subtitle Edit style) --

      // Ctrl+Shift+Left/Right: nudge START time earlier/later
      if (e.key === "ArrowLeft" && ctrl && e.shiftKey && !e.altKey) {
        e.preventDefault();
        nudgeTiming("start", -1, false);
        return;
      }
      if (e.key === "ArrowRight" && ctrl && e.shiftKey && !e.altKey) {
        e.preventDefault();
        nudgeTiming("start", 1, false);
        return;
      }

      // Alt+Shift+Left/Right: nudge END time earlier/later
      if (e.key === "ArrowLeft" && e.altKey && e.shiftKey && !ctrl) {
        e.preventDefault();
        nudgeTiming("end", -1, false);
        return;
      }
      if (e.key === "ArrowRight" && e.altKey && e.shiftKey && !ctrl) {
        e.preventDefault();
        nudgeTiming("end", 1, false);
        return;
      }

      // Ctrl+Alt+Left/Right: move entire cue (both start and end)
      if (e.key === "ArrowLeft" && ctrl && e.altKey) {
        e.preventDefault();
        nudgeTiming("both", -1, false);
        return;
      }
      if (e.key === "ArrowRight" && ctrl && e.altKey) {
        e.preventDefault();
        nudgeTiming("both", 1, false);
        return;
      }

      // Ctrl+Shift+Up/Down: adjust duration (expand/shrink end time)
      if (e.key === "ArrowUp" && ctrl && e.shiftKey) {
        e.preventDefault();
        nudgeTiming("end", 1, false);
        return;
      }
      if (e.key === "ArrowDown" && ctrl && e.shiftKey) {
        e.preventDefault();
        nudgeTiming("end", -1, false);
        return;
      }

      // Ctrl+G: jump to cue
      if (e.key === "g" && ctrl && !e.shiftKey) {
        e.preventDefault();
        setJumpOpen((v) => !v);
        return;
      }

      // Ctrl+B: toggle bookmark on selected cue
      if (e.key === "b" && ctrl && !e.shiftKey) {
        e.preventDefault();
        if (selectedIndex >= 0 && selectedIndex < docState.cues.length) {
          toggleBookmark(docState.cues[selectedIndex].id);
        }
        return;
      }

      // Ctrl+Shift+B: jump to next bookmarked cue
      if (e.key === "b" && ctrl && e.shiftKey) {
        e.preventDefault();
        if (bookmarkedIds.size > 0) {
          const startFrom = selectedIndex + 1;
          for (let i = 0; i < docState.cues.length; i++) {
            const idx = (startFrom + i) % docState.cues.length;
            if (bookmarkedIds.has(docState.cues[idx].id)) {
              setSelectedIndex(idx);
              break;
            }
          }
        }
        return;
      }

      // -- Cue operation shortcuts (work everywhere including text inputs) --
      // Blur active element first to commit any pending text edits
      const commitPendingEdit = () => {
        if (document.activeElement instanceof HTMLElement && isTextInput) {
          document.activeElement.blur();
        }
      };

      // Ctrl+Shift+Enter: add new cue
      if (e.key === "Enter" && ctrl && e.shiftKey) {
        e.preventDefault();
        commitPendingEdit();
        // Use setTimeout to let the blur commit propagate before adding
        afterBlur("addCue");
        return;
      }

      // Ctrl+Shift+M: merge cues
      if (e.key === "m" && ctrl && e.shiftKey) {
        e.preventDefault();
        commitPendingEdit();
        afterBlur("merge");
        return;
      }

      // Ctrl+Shift+S: split cue
      if (e.key === "s" && ctrl && e.shiftKey) {
        e.preventDefault();
        commitPendingEdit();
        afterBlur("split");
        return;
      }

      // -- Non-text-input shortcuts --
      if (isTextInput) return;

      // ?: shortcut cheat sheet
      if (e.key === "?" || (e.key === "/" && e.shiftKey)) {
        e.preventDefault();
        setShortcutsOpen((v) => !v);
        return;
      }

      // Ctrl+Z: undo
      if (e.key === "z" && ctrl && !e.shiftKey) {
        e.preventDefault();
        dispatch({ type: "UNDO" });
        return;
      }

      // Ctrl+Y / Ctrl+Shift+Z: redo
      if ((e.key === "y" && ctrl) || (e.key === "z" && ctrl && e.shiftKey)) {
        e.preventDefault();
        dispatch({ type: "REDO" });
        return;
      }

      // Ctrl+Delete: delete cue
      if (e.key === "Delete" && ctrl) {
        e.preventDefault();
        handleToolbarAction("delete");
        return;
      }

      // Delete (plain): also delete cue when table focused
      if (e.key === "Delete") {
        e.preventDefault();
        handleToolbarAction("delete");
        return;
      }

      // Alt+Down/Up: navigate cues (works from anywhere outside text input)
      if (e.key === "ArrowDown" && e.altKey) {
        e.preventDefault();
        setSelectedIndex((prev) =>
          Math.min(prev + 1, docState.cues.length - 1),
        );
        return;
      }
      if (e.key === "ArrowUp" && e.altKey) {
        e.preventDefault();
        setSelectedIndex((prev) => Math.max(prev - 1, 0));
        return;
      }

      // [ / ]: move entire cue backward/forward (legacy, still useful)
      if (e.key === "[") {
        e.preventDefault();
        nudgeTiming("both", -1, e.shiftKey);
        return;
      }
      if (e.key === "]") {
        e.preventDefault();
        nudgeTiming("both", 1, e.shiftKey);
        return;
      }
    },
    [
      handleSave,
      handleToolbarAction,
      nudgeTiming,
      selectedIndex,
      docState.cues,
      toggleBookmark,
      bookmarkedIds,
      canTranslate,
    ],
  );

  // Find reference text aligned by time to the current playback position
  const selectedRefText = useMemo(() => {
    if (referenceCueList.length === 0) return undefined;
    // Use playback position to find matching reference cues
    const pos = playbackTimeMs;
    const matches = referenceCueList.filter(
      (r) => r.startMs <= pos && r.endMs >= pos,
    );
    // Fall back to selected cue overlap if nothing at exact position
    if (matches.length === 0) {
      const cue =
        selectedIndex >= 0 && selectedIndex < docState.cues.length
          ? docState.cues[selectedIndex]
          : null;
      if (!cue) return undefined;
      const cueMatches = referenceCueList.filter(
        (r) => r.startMs < cue.endMs && r.endMs > cue.startMs,
      );
      if (cueMatches.length === 0) return undefined;
      return cueMatches.map((r) => r.text).join("\n");
    }
    return matches.map((r) => r.text).join("\n");
  }, [playbackTimeMs, selectedIndex, docState.cues, referenceCueList]);

  // Start with empty cues for new subtitle if not yet loaded
  useEffect(() => {
    if (isNewSubtitle && !loadedRef.current) {
      dispatch({ type: "LOAD", cues: [] });
      loadedRef.current = true;
      setLoaded(true);
    }
  }, [isNewSubtitle]);

  // Loading state
  if (isLoading) {
    return (
      <Center style={{ height: "100%" }}>
        <Loader />
      </Center>
    );
  }

  // Real error (not "create new" mode)
  if (
    error &&
    !isNewSubtitle &&
    !hasSaveConflict &&
    !(mediaType === "source" && loaded && docState.dirty && data)
  ) {
    return (
      <Alert color="red" title="Error" m="md">
        {error.message || "Failed to load subtitle content"}
      </Alert>
    );
  }

  // Parse failure (only when we have data but parsing failed)
  if (data && !parseResult && !hasSaveConflict) {
    return (
      <Alert color="red" title="Parse Error" m="md">
        Failed to parse subtitle file
      </Alert>
    );
  }

  // Normal waiting state (shouldn't happen after loading/error checks)
  if (!data && !isNewSubtitle) {
    return null;
  }

  // Breadcrumb links
  const { listPath, listLabel, detailPath } = editorBreadcrumb(
    mediaType,
    data?.mediaId,
    scopedArrInstanceId,
  );

  const selectedCue =
    selectedIndex >= 0 && selectedIndex < docState.cues.length
      ? docState.cues[selectedIndex]
      : null;
  const activeSubtitleText = getActiveCueText(docState.cues, playbackTimeMs);

  // Native inert keeps mounted controls out of pointer and keyboard navigation.
  // Capture also covers React events from controls rendered in portals.
  const blockEditorEvent = (event: React.SyntheticEvent) => {
    if (!reloadPendingRef.current) return;
    event.preventDefault();
    event.stopPropagation();
  };

  const editor = (
    <div
      role="none"
      inert={isReloading}
      onKeyDown={handleKeyDown}
      onKeyDownCapture={blockEditorEvent}
      onClickCapture={blockEditorEvent}
      onChangeCapture={blockEditorEvent}
      onBlurCapture={blockEditorEvent}
      style={{
        flex: 1,
        minHeight: 0,
        overflow: "hidden",
        display: "flex",
        flexDirection: "column",
        outline: "none",
      }}
    >
      {lineTranslationJobs.map((job) => (
        <LineTranslationWatcher
          key={job.jobId}
          job={job}
          onLine={applyTranslatedLine}
          onDone={finishLineTranslation}
        />
      ))}
      {/* Breadcrumb + badges */}
      <Group justify="space-between" px="md" pt="xs" pb={4}>
        <nav aria-label="Breadcrumb">
          <Breadcrumbs>
            <Anchor component={Link} to={listPath}>
              {listLabel}
            </Anchor>
            {data?.mediaTitle &&
              (detailPath ? (
                <Anchor component={Link} to={detailPath}>
                  {data.mediaTitle}
                </Anchor>
              ) : (
                <Text>{data.mediaTitle}</Text>
              ))}
            {data?.episodeTitle && <Text>{data.episodeTitle}</Text>}
            <Menu
              shadow="md"
              width={260}
              position="bottom-start"
              withinPortal
              disabled={isReloading}
            >
              <Menu.Target>
                <Anchor
                  component="button"
                  type="button"
                  aria-current="page"
                  style={{
                    cursor: "pointer",
                    fontSize: "inherit",
                    fontFamily: "inherit",
                  }}
                >
                  {(() => {
                    const sub = fromEmbedded
                      ? undefined
                      : availableSubtitles.find((s) => s.language === language);
                    if (sub) {
                      const name =
                        (serverLanguages ?? []).find(
                          (l) => l.code2 === sub.language.split(":")[0],
                        )?.name ?? sub.language;
                      const mod = sub.language.includes(":")
                        ? ` (${sub.language.split(":")[1].toUpperCase()})`
                        : "";
                      return `${name}${mod} [${sub.format}]`;
                    }
                    const name =
                      (serverLanguages ?? []).find(
                        (l) => l.code2 === language?.split(":")[0],
                      )?.name ?? language;
                    if (fromEmbedded && isNewSubtitle) {
                      return `${name} (embedded track)`;
                    }
                    return isNewSubtitle ? `${name} (new)` : name;
                  })()}
                  {" \u25BE"}
                </Anchor>
              </Menu.Target>
              <Menu.Dropdown>
                <Menu.Label>Existing subtitles</Menu.Label>
                {availableSubtitles.map((s) => {
                  const langName =
                    (serverLanguages ?? []).find(
                      (l) => l.code2 === s.language.split(":")[0],
                    )?.name ?? s.language;
                  const modifier = s.language.includes(":")
                    ? ` (${s.language.split(":")[1].toUpperCase()})`
                    : "";
                  return (
                    <Menu.Item
                      key={s.language}
                      onClick={() => switchToLanguage(s.language)}
                      style={
                        s.language === language && !fromEmbedded
                          ? { background: "rgba(230,138,0,0.12)" }
                          : undefined
                      }
                    >
                      {langName}
                      {modifier} [{s.format}]
                    </Menu.Item>
                  );
                })}
                {availableSubtitles.length === 0 && (
                  <Menu.Item disabled>No subtitles found</Menu.Item>
                )}
                {mediaType !== "source" && (
                  <>
                    <Menu.Divider />
                    <Menu.Label>Create new</Menu.Label>
                    {languageOptions
                      .filter(
                        (opt) =>
                          !availableSubtitles.some(
                            (s) => s.language === opt.value,
                          ) && opt.value !== language,
                      )
                      .slice(0, 20)
                      .map((opt) => (
                        <Menu.Item
                          key={opt.value}
                          onClick={() => switchToLanguage(opt.value)}
                        >
                          {opt.label}
                        </Menu.Item>
                      ))}
                  </>
                )}
              </Menu.Dropdown>
            </Menu>
          </Breadcrumbs>
        </nav>
        <Group gap="xs">
          {isNewSubtitle && fromEmbedded && (
            <Badge
              variant="light"
              color="teal"
              size="sm"
              title={`Opened from the track inside the video file. Save writes ${data?.fileName ?? "a subtitle file"} next to the video; the video file is not changed.`}
            >
              FROM VIDEO FILE
            </Badge>
          )}
          {isNewSubtitle && !fromEmbedded && (
            <Badge variant="light" color="yellow" size="sm">
              NEW
            </Badge>
          )}
        </Group>
      </Group>

      {/* Toolbar */}
      <EditorToolbar
        onAction={handleToolbarAction}
        dirty={docState.dirty}
        canUndo={docState.undoStack.length > 0}
        canRedo={docState.redoStack.length > 0}
        format={format}
        language={data?.language ?? language ?? ""}
        mediaType={mediaType}
        onSelectPluginAction={setActivePluginAction}
        pluginActionDisabled={isReloading}
        canSaveAs={mediaType !== "source"}
        saveDisabled={sourceSaveDisabled}
        bookmarkFilterActive={bookmarkFilterActive}
        bookmarkCount={bookmarkedIds.size}
        onToggleBookmarkFilter={() => setBookmarkFilterActive((v) => !v)}
        onShowShortcuts={() => setShortcutsOpen(true)}
        translating={translating}
        allowTranslate={canTranslate}
        referenceActive={referenceCueList.length > 0}
      />

      {/* Auto-save recovery banner */}
      {recoveryAvailable?.key === autoSaveKey && (
        <Group
          gap="sm"
          px="md"
          py={6}
          style={{
            background: "rgba(251, 191, 36, 0.1)",
            borderBottom: "1px solid rgba(251, 191, 36, 0.2)",
            flexShrink: 0,
          }}
        >
          <Text size="sm" c="#fbbf24">
            Unsaved draft found ({recoveryAvailable.cueCount} cues,{" "}
            {new Date(recoveryAvailable.timestamp).toLocaleTimeString()})
          </Text>
          <Button
            size="xs"
            variant="light"
            color="yellow"
            onClick={handleRecoverDraft}
          >
            Recover
          </Button>
          <Button
            size="xs"
            variant="subtle"
            color="gray"
            onClick={handleDismissRecovery}
          >
            Dismiss
          </Button>
        </Group>
      )}

      {/* Main content: table left, video+detail right */}
      <div
        style={{
          flex: "1 1 auto",
          minHeight: 0,
          overflow: "hidden",
          display: "flex",
          gap: 0,
          padding: "0 4px 0 var(--mantine-spacing-md)",
        }}
      >
        {/* Left: Cue table with overlays */}
        <div
          style={{
            flex: "1 1 60%",
            minWidth: 0,
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
            position: "relative",
          }}
        >
          {docState.cues.length === 0 ? (
            <div
              style={{
                flex: 1,
                display: "flex",
                flexDirection: "column",
                alignItems: "center",
                justifyContent: "center",
                gap: 20,
                border: "1px dashed rgba(255,255,255,0.15)",
                borderRadius: "var(--mantine-radius-md)",
                padding: 40,
              }}
            >
              <Text size="xl" fw={600} c="dimmed">
                No cues yet
              </Text>
              <Text size="sm" c="dimmed" ta="center" maw={400}>
                Start by adding a cue manually, uploading an existing subtitle
                file, or pasting subtitle content.
              </Text>
              <Group gap="md">
                <Button
                  variant="light"
                  leftSection={<span style={{ fontSize: 16 }}>+</span>}
                  onClick={() => handleToolbarAction("addCue")}
                >
                  Add First Cue
                </Button>
                <Button
                  variant="light"
                  color="teal"
                  onClick={() => handleToolbarAction("upload")}
                >
                  Upload File
                </Button>
              </Group>
            </div>
          ) : (
            <>
              <EditableCueTable
                cues={docState.cues}
                selectedIndex={selectedIndex}
                multiSelect={multiSelect}
                warnings={warnings}
                ghostCues={ghostCues}
                modifiedCueIds={docState.modifiedCueIds}
                bookmarkedIds={bookmarkedIds}
                visibleCueIds={
                  bookmarkFilterActive && bookmarkedIds.size > 0
                    ? bookmarkedIds
                    : undefined
                }
                onSelect={handleUserSelect}
                onMultiSelect={setMultiSelect}
                onActivate={handleUserSelect}
                onCreateFromGap={handleCreateFromGap}
                onToggleBookmark={toggleBookmark}
              />
            </>
          )}
          <SearchReplace
            open={searchOpen}
            cues={docState.cues}
            onNavigate={handleSearchNavigate}
            onReplace={handleSearchReplace}
            onReplaceAll={handleSearchReplaceAll}
            onClose={() => setSearchOpen(false)}
          />
          <JumpToCue
            open={jumpOpen}
            cueCount={docState.cues.length}
            onJump={handleJumpToCue}
            onClose={() => setJumpOpen(false)}
          />
          {qcOpen && (
            <QCPanel
              open={qcOpen}
              cues={docState.cues}
              preset={qcPreset}
              combined={isCombined}
              onPresetChange={setQcPreset}
              onApplyFixes={handleQCApplyFixes}
              onNavigate={handleQCNavigate}
              onClose={() => setQcOpen(false)}
            />
          )}
          <TimingToolsPanel
            key={`${subtitleKey}:${sourceRevision ?? 0}`}
            open={timingOpen}
            cues={docState.cues}
            selectedIndices={multiSelect}
            mediaType={mediaType}
            mediaId={mediaId ? Number(mediaId) : undefined}
            arrInstanceId={scopedArrInstanceId}
            language={language}
            onApplyBatch={handleTimingApplyBatch}
            onGetContent={() => {
              if (isPlaceholderData || !loaded || !data) return null;
              const pr = buildParseResult();
              const serialized = getSerializer(format).serialize(pr);
              return { content: serialized, format, encoding };
            }}
            onApplySyncedContent={(syncedContent: string) => {
              if (
                reloadPendingRef.current ||
                (sourceRevision !== undefined &&
                  sourceRevision !== reloadVersionRef.current)
              )
                return false;
              const currentDocument = currentSyncDocumentRef.current;
              if (currentDocument !== syncDocument) {
                showNotification({
                  title: "Sync",
                  message:
                    currentDocument?.subtitleKey === subtitleKey
                      ? "The subtitle changed while syncing. The sync result was not loaded."
                      : "Sync finished for a different subtitle; its cues were not loaded.",
                  color: "yellow",
                });
                return false;
              }
              try {
                const parsed = getParser(format).parse(syncedContent);
                if (parsed.cues.length === 0) {
                  showNotification({
                    title: "Sync",
                    message: "Synced content has no cues",
                    color: "yellow",
                  });
                  return false;
                }
                dispatch({ type: "LOAD", cues: parsed.cues });
                showNotification({
                  message: `Loaded ${parsed.cues.length} synced cues into editor`,
                  color: "green",
                  autoClose: 3000,
                });
                return true;
              } catch (err) {
                showNotification({
                  title: "Error",
                  message: `Failed to parse synced content: ${(err as Error).message}`,
                  color: "red",
                });
                return false;
              }
            }}
            onClose={() => setTimingOpen(false)}
          />
          {canTranslate && (
            <TranslatePanel
              key={sourceRevision}
              open={translateOpen}
              cues={docState.cues}
              referenceCues={referenceCueList}
              availableSubtitles={availableSubtitles}
              mediaType={mediaType}
              mediaId={mediaId ? Number(mediaId) : undefined}
              currentLanguage={language ?? ""}
              mediaTitle={data?.mediaTitle}
              onApplyTranslation={handleApplyTranslation}
              onSetReference={(map) => {
                const arr = Array.from(map.entries())
                  .filter(([idx]) => idx >= 0 && idx < docState.cues.length)
                  .map(([idx, text]) => ({
                    startMs: docState.cues[idx].startMs,
                    endMs: docState.cues[idx].endMs,
                    text,
                  }));
                setReferenceCueList(arr);
              }}
              onTranslatingChange={setTranslating}
              onLoadReference={handleLoadReference}
              onImportReference={handleImportReference}
              referenceLanguage={referenceLanguage}
              onClose={() => setTranslateOpen(false)}
            />
          )}
          {/* Reference panel */}
          {referenceOpen && (
            <div
              style={{
                position: "absolute",
                top: 8,
                right: 8,
                zIndex: 10,
                minWidth: 320,
                background: "var(--bz-surface-raised)",
                border: "1px solid var(--bz-border-card)",
                borderRadius: "var(--bz-radius-sm)",
                padding: "10px 14px",
                boxShadow: "var(--bz-shadow-float)",
                display: "flex",
                flexDirection: "column",
                gap: 8,
              }}
            >
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                }}
              >
                <span
                  style={{
                    fontSize: 13,
                    fontWeight: 600,
                    color: "var(--bz-text-primary)",
                  }}
                >
                  Reference Subtitle
                </span>
                <button
                  type="button"
                  onClick={() => setReferenceOpen(false)}
                  style={{
                    background: "none",
                    border: "none",
                    color: "var(--bz-text-tertiary)",
                    cursor: "pointer",
                    fontSize: 14,
                  }}
                >
                  x
                </button>
              </div>
              <div style={{ display: "flex", gap: 6 }}>
                <select
                  style={{
                    flex: 1,
                    background: "var(--bz-surface-base)",
                    border: "1px solid var(--bz-border-interactive)",
                    borderRadius: "var(--bz-radius-xs)",
                    color: "var(--bz-text-primary)",
                    fontSize: 12,
                    padding: "4px 6px",
                  }}
                  value={referenceLanguage ?? ""}
                  onChange={(e) => {
                    if (e.target.value) {
                      void handleLoadReference(e.target.value);
                    }
                  }}
                >
                  <option value="">Select language...</option>
                  {availableSubtitles.length > 0
                    ? availableSubtitles
                        .filter((s) => s.language !== language)
                        .map((s) => {
                          const langName =
                            (serverLanguages ?? []).find(
                              (l) => l.code2 === s.language.split(":")[0],
                            )?.name ?? s.language;
                          const modifier = s.language.includes(":")
                            ? ` (${s.language.split(":")[1].toUpperCase()})`
                            : "";
                          return (
                            <option key={s.language} value={s.language}>
                              {langName}
                              {modifier} [{s.format}]
                            </option>
                          );
                        })
                    : (languageOptions ?? []).map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                </select>
                <button
                  type="button"
                  onClick={handleImportReference}
                  style={{
                    background: "var(--bz-surface-base)",
                    border: "1px solid var(--bz-border-interactive)",
                    borderRadius: "var(--bz-radius-xs)",
                    color: "var(--bz-text-secondary)",
                    fontSize: 11,
                    padding: "4px 8px",
                    cursor: "pointer",
                  }}
                >
                  Import file
                </button>
              </div>
              {referenceCueList.length > 0 && (
                <div style={{ fontSize: 11, color: "var(--bz-text-tertiary)" }}>
                  {referenceCueList.length} cues loaded
                  {referenceLanguage && <span> ({referenceLanguage})</span>}
                  <button
                    type="button"
                    onClick={() => {
                      setReferenceCueList([]);
                      setReferenceLanguage(undefined);
                    }}
                    style={{
                      background: "none",
                      border: "none",
                      color: "var(--bz-stat-failed)",
                      cursor: "pointer",
                      fontSize: 10,
                      marginLeft: 8,
                    }}
                  >
                    Clear
                  </button>
                </div>
              )}
            </div>
          )}
        </div>

        {/* Right: Video preview + Detail pane */}
        <div
          style={{
            flex: "0 0 38%",
            maxWidth: 520,
            minWidth: 340,
            display: "flex",
            flexDirection: "column",
            gap: 0,
            overflow: "hidden",
            borderLeft: "1px solid var(--bz-border-card)",
          }}
        >
          <VideoPreview
            ref={videoPreviewRef}
            mediaType={mediaType}
            mediaId={mediaId ? Number(mediaId) : undefined}
            arrInstanceId={scopedArrInstanceId}
            currentTimeMs={userSeekMs ?? 0}
            seekId={seekCounter}
            currentSubtitleText={activeSubtitleText}
            onTimeUpdate={(ms) => {
              setPlaybackTimeMs(ms);
              if (reloadPendingRef.current) return;
              const idx = findActiveCueIndex(docState.cues, ms);
              if (idx >= 0 && idx !== selectedIndex) {
                setSelectedIndex(idx);
              }
            }}
            onPlayStateChange={setVideoPlaying}
            onAudioTracksLoaded={setAudioTracks}
            audioTrack={selectedAudioTrack}
          />
          {/* Audio track selector */}
          {audioTracks.length > 1 && (
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 6,
                padding: "3px 8px",
                background: "var(--bz-surface-base)",
                borderBottom: "1px solid var(--bz-border-card)",
                fontSize: 11,
              }}
            >
              <span
                style={{
                  color: "var(--bz-text-tertiary)",
                  whiteSpace: "nowrap",
                }}
              >
                Audio:
              </span>
              <select
                value={selectedAudioTrack}
                onChange={(e) => setSelectedAudioTrack(Number(e.target.value))}
                style={{
                  flex: 1,
                  background: "var(--bz-surface-raised)",
                  border: "1px solid var(--bz-border-interactive)",
                  borderRadius: "var(--bz-radius-xs)",
                  color: "var(--bz-text-primary)",
                  fontSize: 11,
                  padding: "2px 4px",
                  cursor: "pointer",
                }}
              >
                {audioTracks.map((t) => (
                  <option key={t.index} value={t.index}>
                    {t.label}
                  </option>
                ))}
              </select>
            </div>
          )}
          <DetailPane
            key={sourceRevision}
            ref={detailPaneRef}
            cue={selectedCue}
            cueIndex={selectedIndex}
            onTextChange={handleTextChange}
            onTimingChange={handleTimingChange}
            onAdvance={handleAdvance}
            cursorPosRef={cursorPosRef}
            autoFocus={shouldFocusTextarea}
            referenceText={
              referenceCueList.length > 0 ? (selectedRefText ?? "") : undefined
            }
            onUseReference={selectedRefText ? handleUseReference : undefined}
            onTranslateLine={canTranslate ? handleTranslateLine : undefined}
            translatingLine={
              translatingLineCueId === (selectedCue?.id ?? null) ||
              lineTranslationJobs.some((job) => job.cueId === selectedCue?.id)
            }
            currentTimeMs={playbackTimeMs}
          />
        </div>
      </div>

      {/* Waveform timeline */}
      <WaveformTimeline
        mediaType={mediaType}
        mediaId={mediaId ? Number(mediaId) : undefined}
        arrInstanceId={scopedArrInstanceId}
        cues={docState.cues}
        selectedIndex={selectedIndex}
        currentTimeMs={playbackTimeMs}
        onSelect={handleUserSelect}
        onTimingChange={handleWaveformTimingChange}
        onSeek={handleWaveformSeek}
        audioTrack={selectedAudioTrack}
      />

      {/* Status bar */}
      <StatusBar
        cueIndex={selectedIndex}
        cueCount={docState.cues.length}
        format={format}
        encoding={encoding}
        dirty={docState.dirty}
        selectedCue={selectedCue}
        multiSelectCount={multiSelect.size}
        bookmarkCount={bookmarkedIds.size}
        totalDurationMs={totalDurationMs}
      />

      <ShortcutSheet
        open={shortcutsOpen && !isReloading}
        onClose={() => setShortcutsOpen(false)}
      />

      {/* Hidden file input for upload */}
      <input
        ref={fileInputRef}
        type="file"
        accept=".srt,.ass,.ssa,.vtt,.sub,.smi,.txt,.mpl"
        style={{ display: "none" }}
        onChange={handleFileSelected}
      />
      {/* Hidden file input for reference import */}
      <input
        ref={refFileInputRef}
        type="file"
        accept=".srt,.ass,.ssa,.vtt,.sub,.smi,.txt,.mpl"
        style={{ display: "none" }}
        onChange={handleRefFileSelected}
      />

      {/* Switch subtitle language confirmation */}
      <Modal
        opened={!!pendingLangSwitch}
        onClose={() => setPendingLangSwitch(null)}
        withCloseButton={false}
        centered
        size="xs"
        padding="md"
        overlayProps={{ backgroundOpacity: 0.4 }}
      >
        <Text size="sm" mb="md">
          Save changes before switching subtitle?
        </Text>
        <Group justify="flex-end" gap="xs">
          <Button
            size="xs"
            variant="subtle"
            color="gray"
            onClick={() => setPendingLangSwitch(null)}
          >
            Cancel
          </Button>
          <Button
            size="xs"
            variant="light"
            color="red"
            onClick={handleSwitchDrop}
          >
            Discard
          </Button>
          <Button
            size="xs"
            color="green"
            onClick={handleSwitchSave}
            disabled={sourceSaveDisabled}
          >
            Save
          </Button>
        </Group>
      </Modal>

      {/* Unsaved changes confirmation modal */}
      <Modal
        opened={blocker.state === "blocked"}
        onClose={() => blocker.reset?.()}
        title="Unsaved changes"
        centered
        size="sm"
      >
        <Stack gap="md">
          <Text size="sm">
            You have unsaved changes. Are you sure you want to leave?
          </Text>
          <Group justify="flex-end" gap="sm">
            <Button variant="default" onClick={() => blocker.reset?.()}>
              Stay
            </Button>
            <Button color="red" onClick={() => blocker.proceed?.()}>
              Leave
            </Button>
          </Group>
        </Stack>
      </Modal>

      {/* Save As modal */}
      <Modal
        opened={saveAsOpen}
        onClose={() => setSaveAsOpen(false)}
        title="Save As New Subtitle"
        centered
        size="sm"
      >
        <Stack gap="md">
          <Select
            label="Language"
            placeholder="Select language"
            data={languageOptions}
            value={saveAsLang}
            onChange={setSaveAsLang}
            searchable
            autoFocus
          />
          <Text size="xs" c="dimmed">
            Creates a new subtitle file for this media in the selected language.
            Format: {format.toUpperCase()}
          </Text>
          <Group justify="flex-end" gap="sm">
            <Button variant="default" onClick={() => setSaveAsOpen(false)}>
              Cancel
            </Button>
            <Button
              disabled={!saveAsLang}
              loading={createMutation.isPending}
              onClick={() => saveAsLang && handleSaveAs(saveAsLang)}
            >
              Save
            </Button>
          </Group>
        </Stack>
      </Modal>

      {/* Overwrite confirmation modal */}
      <Modal
        opened={overwriteConfirm !== null}
        onClose={() => setOverwriteConfirm(null)}
        title="Subtitle Already Exists"
        centered
        size="sm"
      >
        <Stack gap="md">
          <Text size="sm">
            A subtitle file for <strong>{overwriteConfirm?.lang}</strong>{" "}
            already exists. Do you want to overwrite it?
          </Text>
          <Group justify="flex-end" gap="sm">
            <Button variant="default" onClick={() => setOverwriteConfirm(null)}>
              Cancel
            </Button>
            <Button
              color="red"
              loading={saveMutation.isPending || createMutation.isPending}
              disabled={saveMutation.isPending || createMutation.isPending}
              onClick={handleOverwrite}
            >
              Overwrite
            </Button>
          </Group>
        </Stack>
      </Modal>

      <PluginPreviewDiffModal
        action={activePluginAction}
        getContent={getSerializedBuffer}
        format={format}
        language={data?.language ?? language ?? "auto"}
        media={pluginPreviewMedia}
        onAccept={handleAcceptPluginPreview}
        onClose={() => setActivePluginAction(null)}
      />
    </div>
  );

  return (
    <div
      data-fills-viewport
      style={{
        height: "calc(100dvh - var(--app-shell-header-offset, 76px) - 1px)",
        maxHeight: "calc(100dvh - var(--app-shell-header-offset, 76px) - 1px)",
        display: "flex",
        flexDirection: "column",
      }}
    >
      {hasSaveConflict && (
        <Alert
          color="yellow"
          title="Subtitle changed on disk"
          m="xs"
          style={{ flexShrink: 0 }}
        >
          <Group gap="sm" justify="space-between">
            <Text size="sm">
              Your edits are still here. Reloading replaces them with the latest
              file.
            </Text>
            <Button
              size="xs"
              variant="light"
              color="yellow"
              loading={isReloading}
              disabled={isReloading}
              onClick={handleReloadConflictedSubtitle}
            >
              Discard edits and reload
            </Button>
          </Group>
        </Alert>
      )}
      {editor}
    </div>
  );
}

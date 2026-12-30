import {
  type CSSProperties,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { faSpinner, faTimes } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { isAxiosError } from "axios";
import {
  useEditorTranslationAvailability,
  useTranslationStatusRefetch,
} from "@/apis/hooks";
import { useLanguages } from "@/apis/hooks/languages";
import { useTranslatorModels } from "@/apis/hooks/translator";
import {
  AUTOMATIC_LABEL,
  useManualPick,
} from "@/components/forms/TranslationPick";
import {
  cancelEditorTranslation,
  isTerminalJob,
  queueEditorTranslation,
  readEditorTranslation,
  releaseEditorTranslation,
  useEditorJob,
} from "./editorJobs";

interface TranslatePanelProps {
  open: boolean;
  cues: Array<{ id: string; text: string }>;
  referenceCues?: Array<{ startMs: number; endMs: number; text: string }>;
  availableSubtitles?: Array<{ language: string; format: string }>;
  mediaType?: string;
  mediaId?: number;
  currentLanguage: string;
  mediaTitle?: string;
  onApplyTranslation: (translations: Map<number, string>) => void;
  onSetReference: (texts: Map<number, string>) => void;
  onTranslatingChange?: (active: boolean) => void;
  onLoadReference: (language: string) => void;
  onImportReference: () => void;
  referenceLanguage?: string;
  onClose: () => void;
}

type TranslatePhase =
  | "idle"
  | "submitting"
  | "translating"
  | "completed"
  | "failed";

const styles = {
  container: {
    position: "absolute",
    top: 8,
    right: 8,
    zIndex: 10,
    minWidth: 400,
    maxWidth: 480,
    background: "var(--bz-surface-raised)",
    border: "1px solid var(--bz-border-card)",
    borderRadius: "var(--bz-radius-sm)",
    padding: "10px 14px",
    boxShadow: "var(--bz-shadow-float)",
    display: "flex",
    flexDirection: "column",
    gap: 8,
  } satisfies CSSProperties,

  row: {
    display: "flex",
    alignItems: "center",
    gap: 6,
  } satisfies CSSProperties,

  label: {
    fontSize: 12,
    color: "var(--bz-text-secondary)",
    flexShrink: 0,
    minWidth: 50,
  } satisfies CSSProperties,

  select: {
    flex: 1,
    fontFamily: "monospace",
    fontSize: 13,
    background: "var(--bz-surface-base)",
    border: "1px solid var(--bz-border-interactive)",
    color: "var(--bz-text-primary)",
    borderRadius: 4,
    padding: "5px 8px",
    outline: "none",
    appearance: "auto" as const,
  } satisfies CSSProperties,

  btn: {
    background: "transparent",
    border: "1px solid var(--bz-border-interactive)",
    color: "var(--bz-text-secondary)",
    borderRadius: 4,
    padding: "4px 10px",
    cursor: "pointer",
    fontSize: 12,
    lineHeight: 1,
    flexShrink: 0,
  } satisfies CSSProperties,

  btnPrimary: {
    background: "var(--bz-action-bg)",
    border: "1px solid var(--bz-action-bg)",
    color: "var(--bz-action-fg)",
    borderRadius: 4,
    padding: "5px 14px",
    cursor: "pointer",
    fontSize: 12,
    lineHeight: 1,
    flexShrink: 0,
    fontWeight: 600,
  } satisfies CSSProperties,

  btnSuccess: {
    background: "var(--bz-btn-success-bg)",
    border: "1px solid var(--bz-btn-success-bg)",
    color: "var(--bz-btn-solid-fg)",
    borderRadius: 4,
    padding: "5px 14px",
    cursor: "pointer",
    fontSize: 12,
    lineHeight: 1,
    flexShrink: 0,
    fontWeight: 600,
  } satisfies CSSProperties,

  btnDanger: {
    background: "var(--bz-btn-danger-bg)",
    border: "1px solid var(--bz-btn-danger-bg)",
    color: "var(--bz-btn-solid-fg)",
    borderRadius: 4,
    padding: "4px 10px",
    cursor: "pointer",
    fontSize: 12,
    lineHeight: 1,
    flexShrink: 0,
  } satisfies CSSProperties,

  progressBar: {
    height: 6,
    borderRadius: 3,
    background: "var(--bz-surface-base)",
    overflow: "hidden",
    width: "100%",
  } satisfies CSSProperties,

  progressFill: {
    height: "100%",
    borderRadius: 3,
    background: "var(--bz-action-bg)",
    transition: "width 0.3s ease",
  } satisfies CSSProperties,

  statusText: {
    fontSize: 11,
    color: "var(--bz-text-tertiary)",
  } satisfies CSSProperties,

  errorText: {
    fontSize: 11,
    color: "var(--bz-stat-failed)",
    lineHeight: 1.4,
  } satisfies CSSProperties,

  successText: {
    fontSize: 11,
    color: "var(--bz-stat-completed)",
  } satisfies CSSProperties,

  infoText: {
    fontSize: 11,
    color: "var(--bz-stat-processing)",
    lineHeight: 1.4,
  } satisfies CSSProperties,
};

export default function TranslatePanel({
  open,
  cues,
  referenceCues,
  availableSubtitles,
  currentLanguage,
  mediaTitle,
  onApplyTranslation,
  onSetReference,
  onTranslatingChange,
  onLoadReference,
  onImportReference,
  referenceLanguage,
  onClose,
}: TranslatePanelProps) {
  const [translateSource, setTranslateSource] = useState<
    "auto" | "reference" | "editor"
  >("auto");
  const [sourceLanguage, setSourceLanguage] = useState("");
  const [targetLanguage, setTargetLanguage] = useState("");
  const [phase, setPhase] = useState<TranslatePhase>("idle");
  const [jobId, setJobId] = useState<number | null>(null);
  // The backend run the job was queued under, so a job of an earlier run that
  // shares its id is never taken for it.
  const [jobSession, setJobSession] = useState<string | undefined>();
  const [errorMsg, setErrorMsg] = useState("");
  const [translatedLines, setTranslatedLines] = useState<Map<number, string>>(
    new Map(),
  );

  const [applied, setApplied] = useState(false);

  // With the new translator on, one back end can be picked for this translation.
  const pick = useManualPick();
  const { data: modelsData } = useTranslatorModels(open && !pick.runtime);
  const { data: serverLanguages } = useLanguages();
  // The panel's own gate answer, not the configured engine's: it posts to the
  // editor endpoint, which asks about the AI Subtitle Translator service.
  const translation = useEditorTranslationAvailability();
  // The status re-read a 409 owes that answer: the Translate button reads it,
  // and the endpoint's refusal means it can be stale.
  const refetchTranslationStatus = useTranslationStatusRefetch();

  const languageOptions = useMemo(() => {
    if (!serverLanguages) return [];
    return serverLanguages
      .filter((l) => l.enabled)
      .map((l) => ({ value: l.code2, label: l.name }))
      .sort((a, b) => a.label.localeCompare(b.label));
  }, [serverLanguages]);

  // Default target language to current editor language
  useEffect(() => {
    if (open && currentLanguage && !targetLanguage) {
      setTargetLanguage(currentLanguage);
    }
  }, [open, currentLanguage, targetLanguage]);

  // The job this panel is waiting on, so closing the editor can let go of it.
  // The server counts the editors following a shared translation, and one that
  // left without saying so would make the last one's Stop a hollow success.
  // Letting go is not stopping: the translation was queued to outlive the editor.
  const following = useRef<number | null>(null);
  following.current = phase === "translating" ? jobId : null;
  useEffect(
    () => () => {
      if (following.current != null) {
        void releaseEditorTranslation(following.current).catch(() => undefined);
      }
    },
    [],
  );

  // The translation is a Bazarr job: its progress and its end arrive on the
  // jobs socket, so the panel reads the shared jobs cache instead of polling.
  const jobData = useEditorJob(
    phase === "translating" ? jobId : null,
    jobSession,
  );

  // React to job status changes
  const effectiveSource =
    translateSource === "auto"
      ? referenceCues && referenceCues.length > 0
        ? "reference"
        : "editor"
      : translateSource;
  const useRefCues =
    effectiveSource === "reference" &&
    referenceCues &&
    referenceCues.length > 0;

  const jobFinished = isTerminalJob(jobData);

  useEffect(() => {
    if (phase !== "translating" || jobId == null || !jobFinished) return;
    let active = true;

    const finish = (next: TranslatePhase, message = "") => {
      setPhase(next);
      onTranslatingChange?.(false);
      setErrorMsg(message);
    };

    readEditorTranslation(jobId)
      .then((state) => {
        if (!active) return;
        if (state.status === "completed") {
          const lines = state.lines;
          if (lines && lines.length > 0) {
            const map = new Map<number, string>();
            for (const item of lines) {
              map.set(item.position, item.line);
            }
            setTranslatedLines(map);
            // Only set reference when translating from editor cues, not from loaded reference
            if (!useRefCues) {
              onSetReference(map);
            }
            setApplied(false);
            finish("completed");
          } else {
            finish(
              "failed",
              "Translation completed but no lines were returned.",
            );
          }
        } else if (state.status === "cancelled") {
          finish("idle");
          setJobId(null);
        } else {
          finish("failed", state.error || "Translation failed.");
        }
      })
      .catch((error) => {
        if (active) {
          finish(
            "failed",
            isAxiosError(error) && error.response?.status === 404
              ? "The translation result is no longer available. Translate again."
              : "The finished translation could not be read.",
          );
        }
      });

    return () => {
      active = false;
    };
  }, [
    phase,
    jobId,
    jobFinished,
    onSetReference,
    onTranslatingChange,
    useRefCues,
  ]);

  const handleSubmit = useCallback(async () => {
    if (!targetLanguage) return;
    const sourceLines = useRefCues
      ? referenceCues!.map((r, i) => ({ position: i, line: r.text }))
      : cues.map((cue, i) => ({ position: i, line: cue.text }));
    if (sourceLines.length === 0) return;

    setPhase("submitting");
    setErrorMsg("");
    setTranslatedLines(new Map());
    setApplied(false);

    const lines = sourceLines;

    // Resolve language codes to full names for better translation
    const sourceLangName =
      languageOptions.find((l) => l.value === sourceLanguage)?.label ||
      sourceLanguage;
    const targetLangName =
      languageOptions.find((l) => l.value === targetLanguage)?.label ||
      targetLanguage;

    try {
      const queued = await queueEditorTranslation({
        lines,
        sourceLanguage: sourceLangName,
        targetLanguage: targetLangName,
        title: mediaTitle || "",
        mediaType: "",
        ...(pick.connectionId !== null && { connectionId: pick.connectionId }),
        ...("engine_id" in pick.fields && { engineId: pick.fields.engine_id }),
      });

      if (queued.jobId) {
        setJobId(queued.jobId);
        setJobSession(queued.session);
        setPhase("translating");
        onTranslatingChange?.(true);
      } else {
        setPhase("failed");
        setErrorMsg("The translation could not be queued.");
      }
    } catch (err) {
      setPhase("failed");
      onTranslatingChange?.(false);
      // A 409 means the answer the Translate button read is stale: read the
      // status again so the button Try Again returns is disabled. The reason
      // stays inline, with no toast of its own.
      if (isAxiosError(err) && err.response?.status === 409) {
        refetchTranslationStatus();
      }
      setErrorMsg(
        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        (err as any)?.response?.data?.error ||
          (err as Error).message ||
          "Failed to submit translation job.",
      );
    }
  }, [
    cues,
    referenceCues,
    useRefCues,
    sourceLanguage,
    targetLanguage,
    mediaTitle,
    languageOptions,
    onTranslatingChange,
    refetchTranslationStatus,
    pick.connectionId,
    pick.fields,
  ]);

  const handleCancel = useCallback(() => {
    if (jobId != null) {
      void cancelEditorTranslation(jobId).catch(() => undefined);
    }
    setPhase("idle");
    onTranslatingChange?.(false);
    setJobId(null);
  }, [jobId, onTranslatingChange]);

  const handleApply = useCallback(() => {
    if (translatedLines.size === 0 || applied) return;
    setApplied(true);
    onApplyTranslation(translatedLines);
  }, [translatedLines, onApplyTranslation, applied]);

  const handleReset = useCallback(() => {
    setPhase("idle");
    setJobId(null);
    setErrorMsg("");
    setTranslatedLines(new Map());
    setApplied(false);
  }, []);

  if (!open) return null;

  const progress =
    jobData && jobData.progress_max > 0
      ? Math.min(100, (jobData.progress_value / jobData.progress_max) * 100)
      : 0;
  const jobMessage =
    jobData?.progress_message ||
    (jobData?.status === "pending" ? "Queued..." : "");
  const modelUsed = modelsData?.default_model || "";
  // A pick is answered for its own back end by the server, so the gate for the selected engine does not
  // hold it back.
  const gateClosed = !translation.available && pick.picked === null;
  const isWorking = phase === "submitting" || phase === "translating";

  return (
    <div style={styles.container}>
      {/* Header row */}
      <div style={{ ...styles.row, justifyContent: "space-between" }}>
        <span
          style={{
            fontSize: 13,
            fontWeight: 600,
            color: "var(--bz-text-primary)",
          }}
        >
          AI Translate
        </span>
        <button
          type="button"
          style={styles.btn}
          onClick={onClose}
          title="Close (Escape)"
        >
          <FontAwesomeIcon icon={faTimes} />
        </button>
      </div>

      {/* Reference subtitle loader */}
      <div style={{ ...styles.row, gap: 6 }}>
        <span style={styles.label}>Reference</span>
        <select
          style={{ ...styles.select, flex: 1 }}
          value={referenceLanguage ?? ""}
          onChange={(e) => {
            if (e.target.value) onLoadReference(e.target.value);
          }}
          disabled={isWorking}
        >
          <option value="">Load existing subtitle...</option>
          {availableSubtitles && availableSubtitles.length > 0
            ? availableSubtitles
                .filter((s) => s.language !== currentLanguage)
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
            : languageOptions.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
        </select>
        <button
          type="button"
          style={styles.btn}
          onClick={onImportReference}
          disabled={isWorking}
          title="Import from file"
        >
          Import
        </button>
      </div>

      {/* Source toggle: reference vs editor cues */}
      <div style={{ ...styles.row, gap: 6 }}>
        <span style={styles.label}>Source</span>
        <div style={{ display: "flex", gap: 2, flex: 1 }}>
          {(
            [
              { value: "auto" as const, label: "Auto", disabled: false },
              {
                value: "reference" as const,
                label: "Reference",
                disabled: !referenceCues || referenceCues.length === 0,
              },
              {
                value: "editor" as const,
                label: "Editor cues",
                disabled: cues.length === 0,
              },
            ] as const
          ).map((opt) => (
            <button
              key={opt.value}
              type="button"
              disabled={isWorking || opt.disabled}
              onClick={() => setTranslateSource(opt.value)}
              style={{
                flex: 1,
                fontSize: 11,
                padding: "3px 6px",
                border: "1px solid var(--bz-border-interactive)",
                borderRadius: 3,
                cursor: opt.disabled ? "not-allowed" : "pointer",
                background:
                  translateSource === opt.value
                    ? "var(--bz-action-bg)"
                    : "var(--bz-surface-raised)",
                color:
                  translateSource === opt.value
                    ? "var(--bz-action-fg)"
                    : "var(--bz-text-secondary)",
                opacity: opt.disabled ? 0.4 : 1,
                fontWeight: translateSource === opt.value ? 600 : 400,
              }}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>

      <div
        style={{
          borderTop: "1px solid var(--bz-border-divider)",
          margin: "4px 0",
        }}
      />

      {/* Source language */}
      <div style={styles.row}>
        <span style={styles.label}>From</span>
        <select
          style={styles.select}
          value={sourceLanguage}
          onChange={(e) => setSourceLanguage(e.target.value)}
          disabled={isWorking}
        >
          <option value="">Auto-detect</option>
          {languageOptions.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>
      </div>

      {/* Target language */}
      <div style={styles.row}>
        <span style={styles.label}>To</span>
        <select
          style={styles.select}
          value={targetLanguage}
          onChange={(e) => setTargetLanguage(e.target.value)}
          disabled={isWorking}
        >
          <option value="" disabled>
            Select language...
          </option>
          {languageOptions.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>
      </div>

      {/* The back end: a pick of one, or the selected engine */}
      {pick.runtime && (
        <div style={styles.row}>
          <span style={styles.label}>With</span>
          <select
            aria-label="Translate with"
            style={styles.select}
            value={pick.picked?.key ?? ""}
            onChange={(e) =>
              pick.setKey(e.target.value === "" ? null : e.target.value)
            }
            disabled={isWorking}
          >
            <option value="">{AUTOMATIC_LABEL}</option>
            {[...new Set(pick.choices.map((item) => item.engine))].map(
              (engine) => (
                <optgroup key={engine} label={engine}>
                  {pick.choices
                    .filter((item) => item.engine === engine)
                    .map((item) => (
                      <option key={item.key} value={item.key}>
                        {item.label}
                      </option>
                    ))}
                </optgroup>
              ),
            )}
          </select>
        </div>
      )}
      {pick.runtime && pick.picked !== null && (
        <div style={styles.statusText}>
          This one does the whole translation alone.
        </div>
      )}

      {/* Model info */}
      {modelUsed && <div style={styles.statusText}>Model: {modelUsed}</div>}

      {/* Cue count */}
      <div style={styles.statusText}>
        {useRefCues ? referenceCues!.length : cues.length} cues to translate
        {useRefCues ? " (from reference)" : " (editor cues)"}
      </div>

      {/* The gate's reason while no translator can run */}
      {gateClosed && <div style={styles.errorText}>{translation.reason}</div>}

      {/* Progress section */}
      {phase === "translating" && (
        <>
          <div style={styles.progressBar}>
            <div style={{ ...styles.progressFill, width: `${progress}%` }} />
          </div>
          <div style={styles.statusText}>
            {jobMessage || "Translating..."} ({Math.round(progress)}%)
          </div>
        </>
      )}

      {/* Error */}
      {phase === "failed" && <div style={styles.errorText}>{errorMsg}</div>}

      {/* Success */}
      {phase === "completed" && (
        <div style={styles.successText}>
          Translation complete. {translatedLines.size}/
          {useRefCues ? referenceCues!.length : cues.length} lines translated.
        </div>
      )}

      {/* Action buttons */}
      <div style={{ ...styles.row, justifyContent: "flex-end", marginTop: 2 }}>
        {phase === "idle" && (
          <button
            type="button"
            style={{
              ...styles.btnPrimary,
              ...(gateClosed ||
              (useRefCues ? referenceCues!.length === 0 : cues.length === 0) ||
              !targetLanguage
                ? { opacity: 0.5, cursor: "not-allowed" }
                : {}),
            }}
            disabled={
              gateClosed ||
              (useRefCues ? referenceCues!.length === 0 : cues.length === 0) ||
              !targetLanguage
            }
            onClick={handleSubmit}
          >
            Translate
          </button>
        )}

        {phase === "submitting" && (
          <button
            type="button"
            style={{ ...styles.btnPrimary, opacity: 0.7, cursor: "wait" }}
            disabled
          >
            <FontAwesomeIcon icon={faSpinner} spin /> Submitting...
          </button>
        )}

        {phase === "translating" && (
          <button type="button" style={styles.btnDanger} onClick={handleCancel}>
            Cancel
          </button>
        )}

        {phase === "completed" && (
          <>
            <button type="button" style={styles.btn} onClick={handleReset}>
              Reset
            </button>
            <button
              type="button"
              style={{
                ...styles.btnSuccess,
                ...(applied ? { opacity: 0.5, cursor: "not-allowed" } : {}),
              }}
              disabled={applied}
              onClick={handleApply}
            >
              {applied ? "Applied" : "Apply to Cues"}
            </button>
          </>
        )}

        {phase === "failed" && (
          <button type="button" style={styles.btn} onClick={handleReset}>
            Try Again
          </button>
        )}
      </div>
    </div>
  );
}

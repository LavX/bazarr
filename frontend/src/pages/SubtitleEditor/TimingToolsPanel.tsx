import {
  type CSSProperties,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Button, Group, Modal, Radio, Stack, Text } from "@mantine/core";
import { showNotification } from "@mantine/notifications";
import api from "@/apis/raw";
import {
  claimJobCompletion,
  notifyJobOutcome,
  releaseJobClaim,
} from "@/modules/jobs";
import { Environment } from "@/utilities/env";
import { isSyncOutputLanguageKey } from "@/utilities/subtitles";
import { createEditTiming, type CueOperation } from "./document";
import type { Cue } from "./types";

interface TimingToolsPanelProps {
  open: boolean;
  cues: Cue[];
  selectedIndices: Set<number>;
  mediaType?: string;
  mediaId?: number;
  arrInstanceId?: number;
  language?: string;
  onApplyBatch: (ops: CueOperation[]) => void;
  onGetContent: () => {
    content: string;
    format: string;
    encoding: string;
  } | null;
  onApplySyncedContent: (content: string) => boolean | void;
  onClose: () => void;
}

type TabId = "shift" | "linear" | "autosync";

interface SyncEngineContentResult {
  engine: string;
  content: string;
}

// A sync this panel gave up on may already have finished without the poll
// seeing it, its one served result lost or cleaned away. Whoever learns the
// outcome tells it: ask the queue once, and let the standard outcome
// announce a finish that is already terminal.
async function tellAbandonedSyncOutcome(
  jobId: number,
  session: string | undefined,
) {
  try {
    const [job] = await api.system.jobs(jobId);
    // Job ids restart with the backend: after a restart the id can belong to
    // an unrelated new job, which this sync has nothing to say about.
    if (session !== undefined && job?.session !== session) return;
    if (job && (job.status === "completed" || job.status === "failed")) {
      notifyJobOutcome(job);
    }
  } catch {
    // Nothing more to tell.
  }
}

function syncEngineLabel(engine: string) {
  switch (engine) {
    case "ffsubsync":
      return "FFsubsync";
    case "autosubsync":
      return "Autosubsync";
    case "alass":
      return "ALASS";
    case "lapse":
      return "LAPSE";
    default:
      return engine;
  }
}

const styles = {
  container: {
    position: "absolute",
    top: 8,
    right: 8,
    zIndex: 10,
    width: 420,
    background: "var(--bz-surface-raised)",
    border: "1px solid var(--bz-border-card)",
    borderRadius: "var(--bz-radius-sm)",
    padding: "10px 14px",
    boxShadow: "var(--bz-shadow-float)",
    display: "flex",
    flexDirection: "column",
    gap: 10,
  } satisfies CSSProperties,

  tabRow: {
    display: "flex",
    gap: 0,
    borderBottom: "1px solid var(--bz-border-divider)",
    marginBottom: 2,
  } satisfies CSSProperties,

  tab: {
    flex: 1,
    padding: "6px 8px",
    background: "transparent",
    border: "none",
    borderBottom: "2px solid transparent",
    color: "var(--bz-text-secondary)",
    fontSize: 12,
    fontWeight: 500,
    cursor: "pointer",
    textAlign: "center",
    transition: "color 0.15s, border-color 0.15s",
  } satisfies CSSProperties,

  tabActive: {
    color: "var(--bz-text-primary)",
    borderBottomColor: "#e68a00",
  } satisfies CSSProperties,

  row: {
    display: "flex",
    alignItems: "center",
    gap: 8,
  } satisfies CSSProperties,

  label: {
    fontSize: 12,
    color: "var(--bz-text-secondary)",
    minWidth: 80,
    flexShrink: 0,
  } satisfies CSSProperties,

  input: {
    flex: 1,
    fontFamily: "'JetBrains Mono', monospace",
    fontSize: 13,
    background: "var(--bz-surface-base)",
    border: "1px solid var(--bz-border-interactive)",
    color: "var(--bz-text-primary)",
    borderRadius: 4,
    padding: "6px 8px",
    width: "100%",
  } satisfies CSSProperties,

  select: {
    flex: 1,
    fontFamily: "'JetBrains Mono', monospace",
    fontSize: 13,
    background: "var(--bz-surface-base)",
    border: "1px solid var(--bz-border-interactive)",
    color: "var(--bz-text-primary)",
    borderRadius: 4,
    padding: "6px 8px",
    appearance: "auto",
  } satisfies CSSProperties,

  btn: {
    background: "var(--mantine-color-brand-5)",
    border: "none",
    color: "var(--bz-text-primary)",
    borderRadius: 4,
    padding: "6px 14px",
    cursor: "pointer",
    fontSize: 12,
    fontWeight: 600,
    flexShrink: 0,
  } satisfies CSSProperties,

  btnDisabled: {
    opacity: 0.4,
    cursor: "not-allowed",
  } satisfies CSSProperties,

  btnClose: {
    background: "transparent",
    border: "1px solid var(--bz-border-interactive)",
    color: "var(--bz-text-secondary)",
    borderRadius: 4,
    padding: "4px 8px",
    cursor: "pointer",
    fontSize: 12,
    lineHeight: 1,
    flexShrink: 0,
    marginLeft: "auto",
  } satisfies CSSProperties,

  checkbox: {
    accentColor: "#e68a00",
  } satisfies CSSProperties,

  preview: {
    fontSize: 11,
    fontFamily: "'JetBrains Mono', monospace",
    color: "var(--bz-stat-processing)",
    background: "var(--bz-surface-base)",
    borderRadius: 4,
    padding: "6px 8px",
    border: "1px solid var(--bz-border-card)",
  } satisfies CSSProperties,

  hint: {
    fontSize: 11,
    color: "var(--bz-text-tertiary)",
    lineHeight: 1.4,
  } satisfies CSSProperties,

  spinner: {
    display: "inline-block",
    width: 14,
    height: 14,
    border: "2px solid var(--bz-border-interactive)",
    borderTopColor: "#e68a00",
    borderRadius: "50%",
    animation: "spin 0.8s linear infinite",
  } satisfies CSSProperties,
};

function msToTimecode(ms: number): string {
  const neg = ms < 0;
  const abs = Math.abs(ms);
  const h = Math.floor(abs / 3600000);
  const m = Math.floor((abs % 3600000) / 60000);
  const s = Math.floor((abs % 60000) / 1000);
  const frac = abs % 1000;
  const prefix = neg ? "-" : "";
  return `${prefix}${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}.${String(frac).padStart(3, "0")}`;
}

function parseTimecodeMs(value: string): number | null {
  const trimmed = value.trim();
  if (!trimmed) return null;

  const plain = Number(trimmed);
  if (!isNaN(plain) && trimmed.match(/^-?\d+$/)) return plain;

  const match = trimmed.match(
    /^(-?)(\d{1,2}):(\d{2}):(\d{2})(?:[.,](\d{1,3}))?$/,
  );
  if (!match) return null;

  const sign = match[1] === "-" ? -1 : 1;
  const h = parseInt(match[2], 10);
  const m = parseInt(match[3], 10);
  const s = parseInt(match[4], 10);
  const ms = match[5] ? parseInt(match[5].padEnd(3, "0"), 10) : 0;
  return sign * (h * 3600000 + m * 60000 + s * 1000 + ms);
}

function BulkShiftTab({
  cues,
  selectedIndices,
  onApplyBatch,
}: {
  cues: Cue[];
  selectedIndices: Set<number>;
  onApplyBatch: (ops: CueOperation[]) => void;
}) {
  const [offsetStr, setOffsetStr] = useState("0");
  const [scopeSelected, setScopeSelected] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const t = setTimeout(() => inputRef.current?.focus(), 50);
    return () => clearTimeout(t);
  }, []);

  const handleApply = useCallback(() => {
    const offsetMs = parseTimecodeMs(offsetStr);
    if (offsetMs === null || offsetMs === 0) return;

    const ops: CueOperation[] = [];
    for (let i = 0; i < cues.length; i++) {
      if (scopeSelected && !selectedIndices.has(i)) continue;
      const cue = cues[i];
      const newStart = Math.max(0, cue.startMs + offsetMs);
      const newEnd = Math.max(0, cue.endMs + offsetMs);
      ops.push(createEditTiming(i, newStart, newEnd));
    }

    if (ops.length > 0) {
      onApplyBatch(ops);
      showNotification({
        message: `Shifted ${ops.length} cue${ops.length > 1 ? "s" : ""} by ${offsetMs > 0 ? "+" : ""}${offsetMs}ms`,
        color: "green",
        autoClose: 2000,
      });
    }
  }, [offsetStr, cues, scopeSelected, selectedIndices, onApplyBatch]);

  const parsedOffset = parseTimecodeMs(offsetStr);
  const canApply =
    parsedOffset !== null && parsedOffset !== 0 && cues.length > 0;
  const affectedCount = scopeSelected ? selectedIndices.size : cues.length;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      <div style={styles.row}>
        <label htmlFor="timing-shift-offset" style={styles.label}>
          Offset
        </label>
        <input
          id="timing-shift-offset"
          ref={inputRef}
          type="text"
          enterKeyHint="done"
          value={offsetStr}
          onChange={(e) => setOffsetStr(e.target.value)}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (e.key === "Enter" && canApply) {
              e.preventDefault();
              handleApply();
            }
          }}
          placeholder="ms or HH:MM:SS.mmm"
          style={styles.input}
          spellCheck={false}
        />
      </div>
      <div style={styles.row}>
        <span style={styles.label}>Scope</span>
        <label
          style={{
            fontSize: 12,
            color: "var(--bz-text-primary)",
            cursor: "pointer",
            display: "flex",
            alignItems: "center",
            gap: 4,
          }}
        >
          <input
            type="radio"
            name="shift-scope"
            checked={!scopeSelected}
            onChange={() => setScopeSelected(false)}
            style={styles.checkbox}
          />
          All cues ({cues.length})
        </label>
        <label
          style={{
            fontSize: 12,
            color:
              selectedIndices.size > 0
                ? "var(--bz-text-primary)"
                : "var(--bz-text-disabled)",
            cursor: selectedIndices.size > 0 ? "pointer" : "default",
            display: "flex",
            alignItems: "center",
            gap: 4,
          }}
        >
          <input
            type="radio"
            name="shift-scope"
            checked={scopeSelected}
            onChange={() => setScopeSelected(true)}
            disabled={selectedIndices.size === 0}
            style={styles.checkbox}
          />
          Selected ({selectedIndices.size})
        </label>
      </div>
      {parsedOffset !== null && parsedOffset !== 0 && (
        <div style={styles.preview}>
          {parsedOffset > 0 ? "+" : ""}
          {parsedOffset}ms applied to {affectedCount} cue
          {affectedCount !== 1 ? "s" : ""}
        </div>
      )}
      <div style={styles.hint}>
        Enter milliseconds (e.g. 500, -1200) or timecode (e.g. 00:00:01.500,
        -00:00:02.000)
      </div>
      <div style={{ display: "flex", justifyContent: "flex-end" }}>
        <button
          type="button"
          style={{
            ...styles.btn,
            ...(canApply ? {} : styles.btnDisabled),
          }}
          disabled={!canApply}
          onClick={handleApply}
        >
          Apply Shift
        </button>
      </div>
    </div>
  );
}

function LinearCorrectionTab({
  cues,
  onApplyBatch,
}: {
  cues: Cue[];
  onApplyBatch: (ops: CueOperation[]) => void;
}) {
  const [cue1Index, setCue1Index] = useState("0");
  const [correct1, setCorrect1] = useState("");
  const [cue2Index, setCue2Index] = useState("");
  const [correct2, setCorrect2] = useState("");

  const idx1 = parseInt(cue1Index, 10);
  const idx2 = parseInt(cue2Index, 10);
  const correct1Ms = parseTimecodeMs(correct1);
  const correct2Ms = parseTimecodeMs(correct2);

  const point1Valid =
    !isNaN(idx1) && idx1 >= 0 && idx1 < cues.length && correct1Ms !== null;
  const point2Valid =
    !isNaN(idx2) && idx2 >= 0 && idx2 < cues.length && correct2Ms !== null;
  const bothValid =
    point1Valid &&
    point2Valid &&
    idx1 !== idx2 &&
    cues[idx1].startMs !== cues[idx2].startMs;

  const preview = useMemo(() => {
    if (!bothValid) return null;
    const currentMs1 = cues[idx1].startMs;
    const currentMs2 = cues[idx2].startMs;
    const scale = (correct2Ms! - correct1Ms!) / (currentMs2 - currentMs1);
    const offset = correct1Ms! - currentMs1 * scale;
    return { scale, offset };
  }, [bothValid, cues, idx1, idx2, correct1Ms, correct2Ms]);

  const handleApply = useCallback(() => {
    if (!preview) return;
    const { scale, offset } = preview;

    const ops: CueOperation[] = [];
    for (let i = 0; i < cues.length; i++) {
      const cue = cues[i];
      const newStart = Math.max(0, Math.round(cue.startMs * scale + offset));
      const newEnd = Math.max(0, Math.round(cue.endMs * scale + offset));
      ops.push(createEditTiming(i, newStart, newEnd));
    }

    if (ops.length > 0) {
      onApplyBatch(ops);
      showNotification({
        message: `Linear correction applied to ${ops.length} cues (scale: ${preview.scale.toFixed(6)})`,
        color: "green",
        autoClose: 2000,
      });
    }
  }, [cues, preview, onApplyBatch]);

  const cueOptions = cues.map((c, i) => ({
    value: String(i),
    label: `#${i + 1} ${msToTimecode(c.startMs)}`,
  }));

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      <div
        style={{
          fontSize: 11,
          color: "var(--bz-text-tertiary)",
          marginBottom: 2,
        }}
      >
        Pick two reference points. Set each to its correct time, then apply.
      </div>

      <div style={{ ...styles.row, gap: 6 }}>
        <span style={{ ...styles.label, minWidth: 60 }}>Point 1</span>
        <select
          value={cue1Index}
          onChange={(e) => setCue1Index(e.target.value)}
          style={{ ...styles.select, flex: 1 }}
        >
          {cueOptions.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
      </div>
      <div style={{ ...styles.row, gap: 6 }}>
        <span style={{ ...styles.label, minWidth: 60 }}>Correct</span>
        <input
          type="text"
          value={correct1}
          onChange={(e) => setCorrect1(e.target.value)}
          placeholder={
            point1Valid ? msToTimecode(cues[idx1].startMs) : "HH:MM:SS.mmm"
          }
          style={styles.input}
          spellCheck={false}
        />
      </div>

      <div
        style={{
          height: 1,
          background: "var(--bz-border-divider)",
          margin: "4px 0",
        }}
      />

      <div style={{ ...styles.row, gap: 6 }}>
        <span style={{ ...styles.label, minWidth: 60 }}>Point 2</span>
        <select
          value={cue2Index}
          onChange={(e) => setCue2Index(e.target.value)}
          style={{ ...styles.select, flex: 1 }}
        >
          <option value="">Select cue...</option>
          {cueOptions.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
      </div>
      <div style={{ ...styles.row, gap: 6 }}>
        <span style={{ ...styles.label, minWidth: 60 }}>Correct</span>
        <input
          type="text"
          value={correct2}
          onChange={(e) => setCorrect2(e.target.value)}
          placeholder={
            point2Valid ? msToTimecode(cues[idx2].startMs) : "HH:MM:SS.mmm"
          }
          style={styles.input}
          spellCheck={false}
        />
      </div>

      {preview && (
        <div style={styles.preview}>
          Scale: {preview.scale.toFixed(6)}x | Offset:{" "}
          {preview.offset > 0 ? "+" : ""}
          {preview.offset.toFixed(1)}ms
        </div>
      )}

      <div style={{ display: "flex", justifyContent: "flex-end" }}>
        <button
          type="button"
          style={{
            ...styles.btn,
            ...(bothValid ? {} : styles.btnDisabled),
          }}
          disabled={!bothValid}
          onClick={handleApply}
        >
          Apply Correction
        </button>
      </div>
    </div>
  );
}

const MAX_CONSECUTIVE_POLL_ERRORS = 5;

function abortableDelay(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

function AutoSyncTab({
  mediaType,
  mediaId,
  arrInstanceId,
  language,
  onGetContent,
  onApplySyncedContent,
}: {
  mediaType?: string;
  mediaId?: number;
  arrInstanceId?: number;
  language?: string;
  onGetContent: () => {
    content: string;
    format: string;
    encoding: string;
  } | null;
  onApplySyncedContent: (content: string) => boolean | void;
}) {
  const [maxOffset, setMaxOffset] = useState("120");
  const [gss, setGss] = useState(false);
  const [noFixFramerate, setNoFixFramerate] = useState(true);
  const [vad, setVad] = useState("");
  const [syncing, setSyncing] = useState(false);
  const [progressMsg, setProgressMsg] = useState("");
  const [engineResults, setEngineResults] = useState<{
    results: SyncEngineContentResult[];
    applyContent: TimingToolsPanelProps["onApplySyncedContent"];
  } | null>(null);
  const [selectedEngine, setSelectedEngine] = useState<string | null>(null);
  const abortControllerRef = useRef<AbortController | null>(null);
  const activeJobRef = useRef<{ jobId: number; jobSession?: string } | null>(
    null,
  );

  useEffect(() => {
    return () => {
      abortControllerRef.current?.abort();
      abortControllerRef.current = null;
      if (activeJobRef.current) {
        releaseJobClaim(
          activeJobRef.current.jobId,
          activeJobRef.current.jobSession,
        );
        activeJobRef.current = null;
      }
    };
  }, []);

  const isSyncOutput = isSyncOutputLanguageKey(language);
  const canSync =
    !!mediaType &&
    mediaId !== undefined &&
    !!language &&
    !syncing &&
    !isSyncOutput;

  const handleSync = useCallback(async () => {
    if (!canSync || mediaId === undefined) return;

    const editorData = onGetContent();
    if (!editorData) {
      showNotification({
        title: "Sync",
        message: "No content to sync",
        color: "yellow",
      });
      return;
    }

    abortControllerRef.current?.abort();
    const controller = new AbortController();
    abortControllerRef.current = controller;

    setSyncing(true);
    setProgressMsg("Submitting sync job...");

    try {
      // Submit sync job
      const headers: Record<string, string> = {
        "Content-Type": "application/json",
        "X-API-KEY": Environment.apiKey ?? "",
      };
      const submitResp = await fetch(`${Environment.baseUrl}/api/editor/sync`, {
        method: "POST",
        headers,
        signal: controller.signal,
        body: JSON.stringify({
          mediaType,
          mediaId,
          arrInstanceId,
          language,
          content: editorData.content,
          format: editorData.format,
          encoding: editorData.encoding,
          maxOffsetSeconds: parseInt(maxOffset, 10) || 120,
          gss,
          noFixFramerate: noFixFramerate,
          ...(vad ? { vad } : {}),
        }),
      });

      const submitResult = await submitResp.json();
      if (controller.signal.aborted) return;
      if (!submitResp.ok || !submitResult.jobKey) {
        showNotification({
          title: "Sync Failed",
          message: submitResult.message || "Failed to start sync",
          color: "red",
        });
        setSyncing(false);
        return;
      }

      const jobKey = submitResult.jobKey;
      // The id only names a job within one backend run. The claim and the
      // recovery below are bound to the run this sync was submitted under.
      const jobSession: string | undefined = submitResult.jobSession;
      // This panel drives the sync's outcome itself: its own poll, progress and
      // toasts. Claiming the queued job's completion keeps the standard outcome
      // from announcing the same finish a second time. The claim is kept across
      // a socket reconnect to the same backend, and a restart drops it with
      // the job.
      claimJobCompletion(submitResult.jobId, jobSession);
      activeJobRef.current = { jobId: submitResult.jobId, jobSession };
      setProgressMsg("Synchronization engines running...");

      const handleNotFound = () => {
        // The job left the queue without this panel seeing its finish:
        // give back the claim and ask the queue once, so a finish that
        // already happened is told instead of lost in silence.
        activeJobRef.current = null;
        releaseJobClaim(submitResult.jobId, jobSession);
        void tellAbandonedSyncOutcome(submitResult.jobId, jobSession);
        showNotification({
          title: "Sync",
          message: "Sync job lost. It may have completed or been cleaned up.",
          color: "yellow",
        });
        setProgressMsg("");
        setSyncing(false);
      };

      const failPoll = (message: string, checkAbandoned: boolean) => {
        activeJobRef.current = null;
        releaseJobClaim(submitResult.jobId, jobSession);
        if (checkAbandoned) {
          void tellAbandonedSyncOutcome(submitResult.jobId, jobSession);
        }
        showNotification({
          title: "Sync Failed",
          message,
          color: "red",
          autoClose: 5000,
        });
        setProgressMsg("");
        setSyncing(false);
      };

      // Poll for completion
      let consecutiveErrors = 0;
      for (let i = 0; i < 600; i++) {
        await abortableDelay(2000, controller.signal);
        if (controller.signal.aborted) return;

        try {
          const pollResp = await fetch(
            `${Environment.baseUrl}/api/editor/sync?jobKey=${encodeURIComponent(jobKey)}`,
            {
              headers: { "X-API-KEY": Environment.apiKey ?? "" },
              signal: controller.signal,
            },
          );
          if (controller.signal.aborted) return;

          if (pollResp.status === 404) {
            handleNotFound();
            return;
          }

          if (!pollResp.ok) {
            if (pollResp.status === 401 || pollResp.status === 403) {
              failPoll(
                "Authentication error while checking sync status",
                false,
              );
              return;
            }
            consecutiveErrors += 1;
            if (consecutiveErrors >= MAX_CONSECUTIVE_POLL_ERRORS) {
              failPoll(
                `Sync status check failed (HTTP ${pollResp.status})`,
                true,
              );
              return;
            }
            continue;
          }

          consecutiveErrors = 0;
          const pollResult = await pollResp.json();
          if (controller.signal.aborted) return;

          if (pollResult.status === "completed" && pollResult.content) {
            activeJobRef.current = null;
            const results = Array.isArray(pollResult.results)
              ? (pollResult.results as SyncEngineContentResult[]).filter(
                  (item) => item.engine && item.content,
                )
              : [];
            if (results.length > 1) {
              setEngineResults({ results, applyContent: onApplySyncedContent });
              setSelectedEngine(results[0].engine);
              setProgressMsg("");
              setSyncing(false);
              return;
            }

            if (
              onApplySyncedContent(
                results[0]?.content ?? pollResult.content,
              ) === false
            )
              return;
            showNotification({
              message: "Sync complete, cues updated",
              color: "green",
              autoClose: 3000,
            });
            setProgressMsg("");
            setSyncing(false);
            return;
          }

          if (pollResult.status === "failed") {
            activeJobRef.current = null;
            showNotification({
              title: "Sync Failed",
              message: pollResult.message || "ffsubsync error",
              color: "red",
              autoClose: 5000,
            });
            setProgressMsg("");
            setSyncing(false);
            return;
          }

          if (pollResult.status === "not_found") {
            handleNotFound();
            return;
          }

          if (pollResult.message) {
            setProgressMsg(pollResult.message);
          }
        } catch {
          if (controller.signal.aborted) return;
          consecutiveErrors += 1;
          if (consecutiveErrors >= MAX_CONSECUTIVE_POLL_ERRORS) {
            failPoll("Lost connection while checking sync status", true);
            return;
          }
        }
      }

      // The poll gave up but the backend's sync may still finish, an ALASS
      // sync can outlast this patience: give back the claim so the late
      // finish is announced after all, and ask once for one that already
      // happened, so neither outcome is lost in silence.
      activeJobRef.current = null;
      releaseJobClaim(submitResult.jobId, jobSession);
      void tellAbandonedSyncOutcome(submitResult.jobId, jobSession);
      showNotification({
        title: "Sync",
        message: "Timed out waiting for sync",
        color: "yellow",
      });
    } catch (err) {
      if (controller.signal.aborted) return;
      showNotification({
        title: "Sync Failed",
        message: (err as Error).message || "Network error",
        color: "red",
      });
    } finally {
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null;
      }
      if (!controller.signal.aborted) {
        setSyncing(false);
        setProgressMsg("");
      }
    }
  }, [
    canSync,
    mediaType,
    mediaId,
    arrInstanceId,
    language,
    maxOffset,
    gss,
    noFixFramerate,
    vad,
    onGetContent,
    onApplySyncedContent,
  ]);

  const applySelectedEngineResult = useCallback(() => {
    if (!engineResults || !selectedEngine) return;
    const selected = engineResults.results.find(
      (item) => item.engine === selectedEngine,
    );
    if (!selected) return;
    if (engineResults.applyContent(selected.content) === false) return;
    showNotification({
      message: `${syncEngineLabel(selected.engine)} result loaded into editor`,
      color: "green",
      autoClose: 3000,
    });
    setEngineResults(null);
    setSelectedEngine(null);
  }, [engineResults, selectedEngine]);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      <Modal
        opened={!!engineResults}
        onClose={() => {
          setEngineResults(null);
          setSelectedEngine(null);
        }}
        title="Choose Sync Result"
        centered
      >
        <Stack gap="md">
          <Text size="sm">
            Multiple synchronization engines produced results for this subtitle.
          </Text>
          <Radio.Group
            value={selectedEngine ?? ""}
            onChange={setSelectedEngine}
          >
            <Stack gap="xs">
              {engineResults?.results.map((result) => (
                <Radio
                  key={result.engine}
                  value={result.engine}
                  label={syncEngineLabel(result.engine)}
                />
              ))}
            </Stack>
          </Radio.Group>
          <Group justify="flex-end" gap="sm">
            <Button
              variant="default"
              onClick={() => {
                setEngineResults(null);
                setSelectedEngine(null);
              }}
            >
              Cancel
            </Button>
            <Button
              onClick={applySelectedEngineResult}
              disabled={!selectedEngine}
            >
              Load Result
            </Button>
          </Group>
        </Stack>
      </Modal>
      <div
        style={{
          fontSize: 11,
          padding: "4px 8px",
          borderRadius: 4,
          background: "rgba(245, 158, 11, 0.15)",
          color: "#f59e0b",
          marginBottom: 2,
        }}
      >
        Experimental: results may vary depending on audio quality and subtitle
        timing.
      </div>
      <div style={styles.hint}>
        Runs synchronization engines on the server to align this subtitle to the
        audio track. Synced cues will be loaded into the editor (save manually
        to write to disk).
      </div>

      <div style={styles.row}>
        <span style={styles.label}>Max Offset</span>
        <select
          value={maxOffset}
          onChange={(e) => setMaxOffset(e.target.value)}
          style={styles.select}
          disabled={syncing}
        >
          <option value="60">60 seconds</option>
          <option value="120">120 seconds</option>
          <option value="300">300 seconds</option>
          <option value="600">600 seconds</option>
        </select>
      </div>

      <div style={styles.row}>
        <span style={styles.label}>GSS</span>
        <label
          style={{
            fontSize: 12,
            color: "var(--bz-text-primary)",
            cursor: "pointer",
            display: "flex",
            alignItems: "center",
            gap: 4,
          }}
        >
          <input
            type="checkbox"
            checked={gss}
            onChange={(e) => setGss(e.target.checked)}
            disabled={syncing}
            style={styles.checkbox}
          />
          Golden-Section Search (slower, more accurate)
        </label>
      </div>

      <div style={styles.row}>
        <span style={styles.label}>No Fix Framerate</span>
        <label
          style={{
            fontSize: 12,
            color: "var(--bz-text-primary)",
            cursor: "pointer",
            display: "flex",
            alignItems: "center",
            gap: 4,
          }}
        >
          <input
            type="checkbox"
            checked={noFixFramerate}
            onChange={(e) => setNoFixFramerate(e.target.checked)}
            disabled={syncing}
            style={styles.checkbox}
          />
          Assume identical framerates
        </label>
      </div>

      <div style={styles.row}>
        <span style={styles.label}>VAD</span>
        <select
          value={vad}
          onChange={(e) => setVad(e.target.value)}
          style={styles.select}
          disabled={syncing}
        >
          <option value="">Default</option>
          <option value="subs_then_webrtc">subs_then_webrtc</option>
          <option value="subs_then_auditok">subs_then_auditok</option>
          <option value="webrtc">webrtc</option>
          <option value="auditok">auditok</option>
        </select>
      </div>

      {isSyncOutput && (
        <div style={{ ...styles.hint, color: "#f59e0b" }}>
          Sync output files cannot be synchronized again.
        </div>
      )}

      {!mediaId && (
        <div style={{ ...styles.hint, color: "#f59e0b" }}>
          Save the subtitle first before using auto-sync.
        </div>
      )}

      {/* Progress */}
      {syncing && (
        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          <div
            role="progressbar"
            aria-label="Synchronization progress"
            aria-valuetext={progressMsg || "Syncing"}
            style={{
              height: 6,
              borderRadius: 3,
              background: "var(--bz-surface-base)",
              overflow: "hidden",
            }}
          >
            <div
              className="bz-sync-progress-bar"
              style={{
                height: "100%",
                borderRadius: 3,
                background: "var(--mantine-color-brand-5)",
                width: "100%",
                animation: "pulse 1.5s ease-in-out infinite",
              }}
            />
          </div>
          <div
            role="status"
            aria-live="polite"
            style={{ fontSize: 11, color: "var(--bz-text-secondary)" }}
          >
            {progressMsg}
          </div>
          <style>{`@keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.3; } } @media (prefers-reduced-motion: reduce) { .bz-sync-progress-bar { animation: none !important; } }`}</style>
        </div>
      )}

      <div style={{ display: "flex", justifyContent: "flex-end" }}>
        <button
          type="button"
          style={{
            ...styles.btn,
            ...(canSync ? {} : styles.btnDisabled),
          }}
          disabled={!canSync}
          onClick={handleSync}
        >
          {syncing ? "Syncing..." : "Sync"}
        </button>
      </div>
    </div>
  );
}

export default function TimingToolsPanel({
  open,
  cues,
  selectedIndices,
  mediaType,
  mediaId,
  arrInstanceId,
  language,
  onApplyBatch,
  onGetContent,
  onApplySyncedContent,
  onClose,
}: TimingToolsPanelProps) {
  const [activeTab, setActiveTab] = useState<TabId>("shift");
  const containerRef = useRef<HTMLDivElement>(null);

  // Close on Escape from anywhere inside the panel
  useEffect(() => {
    if (!open) return;
    const container = containerRef.current;
    if (!container) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        onClose();
      }
    };
    container.addEventListener("keydown", handleKeyDown);
    return () => container.removeEventListener("keydown", handleKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div
      ref={containerRef}
      role="region"
      aria-label="Timing Tools"
      style={styles.container}
    >
      <div style={{ display: "flex", alignItems: "center" }}>
        <span
          style={{
            fontSize: 13,
            fontWeight: 600,
            color: "var(--bz-text-primary)",
          }}
        >
          Timing Tools
        </span>
        <button
          type="button"
          style={styles.btnClose}
          onClick={onClose}
          title="Close (Escape)"
        >
          &times;
        </button>
      </div>

      <div style={styles.tabRow}>
        {(
          [
            { id: "shift", label: "Bulk Shift" },
            { id: "linear", label: "Linear Correction" },
            { id: "autosync", label: "Auto-Sync" },
          ] as { id: TabId; label: string }[]
        ).map((tab) => (
          <button
            key={tab.id}
            type="button"
            style={{
              ...styles.tab,
              ...(activeTab === tab.id ? styles.tabActive : {}),
            }}
            onClick={() => setActiveTab(tab.id)}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {activeTab === "shift" && (
        <BulkShiftTab
          cues={cues}
          selectedIndices={selectedIndices}
          onApplyBatch={onApplyBatch}
        />
      )}
      {activeTab === "linear" && (
        <LinearCorrectionTab cues={cues} onApplyBatch={onApplyBatch} />
      )}
      {activeTab === "autosync" && (
        <AutoSyncTab
          mediaType={mediaType}
          mediaId={mediaId}
          arrInstanceId={arrInstanceId}
          language={language}
          onGetContent={onGetContent}
          onApplySyncedContent={onApplySyncedContent}
        />
      )}
    </div>
  );
}

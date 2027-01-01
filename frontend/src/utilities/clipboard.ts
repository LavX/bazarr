import { useCallback, useEffect, useRef, useState } from "react";

/**
 * Copies text to the clipboard over both HTTPS/localhost (Clipboard API) and
 * plain HTTP LAN contexts (hidden textarea + execCommand fallback).
 */
export async function copyText(text: string): Promise<boolean> {
  if (!text) return false;

  if (
    typeof window !== "undefined" &&
    window.isSecureContext &&
    typeof navigator !== "undefined" &&
    typeof navigator.clipboard?.writeText === "function"
  ) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback if Clipboard API permission fails.
    }
  }

  if (typeof document === "undefined" || !document.body) {
    return false;
  }

  const previousActive =
    document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;

  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);

  const selection = document.getSelection();
  const previousRange =
    selection && selection.rangeCount > 0 ? selection.getRangeAt(0) : null;

  let succeeded = false;
  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    succeeded =
      typeof document.execCommand === "function" &&
      document.execCommand("copy");
  } catch {
    succeeded = false;
  } finally {
    document.body.removeChild(textarea);
    if (previousActive && previousActive.isConnected) {
      previousActive.focus({ preventScroll: true });
    }
    if (selection && previousRange) {
      selection.removeAllRanges();
      selection.addRange(previousRange);
    }
  }

  return succeeded;
}

export interface UseCopyTextResult {
  copied: boolean;
  error: boolean;
  statusMessage: string;
  copy: (text: string) => Promise<boolean>;
}

/**
 * React hook wrapping copyText() with auto-resetting visual and screen-reader
 * status feedback that works over both HTTPS and plain HTTP LAN origins.
 */
export function useCopyText(timeoutMs = 2000): UseCopyTextResult {
  const [state, setState] = useState<"idle" | "copied" | "error">("idle");
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  const copy = useCallback(
    async (text: string) => {
      const ok = await copyText(text);
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
      setState(ok ? "copied" : "error");
      timerRef.current = window.setTimeout(() => {
        setState("idle");
        timerRef.current = null;
      }, timeoutMs);
      return ok;
    },
    [timeoutMs],
  );

  return {
    copied: state === "copied",
    error: state === "error",
    statusMessage:
      state === "copied"
        ? "Copied to clipboard"
        : state === "error"
          ? "Could not copy to clipboard"
          : "",
    copy,
  };
}

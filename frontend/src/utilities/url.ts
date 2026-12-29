const AUTHORITY_USERINFO_RE = /^https?:\/\/[^/?#]*@/i;

function hasDisallowedUrlChars(text: string): boolean {
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    const code = ch.charCodeAt(0);
    if (code <= 0x1f || code === 0x7f || /\s/.test(ch)) {
      return true;
    }
  }
  return false;
}

/** Return a clean http/https URL, or null for empty, malformed, credentialed, or non-HTTP links. */
export function safeHttpUrl(value: unknown): string | null {
  if (typeof value !== "string") {
    return null;
  }
  if (
    !value ||
    value.length > 2048 ||
    hasDisallowedUrlChars(value) ||
    AUTHORITY_USERINFO_RE.test(value)
  ) {
    return null;
  }
  try {
    const parsed = new URL(value);
    if (
      (parsed.protocol !== "https:" && parsed.protocol !== "http:") ||
      !parsed.hostname ||
      parsed.username ||
      parsed.password
    ) {
      return null;
    }
    return parsed.toString();
  } catch {
    return null;
  }
}

const MANTINE_DISABLE_TRANSITION_CSS =
  "*, *::before, *::after {transition: none !important;}";

const WAVESURFER_SHADOW_TEMPLATE =
  /^\s*<style(?:\s+nonce="[A-Za-z0-9+/=_-]+")?>([^<>]*)<\/style>\s*<div class="scroll" part="scroll">\s*<div class="wrapper" part="wrapper">\s*<div class="canvases" part="canvases"><\/div>\s*<div class="progress" part="progress"><\/div>\s*<div class="cursor" part="cursor"><\/div>\s*<\/div>\s*<\/div>\s*$/;

const DANGEROUS_CSS_PATTERN =
  /javascript:|vbscript:|expression\s*\(|@import|url\s*\(/i;

interface TrustedTypePolicyFactoryLike {
  defaultPolicy: unknown;
  createPolicy(
    name: string,
    rules: {
      createHTML?: (input: string) => string;
      createScriptURL?: (input: string) => string;
      createScript?: (input: string) => string;
    },
  ): unknown;
}

declare global {
  interface Window {
    trustedTypes?: TrustedTypePolicyFactoryLike;
  }
}

export function validateTrustedHtml(value: string): string {
  if (value === "" || value === MANTINE_DISABLE_TRANSITION_CSS) {
    return value;
  }

  const waveSurferMatch = WAVESURFER_SHADOW_TEMPLATE.exec(value);
  if (waveSurferMatch) {
    const cssBody = waveSurferMatch[1];
    if (cssBody.includes(":host") && !DANGEROUS_CSS_PATTERN.test(cssBody)) {
      return value;
    }
  }

  throw new TypeError("Blocked untrusted HTML sink assignment");
}

export function validateTrustedScriptUrl(
  value: string,
  origin: string = window.location.origin,
): string {
  let parsed: URL;
  try {
    parsed = new URL(value, origin);
  } catch {
    throw new TypeError("Blocked invalid script URL assignment");
  }

  if (parsed.protocol === "blob:") {
    const innerOrigin = parsed.origin;
    if (innerOrigin === origin) {
      return value;
    }
    throw new TypeError("Blocked cross-origin blob script URL assignment");
  }

  if (
    (parsed.protocol === "http:" || parsed.protocol === "https:") &&
    parsed.origin === origin
  ) {
    return value;
  }

  throw new TypeError("Blocked cross-origin script URL assignment");
}

export function installTrustedTypesPolicy(): void {
  if (typeof window === "undefined") {
    return;
  }
  const factory = window.trustedTypes;
  if (!factory || factory.defaultPolicy !== null) {
    return;
  }

  try {
    factory.createPolicy("default", {
      createHTML: (value: string) => validateTrustedHtml(value),
      createScriptURL: (value: string) => validateTrustedScriptUrl(value),
      createScript: () => {
        throw new TypeError("Blocked untrusted script evaluation");
      },
    });
  } catch {
    // Another script or strict policy list may have already claimed or disallowed default.
  }
}

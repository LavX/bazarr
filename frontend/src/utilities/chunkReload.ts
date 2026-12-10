export const CHUNK_RELOAD_STORAGE_KEY = "bazarr:chunk-reload";
export const CHUNK_RELOAD_COOLDOWN_MS = 30_000;

const CHUNK_ERROR_PATTERNS = [
  /Failed to fetch dynamically imported module/i,
  /error loading dynamically imported module/i,
  /Importing a module script failed/i,
  /Unable to preload CSS for/i,
  /Loading (CSS )?chunk .+ failed/i,
];

interface ChunkReloadRecord {
  href: string;
  at: number;
}

export interface TryRecoverChunkErrorOptions {
  href?: string;
  now?: number;
  reload?: () => void;
  storage?: Pick<Storage, "getItem" | "setItem"> | null;
  force?: boolean;
}

function getErrorMessage(error: unknown): string {
  if (typeof error === "string") {
    return error;
  }
  if (error instanceof Error) {
    return error.message;
  }
  if (
    error !== null &&
    typeof error === "object" &&
    "message" in error &&
    typeof (error as { message: unknown }).message === "string"
  ) {
    return (error as { message: string }).message;
  }
  return "";
}

/** Return true if an error looks like a stale lazy-loaded Vite JS or CSS chunk failure. */
export function isChunkLoadError(error: unknown): boolean {
  const message = getErrorMessage(error);
  if (!message) {
    return false;
  }
  return CHUNK_ERROR_PATTERNS.some((pattern) => pattern.test(message));
}

function readDefaultStorage(): Pick<Storage, "getItem" | "setItem"> | null {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

function readReloadRecord(
  storage: Pick<Storage, "getItem" | "setItem"> | null,
): ChunkReloadRecord | null {
  if (!storage) {
    return null;
  }
  try {
    const raw = storage.getItem(CHUNK_RELOAD_STORAGE_KEY);
    if (!raw) {
      return null;
    }
    const parsed: unknown = JSON.parse(raw);
    if (
      parsed !== null &&
      typeof parsed === "object" &&
      "href" in parsed &&
      "at" in parsed &&
      typeof (parsed as { href: unknown }).href === "string" &&
      typeof (parsed as { at: unknown }).at === "number"
    ) {
      return parsed as ChunkReloadRecord;
    }
  } catch {
    return null;
  }
  return null;
}

/**
 * Reload once when a dynamic chunk fails to load after an upgrade or redeploy,
 * guarded by a per-URL cooldown in sessionStorage to prevent reload loops.
 */
export function tryRecoverChunkError(
  error: unknown,
  options?: TryRecoverChunkErrorOptions,
): boolean {
  if (options?.force !== true && !isChunkLoadError(error)) {
    return false;
  }

  const href = options?.href ?? window.location.href;
  const now = options?.now ?? Date.now();
  const reload = options?.reload ?? (() => window.location.reload());
  const storage =
    options && "storage" in options
      ? (options.storage ?? null)
      : readDefaultStorage();

  const previous = readReloadRecord(storage);
  if (
    previous &&
    previous.href === href &&
    now - previous.at < CHUNK_RELOAD_COOLDOWN_MS
  ) {
    return false;
  }

  if (storage) {
    try {
      storage.setItem(
        CHUNK_RELOAD_STORAGE_KEY,
        JSON.stringify({ href, at: now }),
      );
    } catch {
      // Ignore storage quota or security errors; still perform the reload once.
    }
  }

  reload();
  return true;
}

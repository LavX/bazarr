import { describe, expect, it, vi } from "vitest";
import {
  CHUNK_RELOAD_COOLDOWN_MS,
  CHUNK_RELOAD_STORAGE_KEY,
  isChunkLoadError,
  tryRecoverChunkError,
} from "@/utilities/chunkReload";

function createMemoryStorage(): Pick<Storage, "getItem" | "setItem"> {
  const data = new Map<string, string>();
  return {
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => {
      data.set(key, value);
    },
  };
}

describe("isChunkLoadError", () => {
  it("matches stale JS and CSS dynamic import failures across browsers", () => {
    expect(
      isChunkLoadError(
        new TypeError(
          "Failed to fetch dynamically imported module: http://host/assets/SubtitleEditor-123.js",
        ),
      ),
    ).toBe(true);
    expect(
      isChunkLoadError(
        new Error("error loading dynamically imported module: /assets/Foo.js"),
      ),
    ).toBe(true);
    expect(
      isChunkLoadError(new Error("Importing a module script failed.")),
    ).toBe(true);
    expect(
      isChunkLoadError(new Error("Unable to preload CSS for /assets/Foo.css")),
    ).toBe(true);
    expect(isChunkLoadError(new Error("Loading CSS chunk 42 failed"))).toBe(
      true,
    );
  });

  it("ignores ordinary runtime errors", () => {
    expect(isChunkLoadError(new Error("boom"))).toBe(false);
    expect(isChunkLoadError(null)).toBe(false);
  });
});

describe("tryRecoverChunkError", () => {
  const chunkError = new TypeError(
    "Failed to fetch dynamically imported module: http://host/assets/SubtitleEditor-123.js",
  );

  it("reloads once per URL within the cooldown and skips repeats", () => {
    const storage = createMemoryStorage();
    const reload = vi.fn();
    const href = "http://localhost/subtitles/preview/movie/1845/hu";

    expect(
      tryRecoverChunkError(chunkError, { href, now: 1_000, reload, storage }),
    ).toBe(true);
    expect(reload).toHaveBeenCalledTimes(1);
    expect(storage.getItem(CHUNK_RELOAD_STORAGE_KEY)).toBe(
      JSON.stringify({ href, at: 1_000 }),
    );

    expect(
      tryRecoverChunkError(chunkError, {
        href,
        now: 1_000 + CHUNK_RELOAD_COOLDOWN_MS - 1,
        reload,
        storage,
      }),
    ).toBe(false);
    expect(reload).toHaveBeenCalledTimes(1);

    expect(
      tryRecoverChunkError(chunkError, {
        href,
        now: 1_000 + CHUNK_RELOAD_COOLDOWN_MS,
        reload,
        storage,
      }),
    ).toBe(true);
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it("reloads for a different URL and tolerates throwing storage", () => {
    const storage = createMemoryStorage();
    const reload = vi.fn();

    expect(
      tryRecoverChunkError(chunkError, {
        href: "http://localhost/route-a",
        now: 5_000,
        reload,
        storage,
      }),
    ).toBe(true);
    expect(
      tryRecoverChunkError(chunkError, {
        href: "http://localhost/route-b",
        now: 5_500,
        reload,
        storage,
      }),
    ).toBe(true);
    expect(reload).toHaveBeenCalledTimes(2);

    const throwingStorage: Pick<Storage, "getItem" | "setItem"> = {
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("blocked");
      },
    };
    expect(
      tryRecoverChunkError(chunkError, {
        href: "http://localhost/route-c",
        now: 6_000,
        reload,
        storage: throwingStorage,
      }),
    ).toBe(true);
    expect(reload).toHaveBeenCalledTimes(3);
  });
});

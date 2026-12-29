/* eslint-disable camelcase -- transport names. */
import { describe, expect, it } from "vitest";
import "@/tests";
import { permissionLabel } from "@/components/plugin-consent/format";
import {
  catalog,
  communitySource,
  entry,
  installation,
  officialSource,
} from "./fixtures";
import {
  installedRows,
  manifestFacts,
  marketplaceRows,
  matchesQuery,
  permissionMark,
  safeHttpUrl,
  sandboxNote,
} from "./model";

describe("PluginHub sandbox model helpers", () => {
  const enforcedSandbox = {
    workers_sandboxed: true,
    filesystem: "enforced",
    network: "enforced",
  };
  const unsandboxed = {
    workers_sandboxed: false,
    filesystem: "none",
    network: "none",
    label: "Not sandboxed on this host",
  };

  it("marks enforced permissions for Python workers and declared for OCI and archive runtimes", () => {
    expect(permissionMark("network", enforcedSandbox, "python")).toBe(
      "enforced",
    );
    expect(permissionMark("media_read", enforcedSandbox, null)).toBe(
      "enforced",
    );
    expect(permissionMark("media_write", enforcedSandbox, "python")).toBe(
      "enforced",
    );
    expect(permissionMark("media_write", enforcedSandbox, "oci")).toBe(
      "declared",
    );
    expect(permissionLabel("media_write")).toBe(
      "Modify or replace media files in the target media folder",
    );
    expect(permissionMark("network", enforcedSandbox, "oci")).toBe("declared");
    expect(permissionMark("data_dir", enforcedSandbox, "archive")).toBe(
      "declared",
    );
  });

  it("shows the worker sandbox note only for unsandboxed Python plugins, never OCI or archive", () => {
    expect(sandboxNote(["network"], unsandboxed, "python")).toBe(
      "Not sandboxed on this host",
    );
    expect(sandboxNote(["network"], unsandboxed, null)).toBe(
      "Not sandboxed on this host",
    );
    expect(sandboxNote(["network"], unsandboxed, "oci")).toBeNull();
    expect(sandboxNote(["network"], unsandboxed, "archive")).toBeNull();
    expect(sandboxNote(["network"], enforcedSandbox, "python")).toBeNull();
  });
});

describe("PluginHub metadata and link sanitization", () => {
  it("accepts clean http/https URLs and rejects unsafe, credentialed, whitespace, or malformed links", () => {
    expect(safeHttpUrl("https://github.com/LavX/bazarr")).toBe(
      "https://github.com/LavX/bazarr",
    );
    expect(safeHttpUrl("http://example.com/docs")).toBe(
      "http://example.com/docs",
    );
    expect(safeHttpUrl("  http://example.com/docs  ")).toBeNull();
    expect(safeHttpUrl("javascript:alert(1)")).toBeNull();
    expect(safeHttpUrl("data:text/html,<script>alert(1)</script>")).toBeNull();
    expect(safeHttpUrl("ftp://example.com/file")).toBeNull();
    expect(safeHttpUrl("https://user:pass@example.com/docs")).toBeNull();
    expect(safeHttpUrl("https://@example.com/docs")).toBeNull();
    expect(safeHttpUrl("https://example.com/bad\nline")).toBeNull();
    expect(safeHttpUrl("https://example.com/docs\n")).toBeNull();
    expect(safeHttpUrl("https://example.com/bad\u00a0nbsp")).toBeNull();
    expect(safeHttpUrl("https://[::1")).toBeNull();
    expect(safeHttpUrl("https://example.com:99999/docs")).toBeNull();
    expect(safeHttpUrl("not a url")).toBeNull();
    expect(safeHttpUrl(null)).toBeNull();
  });

  it("extracts author and links, deduplicates homepage, and safely derives a GitHub fallback", () => {
    const withExplicit = entry("alpha", "translator", {
      author: "  LavX  ",
      docs_url: "https://lavx.github.io/bazarr/guides/ai-translation.html",
      repository: "https://github.com/LavX/ai-subtitle-translator",
      homepage: "https://lavx.github.io/bazarr/guides/ai-translation.html",
    });
    const facts = manifestFacts(withExplicit);
    expect(facts.author).toBe("LavX");
    expect(facts.docsUrl).toBe(
      "https://lavx.github.io/bazarr/guides/ai-translation.html",
    );
    expect(facts.repositoryUrl).toBe(
      "https://github.com/LavX/ai-subtitle-translator",
    );
    expect(facts.homepageUrl).toBeNull();

    const withBadAuthor = entry("bad_author", "translator", {
      author: "LavX\u00a0Team",
    });
    expect(manifestFacts(withBadAuthor).author).toBeNull();

    const withFallback = entry("beta", "extension", {
      source: {
        type: "github",
        repo: "LavX/bazarr-plugin-catalog",
        ref: "/main/",
        path: "/plugins/beta/",
      },
    });
    expect(manifestFacts(withFallback).repositoryUrl).toBe(
      "https://github.com/LavX/bazarr-plugin-catalog/tree/main/plugins/beta",
    );

    const withTraversalRepo = entry("evil", "extension", {
      source: {
        type: "github",
        repo: "../attacker",
        ref: "main",
        path: "plugins/evil",
      },
    });
    expect(manifestFacts(withTraversalRepo).repositoryUrl).toBeNull();
  });

  it("fills missing creator and link metadata from a bound catalog entry without leaking to local installs", () => {
    const catEntry = entry("ai_translator", "translator", {
      author: "LavX",
      docs_url: "https://lavx.github.io/bazarr/guides/ai-translation.html",
      repository: "https://github.com/LavX/ai-subtitle-translator",
    });
    const oldBoundInstall = installation("ai_translator", "translator", {
      source: {
        type: "github",
        repo: "LavX/bazarr-plugin-catalog",
        ref: "main",
        path: "plugins/ai_translator",
      },
    });
    const localInstall = installation(
      "ai_translator",
      "translator",
      {},
      {
        origin: "local",
        source_id: null,
        source_name: null,
        source_bound: false,
      },
    );
    const cat = catalog([catEntry], [officialSource]);

    const [boundRow] = installedRows(cat, [oldBoundInstall], "all");
    expect(boundRow.facts.author).toBe("LavX");
    expect(boundRow.facts.docsUrl).toBe(
      "https://lavx.github.io/bazarr/guides/ai-translation.html",
    );
    expect(boundRow.facts.repositoryUrl).toBe(
      "https://github.com/LavX/ai-subtitle-translator",
    );
    expect(matchesQuery(boundRow, "lavx")).toBe(true);

    const [localRow] = installedRows(cat, [localInstall], "all");
    expect(localRow.facts.author).toBeNull();
    expect(localRow.facts.docsUrl).toBeNull();
    expect(localRow.facts.repositoryUrl).toBeNull();

    const [marketLocalRow] = marketplaceRows(cat, [localInstall], "all");
    expect(marketLocalRow.facts.author).toBeNull();
    expect(marketLocalRow.facts.docsUrl).toBeNull();

    const explicitRepoInstall = installation("ai_translator", "translator", {
      repository: "https://github.com/LavX/pinned-translator-fork",
    });
    const [pinnedRow] = installedRows(cat, [explicitRepoInstall], "all");
    expect(pinnedRow.facts.repositoryUrl).toBe(
      "https://github.com/LavX/pinned-translator-fork",
    );
  });

  it("keeps extendsName scoped to the same catalog source instead of leaking names from unrelated sources", () => {
    const officialChild = entry(
      "whisper_gpu",
      "service",
      {
        extends: { id: "whisper", capability: "whisper.transcriber.v1" },
      },
      { name: "Whisper GPU" },
    );
    const thirdPartyParent = entry(
      "whisper",
      "transcriber",
      {},
      {
        source: "community",
        source_name: "Community",
        name: "Spoofed Community Whisper",
        trusted: false,
      },
    );
    const thirdPartyInstalledParent = installation(
      "whisper",
      "transcriber",
      {},
      {
        source_id: "community",
        source_name: "Community",
        name: "Spoofed Installed Whisper",
        trusted: false,
      },
    );
    const cat = catalog(
      [officialChild, thirdPartyParent],
      [officialSource, communitySource],
    );

    const [row] = marketplaceRows(cat, [thirdPartyInstalledParent], "service");
    expect(row.extendsName).toBe("whisper");

    const officialParent = entry(
      "whisper",
      "transcriber",
      {},
      { name: "WhisperAI" },
    );
    const sameSourceCat = catalog(
      [officialChild, officialParent, thirdPartyParent],
      [officialSource, communitySource],
    );
    const [sameSourceRow] = marketplaceRows(
      sameSourceCat,
      [thirdPartyInstalledParent],
      "service",
    );
    expect(sameSourceRow.extendsName).toBe("WhisperAI");
  });
});

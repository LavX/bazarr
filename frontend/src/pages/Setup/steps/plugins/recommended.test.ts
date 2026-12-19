import { describe, expect, it } from "vitest";
import type { ProviderHubCatalogEntry } from "@/apis/raw/providerHub";
import {
  isRecommendedPlugin,
  partitionCatalogPlugins,
  RECOMMENDED_PLUGIN_IDS,
} from "./recommended";

function entry(
  providerId: string,
  kind: string,
  name = providerId,
): ProviderHubCatalogEntry {
  return {
    // eslint-disable-next-line camelcase -- API transport field.
    provider_id: providerId,
    name,
    version: "1.0.0",
    source: "official_plugins",
    trusted: true,
    manifest: { kind, description: `${name} description` },
  };
}

describe("recommended plugin helpers", () => {
  it("recognizes the curated recommended plugin IDs", () => {
    for (const id of RECOMMENDED_PLUGIN_IDS) {
      expect(isRecommendedPlugin(id)).toBe(true);
    }
    expect(isRecommendedPlugin("whisper")).toBe(false);
    expect(isRecommendedPlugin("ai_translator")).toBe(false);
  });

  it("partitions catalog plugins, excludes translators, preserves recommended order, and omits missing IDs", () => {
    const entries = [
      entry("workflow", "automation", "Subtitle Workflows"),
      entry("ai_translator", "translator", "AI Subtitle Translator"),
      entry("google_translate", "translator", "Google Translate"),
      entry("whisper", "transcription", "WhisperAI"),
      entry("ai_repair", "post_processor", "AI Subtitle Repair"),
      entry("flaresolverr", "helper", "FlareSolverr"),
      entry("context_memory", "extension", "Per-Title Context Memory"),
    ];

    const { recommended, more } = partitionCatalogPlugins(entries);

    // context_sources is absent from this channel and is omitted without ghost cards.
    expect(recommended.map((p) => p.provider_id)).toEqual([
      "ai_repair",
      "context_memory",
      "workflow",
    ]);
    expect(more.map((p) => p.provider_id)).toEqual(["flaresolverr", "whisper"]);
  });

  it("deduplicates entries by provider_id", () => {
    const entries = [
      entry("ai_repair", "post_processor", "AI Subtitle Repair"),
      entry("ai_repair", "post_processor", "Duplicate"),
      entry("whisper", "transcription", "WhisperAI"),
    ];

    const { recommended, more } = partitionCatalogPlugins(entries);
    expect(recommended).toHaveLength(1);
    expect(recommended[0].name).toBe("AI Subtitle Repair");
    expect(more).toHaveLength(1);
  });
});

import type { ProviderHubCatalogEntry } from "@/apis/raw/providerHub";
import { parseManifest } from "@/components/hub/utils";

export const RECOMMENDED_PLUGIN_IDS = [
  "ai_repair",
  "context_memory",
  "context_sources",
  "workflow",
] as const;

const RECOMMENDED_SET = new Set<string>(RECOMMENDED_PLUGIN_IDS);

export function pluginKindOf(entry: ProviderHubCatalogEntry): string {
  const manifest = parseManifest(entry);
  const kind = manifest?.kind;
  return typeof kind === "string" ? kind.trim().toLowerCase() : "";
}

export function isRecommendedPlugin(providerId: string): boolean {
  return RECOMMENDED_SET.has(providerId);
}

export interface PartitionedCatalogPlugins {
  recommended: ProviderHubCatalogEntry[];
  more: ProviderHubCatalogEntry[];
}

/**
 * Splits catalog plugins into the curated recommended list (in declared order)
 * and all other non-translator plugins. Translator plugins are excluded because
 * the Translation step immediately before this step handles them. Any
 * recommended ID absent from the active catalog channel is omitted cleanly.
 */
export function partitionCatalogPlugins(
  entries: readonly ProviderHubCatalogEntry[],
): PartitionedCatalogPlugins {
  const byId = new Map<string, ProviderHubCatalogEntry>();
  for (const entry of entries) {
    if (!entry.provider_id || byId.has(entry.provider_id)) {
      continue;
    }
    if (pluginKindOf(entry) === "translator") {
      continue;
    }
    byId.set(entry.provider_id, entry);
  }

  const recommended: ProviderHubCatalogEntry[] = [];
  for (const id of RECOMMENDED_PLUGIN_IDS) {
    const match = byId.get(id);
    if (match) {
      recommended.push(match);
    }
  }

  const more: ProviderHubCatalogEntry[] = [];
  for (const [id, entry] of byId.entries()) {
    if (!RECOMMENDED_SET.has(id)) {
      more.push(entry);
    }
  }
  more.sort((a, b) =>
    (a.name || a.provider_id).localeCompare(b.name || b.provider_id),
  );

  return { recommended, more };
}

import type { ProviderHubCatalogEntry } from "@/apis/raw/providerHub";
import { getLatestCatalogEntry, parseManifest } from "@/components/hub/utils";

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

function selectLatestEntry(
  providerId: string,
  candidates: readonly ProviderHubCatalogEntry[],
): ProviderHubCatalogEntry {
  const nonBundled = candidates.filter((entry) => entry.origin !== "bundled");
  const originPool = nonBundled.length > 0 ? nonBundled : candidates;

  const unblocked = originPool.filter(
    (entry) =>
      !(
        typeof entry.blocked_reason === "string" &&
        entry.blocked_reason.trim().length > 0
      ),
  );
  const preferredPool = unblocked.length > 0 ? unblocked : originPool;

  return (
    getLatestCatalogEntry(
      { sources: [], entries: [...preferredPool] },
      providerId,
    ) ?? preferredPool[0]
  );
}

/**
 * Splits catalog plugins into the curated recommended list (in declared order)
 * and all other non-translator plugins. Translator plugins are excluded because
 * the Translation step immediately before this step handles them. When multiple
 * entries exist for the same plugin ID, prefers non-bundled over bundled,
 * unblocked over blocked, and the highest semver version. Any recommended ID
 * absent from the active catalog channel is omitted cleanly.
 */
export function partitionCatalogPlugins(
  entries: readonly ProviderHubCatalogEntry[],
): PartitionedCatalogPlugins {
  const grouped = new Map<string, ProviderHubCatalogEntry[]>();
  for (const entry of entries) {
    if (!entry.provider_id) {
      continue;
    }
    if (pluginKindOf(entry) === "translator") {
      continue;
    }
    const existing = grouped.get(entry.provider_id);
    if (existing) {
      existing.push(entry);
    } else {
      grouped.set(entry.provider_id, [entry]);
    }
  }

  const byId = new Map<string, ProviderHubCatalogEntry>();
  for (const [id, candidates] of grouped.entries()) {
    byId.set(id, selectLatestEntry(id, candidates));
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

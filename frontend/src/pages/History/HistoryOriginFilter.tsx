import { FunctionComponent, useMemo } from "react";
import { Link } from "react-router";
import { Anchor, Group, Select } from "@mantine/core";
import { isUserOwnedSubtitleProvider } from "@/components/bazarr/HistoryProvider";

export type HistoryOriginFilterValue =
  | ""
  | "provider_human"
  | "third_party_mt"
  | "third_party_ai"
  | "user_translated";

export const HISTORY_ORIGIN_OPTIONS: {
  value: HistoryOriginFilterValue;
  label: string;
}[] = [
  { value: "provider_human", label: "Provider Human" },
  { value: "third_party_mt", label: "Third-party MT" },
  { value: "third_party_ai", label: "Provider AI" },
  { value: "user_translated", label: "Bazarr+ Translated" },
];

export function classifyHistoryRowOrigin(row: {
  action?: number;
  provider?: string | null;
  ai_translated?: boolean;
  machine_translated?: boolean;
}): HistoryOriginFilterValue {
  if (isUserOwnedSubtitleProvider(row.provider, row.action)) {
    return "user_translated";
  }
  if (row.machine_translated === true) {
    return "third_party_mt";
  }
  if (row.ai_translated === true) {
    return "third_party_ai";
  }
  return "provider_human";
}

export function matchesHistoryOriginAndProvider(
  row: {
    action?: number;
    provider?: string | null;
    ai_translated?: boolean;
    machine_translated?: boolean;
  },
  providerFilter: string | null,
  originFilter: string | null,
): boolean {
  if (
    providerFilter &&
    (row.provider ?? "").toLowerCase() !== providerFilter.toLowerCase()
  ) {
    return false;
  }
  if (originFilter) {
    return classifyHistoryRowOrigin(row) === originFilter;
  }
  return true;
}

export function buildSubtitlesDeepLink(options: {
  mediaType?: "movie" | "episode" | "sports";
  provider?: string | null;
  origin?: string | null;
}): string {
  const params = new URLSearchParams();
  if (options.mediaType) {
    params.set("media_type", options.mediaType);
  }
  if (options.provider) {
    params.set("provider", options.provider);
  }
  if (options.origin === "third_party_mt") {
    params.set("origin", "third_party_mt,legacy_subtitlecat");
  } else if (options.origin) {
    params.set("origin", options.origin);
  }
  const qs = params.toString();
  return qs ? `/subtitles?${qs}` : "/subtitles";
}

interface HistoryOriginFilterProps {
  mediaType: "movie" | "episode" | "sports";
  providers: string[];
  providerFilter: string | null;
  onProviderChange: (value: string | null) => void;
  originFilter: string | null;
  onOriginChange: (value: string | null) => void;
  showProviderSelect?: boolean;
}

export const HistoryOriginFilter: FunctionComponent<
  HistoryOriginFilterProps
> = ({
  mediaType,
  providers,
  providerFilter,
  onProviderChange,
  originFilter,
  onOriginChange,
  showProviderSelect = true,
}) => {
  const providerOptions = useMemo(
    () =>
      Array.from(new Set(providers.filter(Boolean)))
        .sort((a, b) => a.localeCompare(b))
        .map((p) => ({ value: p, label: p })),
    [providers],
  );

  const deepLink = buildSubtitlesDeepLink({
    mediaType,
    provider: providerFilter,
    origin: originFilter,
  });

  return (
    <Group gap="xs" align="center" wrap="wrap">
      {showProviderSelect && (
        <Select
          aria-label="Filter by provider"
          placeholder="Provider"
          clearable
          searchable
          size="xs"
          w={160}
          value={providerFilter}
          onChange={onProviderChange}
          data={providerOptions}
        />
      )}
      <Select
        aria-label="Filter by origin"
        placeholder="Origin"
        clearable
        size="xs"
        w={170}
        value={originFilter}
        onChange={onOriginChange}
        data={HISTORY_ORIGIN_OPTIONS}
      />
      <Anchor component={Link} to={deepLink} size="xs">
        Open in Subtitles
      </Anchor>
    </Group>
  );
};

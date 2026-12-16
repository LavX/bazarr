import { ReactNode, useCallback, useMemo, useState } from "react";
import {
  ActionIcon,
  Badge,
  Box,
  Checkbox,
  Collapse,
  Divider,
  Group,
  Indicator,
  MultiSelect,
  Paper,
  Select,
  Stack,
  Text,
  TextInput,
  Tooltip,
  UnstyledButton,
  VisuallyHidden,
} from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import {
  faClosedCaptioning,
  faEraser,
  faFilter,
  faPercent,
  faSearch,
  faServer,
  faTag,
  faTimes,
  faTv,
  faVolumeUp,
  faVolumeXmark,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useQuery } from "@tanstack/react-query";
import { ColumnDef, Row } from "@tanstack/react-table";
import { useAudioLanguages } from "@/apis/hooks";
import { UsePaginationQueryResult } from "@/apis/queries/hooks";
import { QueryPageTable, Toolbox } from "@/components";
import styles from "./ItemView.module.scss";

// Subtitle-completeness filter. "any" does not filter; "complete" keeps rows
// with nothing missing; "missing" keeps rows still missing something. What
// counts as complete differs by kind, so the page supplies `subtitlesStatus`
// to classify a row.
export type SubtitlesFilter = "any" | "complete" | "missing";

// How a row sits against the completeness filter. "untracked" rows have no
// subtitles to complete (no language profile, or nothing that can be missing),
// so they belong to neither group and drop out whenever the filter narrows.
export type SubtitlesStatus = "complete" | "missing" | "untracked";

const SUBTITLES_FILTER_OPTIONS: { value: SubtitlesFilter; label: string }[] = [
  { value: "any", label: "Any" },
  { value: "complete", label: "Complete" },
  { value: "missing", label: "Missing some" },
];

// Series airing status filter. "all" shows every row including rows whose
// status is unknown (for example Media Sources shows). Narrowing to
// "continuing" or "ended" keeps only rows matching that status.
export type SeriesStatusFilter = "all" | "continuing" | "ended";

export type SeriesAiringStatus = "continuing" | "ended" | "unknown";

const SERIES_STATUS_FILTER_OPTIONS: {
  value: SeriesStatusFilter;
  label: string;
}[] = [
  { value: "all", label: "All" },
  { value: "continuing", label: "Continuing" },
  { value: "ended", label: "Ended" },
];

// Score filter. "any" does not filter; the others narrow by the item's lowest
// current-subtitle score. "full" keeps a perfect 100 %; "notFull" keeps
// anything short of it; "belowThreshold" keeps anything under the configured
// acceptance threshold. A row with no known score (null) belongs to none of
// them, so it drops out whenever the filter narrows, the way an untracked row
// does in the subtitles filter. What the score is differs by kind, so the page
// supplies `scoreValue` to read it and `scoreThreshold` for the threshold group.
export type ScoreFilter = "any" | "full" | "notFull" | "belowThreshold";

interface Props<T extends Item.Base = Item.Base> {
  query: UsePaginationQueryResult<T>;
  columns: ColumnDef<T>[];
  searchValue?: string;
  onSearchChange?: (value: string) => void;
  audioLanguages?: string[];
  onAudioLanguagesChange?: (values: string[]) => void;
  excludeLanguages?: string[];
  onExcludeLanguagesChange?: (values: string[]) => void;
  includeSourceAudio?: boolean;
  // Subtitle-completeness filter: only wired when the page supplies both the
  // change handler and `subtitlesStatus`.
  subtitlesFilter?: SubtitlesFilter;
  onSubtitlesFilterChange?: (value: SubtitlesFilter) => void;
  subtitlesStatus?: (item: T) => SubtitlesStatus;
  // Series continuing/ended filter: only wired when the page supplies both
  // the change handler and `seriesAiringStatus`.
  seriesStatusFilter?: SeriesStatusFilter;
  onSeriesStatusFilterChange?: (value: SeriesStatusFilter) => void;
  seriesAiringStatus?: (item: T) => SeriesAiringStatus;
  // Score filter (Phase 3): only wired when the page supplies both the change
  // handler and `scoreValue` (the item's lowest current-subtitle score, or null
  // when none is known). `scoreThreshold` is the configured acceptance
  // threshold; undefined until settings load, when the "below threshold" label
  // drops its number.
  scoreFilter?: ScoreFilter;
  onScoreFilterChange?: (value: ScoreFilter) => void;
  scoreValue?: (item: T) => number | null;
  scoreThreshold?: number;
  // Instance filter (#156): options are this kind's instances; values are the
  // selected arr_instance_ids (as strings). Only wired when >1 instance exists.
  instanceOptions?: { value: string; label: string }[];
  instanceValues?: string[];
  onInstanceValuesChange?: (values: string[]) => void;
  instanceLabel?: "Instance" | "Source";
  showSingleInstance?: boolean;
  getInstanceValue?: (item: T) => string | undefined;
  needsAttention?: boolean;
  onNeedsAttentionChange?: (value: boolean) => void;
  clearSourceFilters?: () => void;
  getRowId?: (item: T) => string;
  tagValues?: string[];
  onTagValuesChange?: (values: string[]) => void;
  enableRowSelection?: boolean | ((row: Row<T>) => boolean);
  onSelectionChanged?: (selections: T[]) => void;
  selectionToolbar?: ReactNode;
  profileToolbar?: ReactNode;
  // What one row is, for the count the band leads with ("312 series").
  itemNoun?: { one: string; other: string };
}

const ITEMS = { one: "item", other: "items" };

function ItemView<T extends Item.Base>({
  query,
  columns,
  searchValue = "",
  onSearchChange,
  audioLanguages = [],
  onAudioLanguagesChange,
  excludeLanguages = [],
  onExcludeLanguagesChange,
  includeSourceAudio = false,
  subtitlesFilter = "any",
  onSubtitlesFilterChange,
  subtitlesStatus,
  seriesStatusFilter = "all",
  onSeriesStatusFilterChange,
  seriesAiringStatus,
  scoreFilter = "any",
  onScoreFilterChange,
  scoreValue,
  scoreThreshold,
  instanceOptions,
  instanceValues = [],
  onInstanceValuesChange,
  instanceLabel = "Instance",
  showSingleInstance = false,
  getInstanceValue,
  needsAttention = false,
  onNeedsAttentionChange,
  clearSourceFilters,
  getRowId,
  tagValues = [],
  onTagValuesChange,
  enableRowSelection,
  onSelectionChanged,
  selectionToolbar,
  profileToolbar,
  itemNoun = ITEMS,
}: Props<T>) {
  const showInstanceFilter =
    onInstanceValuesChange !== undefined &&
    instanceOptions !== undefined &&
    (instanceOptions.length > 1 ||
      instanceValues.length > 0 ||
      (showSingleInstance && instanceOptions.length > 0));
  const showSubtitlesFilter =
    onSubtitlesFilterChange !== undefined && subtitlesStatus !== undefined;
  const showSeriesStatusFilter =
    onSeriesStatusFilterChange !== undefined &&
    seriesAiringStatus !== undefined;
  const showScoreFilter =
    onScoreFilterChange !== undefined && scoreValue !== undefined;
  const { data: audioLangs = [] } = useAudioLanguages(true, includeSourceAudio);
  const [filtersOpen, setFiltersOpen] = useState(false);

  const langOptions = useMemo(
    () => audioLangs.map((l) => ({ value: l.code2, label: l.name })),
    [audioLangs],
  );
  // The tag options cannot come from the page on screen: rows beyond it can
  // carry tags the user must still be able to select, and an untagged first
  // page is not an empty library. Read every row through the all-rows entry
  // the query exposes, which shares the cache entry a filter activates, and
  // fetch it only while the panel offering the choices is open.
  const tagQuery = useQuery({
    ...query.allRows,
    enabled:
      query.allRows.enabled && filtersOpen && onTagValuesChange !== undefined,
  });
  const tagOptions = useMemo(
    () =>
      Array.from(
        new Set(
          (tagQuery.data?.data ?? query.data?.data ?? []).flatMap(
            (item) => item.tags ?? [],
          ),
        ),
      )
        .sort((a, b) => a.localeCompare(b))
        .map((tag) => ({ value: tag, label: tag })),
    [tagQuery.data, query.data],
  );

  // The threshold label tracks the live setting. Until it is known (still
  // loading, or the settings request failed) the option is disabled rather
  // than silently keeping every scored row.
  const scoreFilterOptions = useMemo<
    { value: ScoreFilter; label: string; disabled?: boolean }[]
  >(
    () => [
      { value: "any", label: "Any" },
      { value: "full", label: "Full (100%)" },
      { value: "notFull", label: "Not full (< 100%)" },
      {
        value: "belowThreshold",
        label:
          scoreThreshold != null
            ? `Below threshold (< ${scoreThreshold}%)`
            : "Below threshold",
        disabled: scoreThreshold == null,
      },
    ],
    [scoreThreshold],
  );

  const dataFilter = useCallback(
    (item: T) => {
      if (searchValue) {
        const lowerSearch = searchValue.toLowerCase();
        if (!item.title.toLowerCase().includes(lowerSearch)) {
          return false;
        }
      }
      if (audioLanguages.length > 0) {
        const itemLangs = item.audio_language ?? [];
        const hasMatchingLang = itemLangs.some((lang) =>
          audioLanguages.includes(lang.code2),
        );
        if (!hasMatchingLang) {
          return false;
        }
      }
      if (excludeLanguages.length > 0) {
        const itemLangs = item.audio_language ?? [];
        const hasExcludedLang = itemLangs.some((lang) =>
          excludeLanguages.includes(lang.code2),
        );
        if (hasExcludedLang) {
          return false;
        }
      }
      if (instanceValues.length > 0) {
        const arrId = (item as { arr_instance_id?: number }).arr_instance_id;
        const owner = getInstanceValue
          ? getInstanceValue(item)
          : arrId == null
            ? undefined
            : String(arrId);
        if (owner === undefined || !instanceValues.includes(owner)) {
          return false;
        }
      }
      if (
        tagValues.length > 0 &&
        !tagValues.some((tag) => item.tags?.includes(tag))
      ) {
        return false;
      }
      if (subtitlesFilter !== "any" && subtitlesStatus) {
        // "untracked" matches neither group, so it is dropped whenever the
        // filter narrows to "complete" or "missing".
        if (subtitlesStatus(item) !== subtitlesFilter) {
          return false;
        }
      }
      if (seriesStatusFilter !== "all" && seriesAiringStatus) {
        if (seriesAiringStatus(item) !== seriesStatusFilter) {
          return false;
        }
      }
      // The score predicate waits until the scored read answers: while the
      // query client hands back the previous scoreless list, every row would
      // look unknown and the table would empty for the length of the request.
      if (scoreFilter !== "any" && scoreValue && !query.isPlaceholderData) {
        const score = scoreValue(item);
        // A null score (no current subtitle with a known score) belongs to no
        // narrowing group, so it drops out whenever the filter narrows.
        if (score == null) return false;
        // Hash matches and other boosted matches can score above 100; they are
        // full, not outside every group.
        if (scoreFilter === "full" && score < 100) return false;
        if (scoreFilter === "notFull" && score >= 100) return false;
        // Before the threshold setting loads it is unknown, so the group keeps
        // every scored row rather than emptying the table.
        if (
          scoreFilter === "belowThreshold" &&
          scoreThreshold != null &&
          score >= scoreThreshold
        ) {
          return false;
        }
      }
      return true;
    },
    [
      searchValue,
      audioLanguages,
      excludeLanguages,
      instanceValues,
      getInstanceValue,
      tagValues,
      subtitlesFilter,
      subtitlesStatus,
      seriesStatusFilter,
      seriesAiringStatus,
      scoreFilter,
      scoreValue,
      scoreThreshold,
      query.isPlaceholderData,
    ],
  );

  const hasActiveFilter =
    searchValue.length > 0 ||
    audioLanguages.length > 0 ||
    excludeLanguages.length > 0 ||
    instanceValues.length > 0 ||
    tagValues.length > 0 ||
    subtitlesFilter !== "any" ||
    seriesStatusFilter !== "all" ||
    scoreFilter !== "any";

  // Compute active filter count (excluding search which is always visible)
  const activeFilterCount = useMemo(() => {
    let count = 0;
    if (audioLanguages.length > 0) count++;
    if (excludeLanguages.length > 0) count++;
    if (searchValue.length > 0) count++;
    if (instanceValues.length > 0) count++;
    if (needsAttention) count++;
    if (tagValues.length > 0) count++;
    if (subtitlesFilter !== "any") count++;
    if (seriesStatusFilter !== "all") count++;
    if (scoreFilter !== "any") count++;
    return count;
  }, [
    audioLanguages,
    excludeLanguages,
    searchValue,
    instanceValues,
    needsAttention,
    tagValues,
    subtitlesFilter,
    seriesStatusFilter,
    scoreFilter,
  ]);

  const activeFilterChips = useMemo(() => {
    const chips: {
      key: string;
      label: string;
      color: string;
      onRemove: () => void;
    }[] = [];

    if (searchValue.length > 0 && onSearchChange) {
      chips.push({
        key: "search",
        label: `Title: "${searchValue}"`,
        color: "blue",
        onRemove: () => onSearchChange(""),
      });
    }

    if (audioLanguages.length > 0 && onAudioLanguagesChange) {
      const names = audioLanguages
        .map((code) => langOptions.find((l) => l.value === code)?.label ?? code)
        .join(", ");
      chips.push({
        key: "include-audio",
        label: `Include audio: ${names}`,
        color: "teal",
        onRemove: () => onAudioLanguagesChange([]),
      });
    }

    if (excludeLanguages.length > 0 && onExcludeLanguagesChange) {
      const names = excludeLanguages
        .map((code) => langOptions.find((l) => l.value === code)?.label ?? code)
        .join(", ");
      chips.push({
        key: "exclude-audio",
        label: `Exclude audio: ${names}`,
        color: "red",
        onRemove: () => onExcludeLanguagesChange([]),
      });
    }

    if (instanceValues.length > 0 && onInstanceValuesChange) {
      const names = instanceValues
        .map((id) => instanceOptions?.find((o) => o.value === id)?.label ?? id)
        .join(", ");
      chips.push({
        key: "instance",
        label: `${instanceLabel}: ${names}`,
        color: "grape",
        onRemove: () => onInstanceValuesChange([]),
      });
    }

    if (needsAttention && onNeedsAttentionChange) {
      chips.push({
        key: "needs-attention",
        label: "Needs attention",
        color: "yellow",
        onRemove: () => onNeedsAttentionChange(false),
      });
    }

    if (tagValues.length > 0 && onTagValuesChange) {
      chips.push({
        key: "tags",
        label: `Tags: ${tagValues.join(", ")}`,
        color: "violet",
        onRemove: () => onTagValuesChange([]),
      });
    }

    if (subtitlesFilter !== "any" && onSubtitlesFilterChange) {
      const name =
        SUBTITLES_FILTER_OPTIONS.find((o) => o.value === subtitlesFilter)
          ?.label ?? subtitlesFilter;
      chips.push({
        key: "subtitles",
        label: `Subtitles: ${name}`,
        color: "cyan",
        onRemove: () => onSubtitlesFilterChange("any"),
      });
    }

    if (seriesStatusFilter !== "all" && onSeriesStatusFilterChange) {
      const name =
        SERIES_STATUS_FILTER_OPTIONS.find((o) => o.value === seriesStatusFilter)
          ?.label ?? seriesStatusFilter;
      chips.push({
        key: "series-status",
        label: `Series status: ${name}`,
        color: "orange",
        onRemove: () => onSeriesStatusFilterChange("all"),
      });
    }

    if (scoreFilter !== "any" && onScoreFilterChange) {
      const name =
        scoreFilterOptions.find((o) => o.value === scoreFilter)?.label ??
        scoreFilter;
      chips.push({
        key: "score",
        label: `Score: ${name}`,
        color: "indigo",
        onRemove: () => onScoreFilterChange("any"),
      });
    }

    return chips;
  }, [
    searchValue,
    audioLanguages,
    excludeLanguages,
    instanceValues,
    tagValues,
    subtitlesFilter,
    seriesStatusFilter,
    scoreFilter,
    scoreFilterOptions,
    instanceOptions,
    instanceLabel,
    needsAttention,
    onNeedsAttentionChange,
    langOptions,
    onSearchChange,
    onAudioLanguagesChange,
    onExcludeLanguagesChange,
    onInstanceValuesChange,
    onTagValuesChange,
    onSubtitlesFilterChange,
    onSeriesStatusFilterChange,
    onScoreFilterChange,
  ]);

  const clearAllFilters = useCallback(() => {
    onSearchChange?.("");
    onAudioLanguagesChange?.([]);
    onExcludeLanguagesChange?.([]);
    if (clearSourceFilters) clearSourceFilters();
    else onInstanceValuesChange?.([]);
    onTagValuesChange?.([]);
    onSubtitlesFilterChange?.("any");
    onSeriesStatusFilterChange?.("all");
    onScoreFilterChange?.("any");
  }, [
    onSearchChange,
    onAudioLanguagesChange,
    onExcludeLanguagesChange,
    onInstanceValuesChange,
    clearSourceFilters,
    onTagValuesChange,
    onSubtitlesFilterChange,
    onSeriesStatusFilterChange,
    onScoreFilterChange,
  ]);

  const hasAnyFilterControl =
    onAudioLanguagesChange !== undefined ||
    onExcludeLanguagesChange !== undefined ||
    showInstanceFilter ||
    onNeedsAttentionChange !== undefined ||
    onTagValuesChange !== undefined ||
    showSubtitlesFilter ||
    showSeriesStatusFilter ||
    showScoreFilter;

  // The band's left side is never empty. While rows are selected it holds the
  // batch tools; otherwise it says how many rows there are and which filters
  // are narrowing them. The filters used to render as a second band under
  // this one, beside a left half that held nothing at all.
  const holdsActions = Boolean(selectionToolbar || profileToolbar);

  const { totalCount, fetchAll } = query.paginationStatus;
  const rows = query.data?.data;
  const placeholder = query.isPlaceholderData;
  // Only a whole-library read can say how many rows a filter kept. Every
  // caller fetches all rows while a filter is active, since the filter runs
  // over query.data, but a page of them gives a confident wrong count. That
  // includes the moment a filter starts: Sports switches to the all-rows
  // query then, and until it answers the query client hands back the page
  // it had as placeholder data. Either way this says nothing rather than
  // something false.
  const shownCount = useMemo(() => {
    if (!hasActiveFilter || !rows || !fetchAll || placeholder) return null;
    return rows.filter(dataFilter).length;
  }, [hasActiveFilter, rows, fetchAll, placeholder, dataFilter]);

  let countLabel = "";
  if (rows !== undefined && (!hasActiveFilter || shownCount !== null)) {
    const noun = totalCount === 1 ? itemNoun.one : itemNoun.other;
    const total = totalCount.toLocaleString();
    countLabel =
      shownCount === null
        ? `${total} ${noun}`
        : `${shownCount.toLocaleString()} of ${total} ${noun}`;
  }
  // Read out once the typing settles, not at every keystroke.
  const [announcedCount] = useDebouncedValue(countLabel, 500);
  // While every row is still on its way the count says nothing, and an empty
  // count gave its width to the search field on a phone, which took it back
  // once the count returned. The total is known all along and is what the
  // band has said since its first load, so the label falls back to it:
  // truthful text that keeps the width and never shows a filtered number
  // before the real one is known. The status region above keeps saying
  // nothing, so screen readers hear no total mid-filter either.
  let displayLabel = countLabel;
  if (displayLabel === "" && totalCount > 0) {
    const noun = totalCount === 1 ? itemNoun.one : itemNoun.other;
    displayLabel = `${totalCount.toLocaleString()} ${noun}`;
  }

  return (
    <Stack gap={0}>
      <Toolbox
        className={styles.band}
        data-holds={holdsActions ? "actions" : "summary"}
      >
        <div className={styles.head}>
          {holdsActions ? (
            <Group gap="xs" role="group" aria-label="Batch actions">
              {selectionToolbar ? <Box>{selectionToolbar}</Box> : null}
              {profileToolbar ? <Box>{profileToolbar}</Box> : null}
            </Group>
          ) : (
            // Hidden from assistive technology because the status region
            // below says the same thing once the typing settles.
            <Text
              size="sm"
              fw={500}
              aria-hidden="true"
              className={styles.count}
            >
              {displayLabel}
            </Text>
          )}
          <Group gap="xs" className={styles.controls}>
            {hasAnyFilterControl && (
              <Tooltip
                label={filtersOpen ? "Hide filters" : "Show filters"}
                position="bottom"
                withArrow
              >
                <Indicator
                  label={activeFilterCount > 0 ? activeFilterCount : undefined}
                  size={16}
                  offset={4}
                  color="brand"
                  disabled={activeFilterCount === 0}
                >
                  <ActionIcon
                    variant="gradient"
                    gradient={{ from: "brand.5", to: "brand.6", deg: 135 }}
                    size="lg"
                    onClick={() => setFiltersOpen((v) => !v)}
                    aria-label="Toggle filters"
                    style={{ opacity: filtersOpen ? 1 : 0.9 }}
                  >
                    <FontAwesomeIcon icon={faFilter} />
                  </ActionIcon>
                </Indicator>
              </Tooltip>
            )}
            {onSearchChange !== undefined && (
              <TextInput
                placeholder="Search by title..."
                leftSection={
                  <FontAwesomeIcon icon={faSearch} size="sm" opacity={0.5} />
                }
                rightSection={
                  searchValue.length > 0 ? (
                    <UnstyledButton
                      onClick={() => onSearchChange("")}
                      style={{ display: "flex", alignItems: "center" }}
                      aria-label="Clear search"
                    >
                      <FontAwesomeIcon icon={faTimes} size="sm" opacity={0.5} />
                    </UnstyledButton>
                  ) : undefined
                }
                value={searchValue}
                onChange={(e) => onSearchChange(e.currentTarget.value)}
                size="sm"
                className={styles.search}
                styles={{
                  input: {
                    transition: "border-color 150ms ease",
                  },
                }}
              />
            )}
          </Group>
        </div>
        {/* Under the head in both states, so selecting a row never takes
            the filters away, and with them the only sign the table is
            narrowed. Badges wrap rather than elide: a truncated filter
            cannot say which filter it is. */}
        {activeFilterChips.length > 0 && (
          <Group gap={8} className={styles.filters}>
            <Text size="xs" c="var(--bz-text-tertiary)" fw={500}>
              Active filters:
            </Text>
            {activeFilterChips.map((chip) => (
              <Badge
                key={chip.key}
                color={chip.color}
                variant="light"
                size="sm"
                rightSection={
                  <UnstyledButton
                    onClick={chip.onRemove}
                    style={{
                      display: "flex",
                      alignItems: "center",
                      cursor: "pointer",
                      marginLeft: 2,
                    }}
                    aria-label={`Remove filter: ${chip.label}`}
                  >
                    <FontAwesomeIcon icon={faTimes} size="xs" />
                  </UnstyledButton>
                }
                styles={{
                  root: {
                    paddingRight: 6,
                    height: "auto",
                    minHeight: "var(--badge-height)",
                    maxWidth: "100%",
                  },
                  label: {
                    whiteSpace: "normal",
                    overflowWrap: "anywhere",
                  },
                }}
              >
                {chip.label}
              </Badge>
            ))}
            <Divider orientation="vertical" />
            <UnstyledButton onClick={clearAllFilters}>
              <Group gap={4}>
                <FontAwesomeIcon icon={faEraser} size="xs" opacity={0.6} />
                <Text size="xs" c="var(--bz-text-tertiary)" td="underline">
                  Clear all
                </Text>
              </Group>
            </UnstyledButton>
          </Group>
        )}
        <VisuallyHidden role="status">{announcedCount}</VisuallyHidden>
      </Toolbox>

      {/* Collapsible filter panel */}
      <Collapse expanded={filtersOpen}>
        <Paper
          px="md"
          py="sm"
          radius={0}
          style={{
            borderBottom: "1px solid var(--bz-border-divider)",
            backgroundColor: "var(--bz-surface-base)",
          }}
        >
          <Group gap="lg" align="flex-end" wrap="wrap">
            {onAudioLanguagesChange !== undefined && langOptions.length > 0 && (
              <Box style={{ flex: "1 1 200px", maxWidth: 280 }}>
                <Group gap={6} mb={4}>
                  <FontAwesomeIcon icon={faVolumeUp} size="xs" opacity={0.6} />
                  <Text size="xs" fw={500} c="var(--bz-text-tertiary)">
                    Include Audio Languages
                  </Text>
                </Group>
                <MultiSelect
                  placeholder={
                    audioLanguages.length > 0
                      ? undefined
                      : "Select languages to include..."
                  }
                  data={langOptions}
                  value={audioLanguages}
                  onChange={onAudioLanguagesChange}
                  searchable
                  clearable
                  size="sm"
                  maxDropdownHeight={250}
                  styles={{
                    input: {
                      minHeight: 36,
                    },
                  }}
                />
              </Box>
            )}
            {onExcludeLanguagesChange !== undefined &&
              langOptions.length > 0 && (
                <Box style={{ flex: "1 1 200px", maxWidth: 280 }}>
                  <Group gap={6} mb={4}>
                    <FontAwesomeIcon
                      icon={faVolumeXmark}
                      size="xs"
                      opacity={0.6}
                    />
                    <Text size="xs" fw={500} c="var(--bz-text-tertiary)">
                      Exclude Audio Languages
                    </Text>
                  </Group>
                  <MultiSelect
                    placeholder={
                      excludeLanguages.length > 0
                        ? undefined
                        : "Select languages to exclude..."
                    }
                    data={langOptions}
                    value={excludeLanguages}
                    onChange={onExcludeLanguagesChange}
                    searchable
                    clearable
                    size="sm"
                    maxDropdownHeight={250}
                    styles={{
                      input: {
                        minHeight: 36,
                      },
                    }}
                  />
                </Box>
              )}
            {showInstanceFilter && (
              <Box style={{ flex: "1 1 200px", maxWidth: 280 }}>
                <Group gap={6} mb={4}>
                  <FontAwesomeIcon icon={faServer} size="xs" opacity={0.6} />
                  <Text size="xs" fw={500} c="var(--bz-text-tertiary)">
                    {instanceLabel}
                  </Text>
                </Group>
                <MultiSelect
                  aria-label={instanceLabel}
                  placeholder={
                    instanceValues.length > 0
                      ? undefined
                      : `Filter by ${instanceLabel.toLowerCase()}...`
                  }
                  data={instanceOptions}
                  value={instanceValues}
                  onChange={onInstanceValuesChange}
                  clearable
                  size="sm"
                  maxDropdownHeight={250}
                  styles={{
                    input: {
                      minHeight: 36,
                    },
                  }}
                />
              </Box>
            )}
            {onNeedsAttentionChange && (
              <Checkbox
                label="Needs attention"
                checked={needsAttention}
                onChange={(event) =>
                  onNeedsAttentionChange(event.currentTarget.checked)
                }
                mb={8}
              />
            )}
            {onTagValuesChange !== undefined && (
              <Box style={{ flex: "1 1 200px", maxWidth: 280 }}>
                <Group gap={6} mb={4}>
                  <FontAwesomeIcon icon={faTag} size="xs" opacity={0.6} />
                  <Text size="xs" fw={500} c="var(--bz-text-tertiary)">
                    Tags
                  </Text>
                </Group>
                <MultiSelect
                  placeholder={
                    tagValues.length > 0
                      ? undefined
                      : tagOptions.length > 0
                        ? "Filter by tags..."
                        : "No tags available"
                  }
                  data={tagOptions}
                  value={tagValues}
                  onChange={onTagValuesChange}
                  searchable
                  clearable
                  size="sm"
                  maxDropdownHeight={250}
                  styles={{
                    input: {
                      minHeight: 36,
                    },
                  }}
                />
              </Box>
            )}
            {showSubtitlesFilter && (
              <Box style={{ flex: "1 1 200px", maxWidth: 280 }}>
                <Group gap={6} mb={4}>
                  <FontAwesomeIcon
                    icon={faClosedCaptioning}
                    size="xs"
                    opacity={0.6}
                  />
                  <Text size="xs" fw={500} c="var(--bz-text-tertiary)">
                    Subtitles
                  </Text>
                </Group>
                <Select
                  aria-label="Subtitles"
                  data={SUBTITLES_FILTER_OPTIONS}
                  value={subtitlesFilter}
                  onChange={(value) =>
                    onSubtitlesFilterChange?.(
                      (value as SubtitlesFilter | null) ?? "any",
                    )
                  }
                  allowDeselect={false}
                  size="sm"
                  maxDropdownHeight={250}
                  styles={{
                    input: {
                      minHeight: 36,
                    },
                  }}
                />
              </Box>
            )}
            {showSeriesStatusFilter && (
              <Box style={{ flex: "1 1 200px", maxWidth: 280 }}>
                <Group gap={6} mb={4}>
                  <FontAwesomeIcon icon={faTv} size="xs" opacity={0.6} />
                  <Text size="xs" fw={500} c="var(--bz-text-tertiary)">
                    Series Status
                  </Text>
                </Group>
                <Select
                  aria-label="Series status"
                  data={SERIES_STATUS_FILTER_OPTIONS}
                  value={seriesStatusFilter}
                  onChange={(value) =>
                    onSeriesStatusFilterChange?.(
                      (value as SeriesStatusFilter | null) ?? "all",
                    )
                  }
                  allowDeselect={false}
                  size="sm"
                  maxDropdownHeight={250}
                  styles={{
                    input: {
                      minHeight: 36,
                    },
                  }}
                />
              </Box>
            )}
            {showScoreFilter && (
              <Box style={{ flex: "1 1 200px", maxWidth: 280 }}>
                <Group gap={6} mb={4}>
                  <FontAwesomeIcon icon={faPercent} size="xs" opacity={0.6} />
                  <Text size="xs" fw={500} c="var(--bz-text-tertiary)">
                    Score
                  </Text>
                </Group>
                <Select
                  aria-label="Score"
                  data={scoreFilterOptions}
                  value={scoreFilter}
                  onChange={(value) =>
                    onScoreFilterChange?.(
                      (value as ScoreFilter | null) ?? "any",
                    )
                  }
                  allowDeselect={false}
                  size="sm"
                  maxDropdownHeight={250}
                  styles={{
                    input: {
                      minHeight: 36,
                    },
                  }}
                />
              </Box>
            )}
          </Group>
        </Paper>
      </Collapse>

      <QueryPageTable
        columns={columns}
        query={query}
        dataFilter={hasActiveFilter ? dataFilter : undefined}
        tableStyles={{ emptyText: "No items found" }}
        enableRowSelection={enableRowSelection}
        getRowId={getRowId}
        onRowSelectionChanged={(rows: Row<T>[]) => {
          onSelectionChanged?.(rows.map((r) => r.original));
        }}
      ></QueryPageTable>
    </Stack>
  );
}

export default ItemView;

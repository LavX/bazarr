import { type ReactNode, useCallback, useMemo, useState } from "react";
import {
  ActionIcon,
  Badge,
  Box,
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
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import {
  faEraser,
  faFilter,
  faHardDrive,
  faLanguage,
  faSearch,
  faTag,
  faTimes,
  faVolumeUp,
  faVolumeXmark,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useQuery } from "@tanstack/react-query";
import { ColumnDef, Row } from "@tanstack/react-table";
import { useIsAnyActionRunning } from "@/apis/hooks";
import { useAppTitle } from "@/apis/hooks/site";
import { UsePaginationQueryResult } from "@/apis/queries/hooks";
import { QueryPageTable, Toolbox } from "@/components";
import { MassTranslateModal } from "@/components/forms/MassTranslateForm";
import { WantedItem } from "@/components/forms/MassTranslateForm";
import { useModals } from "@/modules/modals";
import styles from "./WantedView.module.scss";

interface LangOption {
  value: string;
  label: string;
}

interface Props<T extends Wanted.Base & Wanted.RowOwner & { id: number }> {
  name: string;
  columns: ColumnDef<T>[];
  query: UsePaginationQueryResult<T>;
  searchValue?: string;
  onSearchChange?: (value: string) => void;
  audioLanguages?: string[];
  onAudioLanguagesChange?: (values: string[]) => void;
  excludeLanguages?: string[];
  onExcludeLanguagesChange?: (values: string[]) => void;
  tagValues?: string[];
  onTagValuesChange?: (values: string[]) => void;
  missingLanguage?: string;
  onMissingLanguageChange?: (value: string | null) => void;
  langOptions?: LangOption[];
  missingLangOptions?: LangOption[];
  dataFilter?: (item: T) => boolean;
  // Work Search All has although nothing is listed, e.g. pending duplicate
  // searches. It enables the button and never changes the list.
  pendingSearchCount?: number;
  searchAll?: () => Promise<void>;
  scanAll?: () => Promise<void>;
  canMassTranslate?: boolean;
  getWantedItem: (row: T) => WantedItem | null;
  sourceFilter?: ReactNode;
  arrActions?: boolean;
}

function WantedView<T extends Wanted.Base & Wanted.RowOwner & { id: number }>({
  name,
  columns,
  query,
  searchValue = "",
  onSearchChange,
  audioLanguages = [],
  onAudioLanguagesChange,
  excludeLanguages = [],
  onExcludeLanguagesChange,
  tagValues = [],
  onTagValuesChange,
  missingLanguage,
  onMissingLanguageChange,
  langOptions = [],
  missingLangOptions = [],
  dataFilter,
  pendingSearchCount = 0,
  searchAll,
  scanAll,
  canMassTranslate = true,
  getWantedItem,
  sourceFilter,
  arrActions = true,
}: Props<T>) {
  const dataCount = query.paginationStatus.totalCount;
  const hasTask = useIsAnyActionRunning();
  const modals = useModals();
  const [selectedRows, setSelectedRows] = useState<Row<T>[]>([]);
  const [filtersOpen, setFiltersOpen] = useState(false);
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

  useDocumentTitle(`Wanted ${name} - ${useAppTitle()}`);

  const handleRowSelectionChanged = useCallback((rows: Row<T>[]) => {
    setSelectedRows(rows);
  }, []);

  const handleMassTranslate = useCallback(() => {
    if (selectedRows.length === 0) return;

    const items = selectedRows.flatMap(
      (row) => getWantedItem(row.original) ?? [],
    );
    if (items.length === 0) return;

    modals.openContextModal(MassTranslateModal, {
      items,
      onComplete: () => {
        setSelectedRows([]);
      },
    });
  }, [selectedRows, getWantedItem, modals]);

  // Compute active filter count and chips
  const activeFilterCount = useMemo(() => {
    let count = 0;
    if (audioLanguages.length > 0) count++;
    if (excludeLanguages.length > 0) count++;
    if (missingLanguage) count++;
    if (searchValue.length > 0) count++;
    if (tagValues.length > 0) count++;
    return count;
  }, [
    audioLanguages,
    excludeLanguages,
    missingLanguage,
    searchValue,
    tagValues,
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

    if (missingLanguage && onMissingLanguageChange) {
      const name =
        missingLangOptions.find((l) => l.value === missingLanguage)?.label ??
        missingLanguage;
      chips.push({
        key: "missing-lang",
        label: `Missing subtitle: ${name}`,
        color: "orange",
        onRemove: () => onMissingLanguageChange(null),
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

    return chips;
  }, [
    searchValue,
    audioLanguages,
    excludeLanguages,
    missingLanguage,
    tagValues,
    langOptions,
    missingLangOptions,
    onSearchChange,
    onAudioLanguagesChange,
    onExcludeLanguagesChange,
    onMissingLanguageChange,
    onTagValuesChange,
  ]);

  const clearAllFilters = useCallback(() => {
    onSearchChange?.("");
    onAudioLanguagesChange?.([]);
    onExcludeLanguagesChange?.([]);
    onMissingLanguageChange?.(null);
    onTagValuesChange?.([]);
  }, [
    onSearchChange,
    onAudioLanguagesChange,
    onExcludeLanguagesChange,
    onMissingLanguageChange,
    onTagValuesChange,
  ]);

  const hasAnyFilterControl =
    onAudioLanguagesChange !== undefined ||
    onExcludeLanguagesChange !== undefined ||
    onMissingLanguageChange !== undefined ||
    onTagValuesChange !== undefined;

  return (
    <Stack gap={0}>
      <Toolbox wrapOnPhone className={styles.band}>
        <Group gap="xs" className={styles.actions}>
          {searchAll && (
            <Toolbox.Button
              disabled={
                hasTask || (dataCount === 0 && pendingSearchCount === 0)
              }
              onClick={searchAll}
              icon={faSearch}
            >
              Search All
            </Toolbox.Button>
          )}
          {arrActions && (
            <>
              {scanAll && (
                <Toolbox.Button
                  disabled={hasTask || dataCount === 0}
                  onClick={scanAll}
                  icon={faHardDrive}
                >
                  Scan All
                </Toolbox.Button>
              )}
              {canMassTranslate && (
                <Toolbox.Button
                  disabled={hasTask || selectedRows.length === 0}
                  onClick={handleMassTranslate}
                  icon={faLanguage}
                >
                  {`Mass Translate (${selectedRows.length})`}
                </Toolbox.Button>
              )}
            </>
          )}
        </Group>
        <Group gap="xs" className={styles.controls}>
          {sourceFilter}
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
              // Mantine inputs default their sections to ignoring the pointer,
              // which would leave the clear button unclickable. TextInput does
              // not apply that default in the Mantine pinned here, so this
              // keeps the button working if it ever does, as on the Logs page.
              rightSectionPointerEvents="all"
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
      </Toolbox>

      {/* Active filter pills */}
      {activeFilterChips.length > 0 && (
        <Box
          px="md"
          py={8}
          style={{
            borderBottom: "1px solid var(--bz-border-divider)",
          }}
        >
          <Group gap={8}>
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
        </Box>
      )}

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
                  placeholder="Select languages to include..."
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
                    placeholder="Select languages to exclude..."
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
            {onMissingLanguageChange !== undefined &&
              missingLangOptions.length > 0 && (
                <Box style={{ flex: "1 1 200px", maxWidth: 280 }}>
                  <Group gap={6} mb={4}>
                    <FontAwesomeIcon
                      icon={faLanguage}
                      size="xs"
                      opacity={0.6}
                    />
                    <Text size="xs" fw={500} c="var(--bz-text-tertiary)">
                      Missing Subtitle Language
                    </Text>
                  </Group>
                  <Select
                    placeholder="Select a language..."
                    data={missingLangOptions}
                    value={missingLanguage ?? null}
                    onChange={onMissingLanguageChange}
                    searchable
                    clearable
                    size="sm"
                    maxDropdownHeight={250}
                  />
                </Box>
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
          </Group>
        </Paper>
      </Collapse>

      <QueryPageTable
        tableStyles={{ emptyText: `No missing ${name} subtitles` }}
        query={query}
        columns={columns}
        dataFilter={dataFilter}
        getRowId={(row) => `${row.origin ?? "arr"}:${row.id}`}
        enableRowSelection={
          canMassTranslate ? (row) => row.original.origin !== "source" : false
        }
        onRowSelectionChanged={handleRowSelectionChanged}
      ></QueryPageTable>
    </Stack>
  );
}

export default WantedView;

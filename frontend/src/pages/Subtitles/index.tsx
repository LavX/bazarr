/* eslint-disable camelcase */
import {
  FunctionComponent,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react";
import { Link, useSearchParams } from "react-router";
import {
  ActionIcon,
  Anchor,
  Badge,
  Button,
  Checkbox,
  Collapse,
  Container,
  Divider,
  Group,
  Loader,
  Menu,
  Pagination,
  Select,
  Stack,
  Switch,
  Table,
  Text,
  TextInput,
  Tooltip,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { showNotification } from "@mantine/notifications";
import {
  faCheck,
  faEye,
  faFilter,
  faMagnifyingGlass,
  faRotate,
  faShieldHalved,
  faTrash,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useQueryClient } from "@tanstack/react-query";
import { usePermissions } from "@/apis/hooks";
import { refreshWhenJobFinishes } from "@/apis/hooks/jobWatch";
import {
  type SubtitleBulkAction,
  subtitleInventoryApi,
  type SubtitleInventoryCapabilities,
  type SubtitleInventoryFilter,
  type SubtitleInventoryItem,
  type SubtitleInventoryOrigin,
  type SubtitleInventoryResponse,
} from "@/apis/raw/subtitleInventory";
import { AiSampleModal } from "./AiSampleModal";
import { ConfirmSubtitleBulkModal } from "./ConfirmSubtitleBulkModal";
import { SubtitlePreviewDrawer } from "./SubtitlePreviewDrawer";

const PAGE_SIZE = 50;

const ORIGIN_LABELS: Record<SubtitleInventoryOrigin, string> = {
  provider_human: "Provider Human",
  third_party_mt: "Third-party MT",
  legacy_subtitlecat: "Legacy SubtitleCat",
  third_party_ai: "Provider AI",
  user_translated: "Bazarr+ Translated",
  user_generated: "WhisperAI",
  uploaded: "Uploaded",
  extracted: "Extracted",
  embedded: "Embedded",
  unattributed: "Unattributed",
};

const ORIGIN_COLORS: Record<SubtitleInventoryOrigin, string> = {
  provider_human: "gray",
  third_party_mt: "orange",
  legacy_subtitlecat: "orange",
  third_party_ai: "violet",
  user_translated: "blue",
  user_generated: "cyan",
  uploaded: "teal",
  extracted: "gray",
  embedded: "gray",
  unattributed: "gray",
};

const MEDIA_KIND_OPTIONS = [
  { value: "episode", label: "Episodes" },
  { value: "movie", label: "Movies" },
  { value: "sports", label: "Sports" },
  { value: "source", label: "Media Sources" },
];

const VARIANT_OPTIONS = [
  { value: "normal", label: "Normal" },
  { value: "hi", label: "HI" },
  { value: "forced", label: "Forced" },
];

const SCAN_STATUS_OPTIONS = [
  { value: "flagged", label: "Flagged / Suspected" },
  { value: "clean", label: "Clean" },
  { value: "unscanned", label: "Not scanned" },
];

const DEFAULT_CAPABILITIES: SubtitleInventoryCapabilities = {
  trash_enabled: false,
  trash_retention_days: 30,
  ai_check_available: false,
  ai_engine_label: null,
  block_provider_mt: true,
};

function mediaLink(item: SubtitleInventoryItem): string | null {
  if (item.media_type === "movie") {
    return `/movies/${item.media_id}`;
  }
  if (item.media_type === "episode" && item.series_id != null) {
    return `/series/${item.series_id}`;
  }
  if (item.media_type === "sports" && item.series_id != null) {
    return `/sports/${item.series_id}`;
  }
  return null;
}

const SubtitlesManagerView: FunctionComponent = () => {
  useDocumentTitle("Subtitles - Bazarr+");
  const { can } = usePermissions();
  const canWrite = can("subtitles.write");
  const canManage = can("library.manage");
  const canSelect = canWrite || canManage;
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();

  const search = searchParams.get("search") ?? "";
  const provider = searchParams.get("provider") ?? "";
  const origin = searchParams.get("origin") ?? "";
  const language = searchParams.get("language") ?? "";
  const mediaType = searchParams.get("media_type") ?? "";
  const format = searchParams.get("format") ?? "";
  const variant = searchParams.get("variant") ?? "";
  const scanStatus = searchParams.get("scan_status") ?? "";
  const includeEmbedded = searchParams.get("include_embedded") === "true";
  const page = Math.max(1, Number(searchParams.get("page") ?? "1") || 1);

  const [filtersOpen, setFiltersOpen] = useState(
    Boolean(language || mediaType || format || variant || scanStatus),
  );
  const [response, setResponse] = useState<SubtitleInventoryResponse | null>(
    null,
  );
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  const [selectAllMatching, setSelectAllMatching] = useState(false);
  const [previewItem, setPreviewItem] = useState<SubtitleInventoryItem | null>(
    null,
  );
  const [pendingBulkAction, setPendingBulkAction] =
    useState<SubtitleBulkAction | null>(null);
  const [singleDeleteTarget, setSingleDeleteTarget] =
    useState<SubtitleInventoryItem | null>(null);
  const [aiModalOpen, setAiModalOpen] = useState(false);

  const activeFilter: SubtitleInventoryFilter = useMemo(
    () => ({
      search: search || undefined,
      provider: provider || undefined,
      origin: origin || undefined,
      language: language || undefined,

      media_type: mediaType || undefined,
      format: format || undefined,
      variant: variant || undefined,

      scan_status: scanStatus || undefined,

      include_embedded: includeEmbedded,
      start: (page - 1) * PAGE_SIZE,
      length: PAGE_SIZE,
    }),
    [
      format,
      includeEmbedded,
      language,
      mediaType,
      origin,
      page,
      provider,
      scanStatus,
      search,
      variant,
    ],
  );

  const updateParams = useCallback(
    (patch: Record<string, string | null>) => {
      const next = new URLSearchParams(searchParams);
      Object.entries(patch).forEach(([k, v]) => {
        if (v === null || v === "") {
          next.delete(k);
        } else {
          next.set(k, v);
        }
      });
      if (!("page" in patch)) {
        next.delete("page");
      }
      setSearchParams(next, { replace: true });
      setSelectedIds(new Set());
      setSelectAllMatching(false);
    },
    [searchParams, setSearchParams],
  );

  const loadInventory = useCallback(async () => {
    setLoading(true);
    try {
      const data = await subtitleInventoryApi.list(activeFilter);
      setResponse(data);
    } catch {
      showNotification({
        color: "red",
        title: "Subtitles",
        message: "Could not load subtitle inventory.",
      });
    } finally {
      setLoading(false);
    }
  }, [activeFilter]);

  useEffect(() => {
    void loadInventory();
  }, [loadInventory]);

  const rows = useMemo(() => response?.data ?? [], [response?.data]);
  const total = response?.total ?? 0;
  const facets = response?.facets;
  const capabilities = response?.capabilities ?? DEFAULT_CAPABILITIES;
  const quickCounts = facets?.quick_counts;

  const selectedItems = useMemo(() => {
    if (singleDeleteTarget) {
      return [singleDeleteTarget];
    }
    return rows.filter((r) => selectedIds.has(r.id));
  }, [rows, selectedIds, singleDeleteTarget]);

  const effectiveSelectedCount = selectAllMatching ? total : selectedIds.size;

  const toggleRow = (id: number) => {
    setSelectAllMatching(false);
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  };

  const allOnPageSelected =
    rows.length > 0 && rows.every((r) => selectedIds.has(r.id));

  const togglePageSelection = () => {
    setSelectAllMatching(false);
    if (allOnPageSelected) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(rows.map((r) => r.id)));
    }
  };

  const handleRebuild = async () => {
    setBusy(true);
    try {
      const res = await subtitleInventoryApi.rebuild();
      showNotification({
        title: "Subtitle index rebuilt",
        message: `Indexed ${res.rebuilt} live subtitles.`,
      });
      await loadInventory();
    } catch {
      showNotification({
        color: "red",
        title: "Rebuild failed",
        message: "Could not rebuild subtitle inventory.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmBulk = async (options: {
    alsoBlockProviderMt: boolean;
  }) => {
    if (!pendingBulkAction) return;
    setBusy(true);
    try {
      const targetPayload = singleDeleteTarget
        ? { ids: [singleDeleteTarget.id] }
        : selectAllMatching
          ? { filter: activeFilter }
          : { ids: Array.from(selectedIds) };
      const res = await subtitleInventoryApi.bulk({
        action: pendingBulkAction,
        ...targetPayload,

        also_block_provider_mt: options.alsoBlockProviderMt,
      });
      showNotification({
        title: "Bulk action queued",
        message: "Progress is tracked in the Jobs queue.",
      });
      setPendingBulkAction(null);
      setSingleDeleteTarget(null);
      setSelectedIds(new Set());
      setSelectAllMatching(false);
      void refreshWhenJobFinishes(
        queryClient,
        res.job_id ?? null,
        loadInventory,
      );
    } catch {
      showNotification({
        color: "red",
        title: "Bulk action failed",
        message: "Could not queue the requested subtitle action.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleTrustBulk = async (trusted: boolean) => {
    setBusy(true);
    try {
      const targetPayload = selectAllMatching
        ? { filter: activeFilter }
        : { ids: Array.from(selectedIds) };
      if (trusted) {
        await subtitleInventoryApi.trust(targetPayload);
      } else {
        await subtitleInventoryApi.untrust(targetPayload);
      }
      showNotification({
        title: trusted ? "Subtitles trusted" : "Trust removed",
        message: "Updated trust markers.",
      });
      setSelectedIds(new Set());
      setSelectAllMatching(false);
      await loadInventory();
    } catch {
      showNotification({
        color: "red",
        title: "Trust update failed",
        message: "Could not update subtitle trust state.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleSingleTrust = async (item: SubtitleInventoryItem) => {
    setBusy(true);
    try {
      if (item.trusted) {
        await subtitleInventoryApi.untrust({ ids: [item.id] });
      } else {
        await subtitleInventoryApi.trust({ ids: [item.id] });
      }
      setPreviewItem((prev) =>
        prev && prev.id === item.id
          ? { ...prev, trusted: !item.trusted }
          : prev,
      );
      await loadInventory();
    } finally {
      setBusy(false);
    }
  };

  const handleScan = async (mode: "heuristic" | "ai_sample") => {
    setBusy(true);
    try {
      const targetPayload =
        effectiveSelectedCount > 0 && !selectAllMatching
          ? { ids: Array.from(selectedIds) }
          : { filter: activeFilter };
      const res = await subtitleInventoryApi.scan({ mode, ...targetPayload });
      showNotification({
        title:
          mode === "ai_sample"
            ? "AI quality check queued"
            : "Heuristic MT scan queued",
        message: "Results will appear once the scan job finishes.",
      });
      setAiModalOpen(false);
      void refreshWhenJobFinishes(
        queryClient,
        res.job_id ?? null,
        loadInventory,
      );
    } catch {
      showNotification({
        color: "red",
        title: "Scan failed",
        message: "Could not queue the MT scan job.",
      });
    } finally {
      setBusy(false);
    }
  };

  const providerOptions = useMemo(
    () =>
      Object.entries(facets?.providers ?? {})
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([key, cnt]) => ({ value: key, label: `${key} (${cnt})` })),
    [facets?.providers],
  );

  const languageOptions = useMemo(
    () =>
      Object.entries(facets?.languages ?? {})
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([key, cnt]) => ({
          value: key,
          label: `${key.toUpperCase()} (${cnt})`,
        })),
    [facets?.languages],
  );

  const formatOptions = useMemo(
    () =>
      Object.entries(facets?.formats ?? {})
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([key, cnt]) => ({
          value: key,
          label: `${key.toUpperCase()} (${cnt})`,
        })),
    [facets?.formats],
  );

  const originOptions = useMemo(
    () =>
      (Object.keys(ORIGIN_LABELS) as SubtitleInventoryOrigin[]).map((key) => ({
        value: key,
        label: ORIGIN_LABELS[key],
      })),
    [],
  );

  const isQuickAll = !provider && !origin && !scanStatus;
  const isQuickSubtitleCat =
    provider.toLowerCase() === "subtitlecat" && !origin;
  const isQuickThirdPartyMt =
    origin === "third_party_mt,legacy_subtitlecat" ||
    origin === "third_party_mt";
  const isQuickUnattributed = origin === "unattributed";
  const isQuickUserTranslated = origin === "user_translated";
  const isQuickScanFlagged = scanStatus === "flagged";

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <Container fluid px="md" py="sm">
      <Stack gap="sm">
        <Group justify="space-between" align="center" wrap="wrap">
          <Text fw={600} size="lg">
            Subtitles
          </Text>
          <Group gap="xs">
            <Switch
              size="xs"
              label="Include embedded tracks"
              checked={includeEmbedded}
              onChange={(event) =>
                updateParams({
                  include_embedded: event.currentTarget.checked ? "true" : null,
                })
              }
            />
            <Button
              size="compact-xs"
              variant="default"
              leftSection={<FontAwesomeIcon icon={faFilter} />}
              onClick={() => setFiltersOpen((v) => !v)}
            >
              Filters
            </Button>
            {canManage && (
              <Button
                size="compact-xs"
                variant="default"
                loading={busy}
                leftSection={<FontAwesomeIcon icon={faRotate} />}
                onClick={() => void handleRebuild()}
              >
                Rebuild Index
              </Button>
            )}
          </Group>
        </Group>

        {/* Quick filter chips */}
        <Group gap="xs" wrap="wrap">
          <Button
            size="compact-xs"
            variant={isQuickAll ? "filled" : "light"}
            color={isQuickAll ? "blue" : "gray"}
            onClick={() =>
              updateParams({ provider: null, origin: null, scan_status: null })
            }
          >
            All ({quickCounts?.all ?? total})
          </Button>
          <Button
            size="compact-xs"
            variant={isQuickSubtitleCat ? "filled" : "light"}
            color={isQuickSubtitleCat ? "orange" : "gray"}
            onClick={() =>
              updateParams({
                provider: "subtitlecat",
                origin: null,
                scan_status: null,
              })
            }
          >
            SubtitleCat ({quickCounts?.subtitlecat ?? 0})
          </Button>
          <Button
            size="compact-xs"
            variant={isQuickThirdPartyMt ? "filled" : "light"}
            color={isQuickThirdPartyMt ? "orange" : "gray"}
            onClick={() =>
              updateParams({
                provider: null,
                origin: "third_party_mt,legacy_subtitlecat",
                scan_status: null,
              })
            }
          >
            Third-party MT ({quickCounts?.third_party_mt ?? 0})
          </Button>
          <Button
            size="compact-xs"
            variant={isQuickUnattributed ? "filled" : "light"}
            color={isQuickUnattributed ? "blue" : "gray"}
            onClick={() =>
              updateParams({
                provider: null,
                origin: "unattributed",
                scan_status: null,
              })
            }
          >
            Unattributed ({quickCounts?.unattributed ?? 0})
          </Button>
          <Button
            size="compact-xs"
            variant={isQuickUserTranslated ? "filled" : "light"}
            color={isQuickUserTranslated ? "blue" : "gray"}
            onClick={() =>
              updateParams({
                provider: null,
                origin: "user_translated",
                scan_status: null,
              })
            }
          >
            Bazarr+ Translated ({quickCounts?.user_translated ?? 0})
          </Button>
          <Button
            size="compact-xs"
            variant={isQuickScanFlagged ? "filled" : "light"}
            color={isQuickScanFlagged ? "orange" : "gray"}
            onClick={() =>
              updateParams({
                provider: null,
                origin: null,
                scan_status: "flagged",
              })
            }
          >
            Scan Flagged ({quickCounts?.scan_flagged ?? 0})
          </Button>
        </Group>

        {/* Search + collapsible filter toolbar */}
        <Group gap="xs" align="flex-end" wrap="wrap">
          <TextInput
            size="xs"
            w={280}
            aria-label="Search subtitles"
            placeholder="Search title, episode, filename, or path"
            leftSection={<FontAwesomeIcon icon={faMagnifyingGlass} />}
            value={search}
            onChange={(event) =>
              updateParams({ search: event.currentTarget.value })
            }
          />
          <Select
            size="xs"
            w={165}
            clearable
            searchable
            aria-label="Provider filter"
            placeholder="Provider"
            value={provider || null}
            onChange={(v) => updateParams({ provider: v })}
            data={providerOptions}
          />
          <Select
            size="xs"
            w={180}
            clearable
            aria-label="Origin filter"
            placeholder="Origin"
            value={origin.includes(",") ? null : origin || null}
            onChange={(v) => updateParams({ origin: v })}
            data={originOptions}
          />
        </Group>

        <Collapse expanded={filtersOpen}>
          <Group gap="xs" align="flex-end" wrap="wrap" pt={4}>
            <Select
              size="xs"
              w={140}
              clearable
              searchable
              aria-label="Language filter"
              placeholder="Language"
              value={language || null}
              onChange={(v) => updateParams({ language: v })}
              data={languageOptions}
            />
            <Select
              size="xs"
              w={150}
              clearable
              aria-label="Media kind filter"
              placeholder="Media kind"
              value={mediaType || null}
              onChange={(v) => updateParams({ media_type: v })}
              data={MEDIA_KIND_OPTIONS}
            />
            <Select
              size="xs"
              w={130}
              clearable
              aria-label="Format filter"
              placeholder="Format"
              value={format || null}
              onChange={(v) => updateParams({ format: v })}
              data={formatOptions}
            />
            <Select
              size="xs"
              w={130}
              clearable
              aria-label="Variant filter"
              placeholder="Variant"
              value={variant || null}
              onChange={(v) => updateParams({ variant: v })}
              data={VARIANT_OPTIONS}
            />
            <Select
              size="xs"
              w={165}
              clearable
              aria-label="Scan status filter"
              placeholder="Scan status"
              value={scanStatus || null}
              onChange={(v) => updateParams({ scan_status: v })}
              data={SCAN_STATUS_OPTIONS}
            />
          </Group>
        </Collapse>

        {/* Cross-page selection banner & bulk toolbar */}
        {allOnPageSelected && total > rows.length && !selectAllMatching && (
          <Group gap="xs">
            <Text size="xs" c="dimmed">
              All {rows.length} subtitles on this page are selected.
            </Text>
            <Button
              size="compact-xs"
              variant="subtle"
              onClick={() => setSelectAllMatching(true)}
            >
              Select all {total} matching rows
            </Button>
          </Group>
        )}

        {canSelect && effectiveSelectedCount > 0 && (
          <Group gap="xs" wrap="wrap">
            <Text size="xs" fw={600}>
              {effectiveSelectedCount} selected
            </Text>
            {canManage && (
              <>
                <Button
                  size="compact-xs"
                  color="red"
                  variant="light"
                  leftSection={<FontAwesomeIcon icon={faTrash} />}
                  onClick={() => {
                    setSingleDeleteTarget(null);
                    setPendingBulkAction("delete");
                  }}
                >
                  Delete
                </Button>
                <Button
                  size="compact-xs"
                  color="red"
                  variant="light"
                  onClick={() => {
                    setSingleDeleteTarget(null);
                    setPendingBulkAction("delete_exclude");
                  }}
                >
                  Delete &amp; Exclude
                </Button>
                <Button
                  size="compact-xs"
                  color="red"
                  variant="filled"
                  onClick={() => {
                    setSingleDeleteTarget(null);
                    setPendingBulkAction("delete_exclude_research");
                  }}
                >
                  Delete, Exclude &amp; Re-search
                </Button>
                <Menu position="bottom-start">
                  <Menu.Target>
                    <Button
                      size="compact-xs"
                      variant="default"
                      leftSection={<FontAwesomeIcon icon={faShieldHalved} />}
                    >
                      Run MT Scan
                    </Button>
                  </Menu.Target>
                  <Menu.Dropdown>
                    <Menu.Item onClick={() => void handleScan("heuristic")}>
                      Fast Watermark &amp; Heuristic Scan
                    </Menu.Item>
                    <Menu.Item onClick={() => setAiModalOpen(true)}>
                      AI Quality Check (20-line sample)
                    </Menu.Item>
                  </Menu.Dropdown>
                </Menu>
              </>
            )}
            {canWrite && (
              <>
                <Button
                  size="compact-xs"
                  variant="light"
                  color="teal"
                  leftSection={<FontAwesomeIcon icon={faCheck} />}
                  onClick={() => void handleTrustBulk(true)}
                >
                  Trust
                </Button>
                <Button
                  size="compact-xs"
                  variant="subtle"
                  color="gray"
                  onClick={() => void handleTrustBulk(false)}
                >
                  Remove Trust
                </Button>
              </>
            )}
          </Group>
        )}

        <Divider />

        {/* Flat raw table */}
        {loading && !response ? (
          <Group justify="center" py="xl">
            <Loader size="sm" />
          </Group>
        ) : rows.length === 0 ? (
          <Text size="sm" c="dimmed" py="lg">
            No subtitles match the current filters.
          </Text>
        ) : (
          <Table.ScrollContainer minWidth={820}>
            <Table striped highlightOnHover verticalSpacing="xs" fz="xs">
              <Table.Thead>
                <Table.Tr>
                  {canSelect && (
                    <Table.Th w={32}>
                      <Checkbox
                        aria-label="Select all on page"
                        checked={allOnPageSelected}
                        indeterminate={
                          selectedIds.size > 0 && !allOnPageSelected
                        }
                        onChange={togglePageSelection}
                      />
                    </Table.Th>
                  )}
                  <Table.Th>Media</Table.Th>
                  <Table.Th>File</Table.Th>
                  <Table.Th>Language</Table.Th>
                  <Table.Th>Origin</Table.Th>
                  <Table.Th>Provider</Table.Th>
                  <Table.Th>Format</Table.Th>
                  <Table.Th>Scan</Table.Th>
                  <Table.Th w={90}>Actions</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {rows.map((item) => {
                  const target = mediaLink(item);
                  return (
                    <Table.Tr key={item.id}>
                      {canSelect && (
                        <Table.Td>
                          <Checkbox
                            aria-label={`Select ${item.filename}`}
                            checked={
                              selectAllMatching || selectedIds.has(item.id)
                            }
                            onChange={() => toggleRow(item.id)}
                          />
                        </Table.Td>
                      )}
                      <Table.Td>
                        <Stack gap={0}>
                          {target ? (
                            <Anchor
                              component={Link}
                              to={target}
                              size="xs"
                              fw={500}
                            >
                              {item.media_title}
                            </Anchor>
                          ) : (
                            <Text size="xs" fw={500}>
                              {item.media_title}
                            </Text>
                          )}
                          {item.secondary_title && (
                            <Text size="xs" c="dimmed">
                              {item.secondary_title}
                            </Text>
                          )}
                        </Stack>
                      </Table.Td>
                      <Table.Td>
                        <Text
                          size="xs"
                          style={{ maxWidth: 260 }}
                          truncate="end"
                          title={item.subtitles_path}
                        >
                          {item.filename}
                        </Text>
                      </Table.Td>
                      <Table.Td>
                        <Badge size="xs" variant="light">
                          {item.language_raw.toUpperCase()}
                        </Badge>
                      </Table.Td>
                      <Table.Td>
                        <Group gap={4} wrap="nowrap">
                          <Badge
                            size="xs"
                            variant="light"
                            color={ORIGIN_COLORS[item.origin] ?? "gray"}
                          >
                            {ORIGIN_LABELS[item.origin] ?? item.origin}
                          </Badge>
                          {item.trusted && (
                            <Badge size="xs" variant="outline" color="teal">
                              Trusted
                            </Badge>
                          )}
                        </Group>
                      </Table.Td>
                      <Table.Td>
                        <Text size="xs">{item.provider ?? "-"}</Text>
                      </Table.Td>
                      <Table.Td>
                        <Text size="xs">
                          {item.format ? item.format.toUpperCase() : "-"}
                        </Text>
                      </Table.Td>
                      <Table.Td>
                        {item.scan ? (
                          <Badge
                            size="xs"
                            variant="light"
                            color={
                              item.scan.verdict === "flagged"
                                ? "orange"
                                : item.scan.verdict === "suspected"
                                  ? "yellow"
                                  : item.scan.verdict === "clean"
                                    ? "teal"
                                    : "red"
                            }
                          >
                            {item.scan.verdict}
                          </Badge>
                        ) : (
                          <Text size="xs" c="dimmed">
                            -
                          </Text>
                        )}
                      </Table.Td>
                      <Table.Td>
                        <Group gap={4} wrap="nowrap">
                          <Tooltip label="Preview">
                            <ActionIcon
                              size="sm"
                              variant="subtle"
                              aria-label={`Preview ${item.filename}`}
                              onClick={() => setPreviewItem(item)}
                            >
                              <FontAwesomeIcon icon={faEye} />
                            </ActionIcon>
                          </Tooltip>
                          {canManage && (
                            <Tooltip
                              label={
                                item.is_embedded
                                  ? "Embedded tracks cannot be deleted directly"
                                  : "Delete"
                              }
                            >
                              <ActionIcon
                                size="sm"
                                variant="subtle"
                                color="red"
                                disabled={item.is_embedded}
                                aria-label={`Delete ${item.filename}`}
                                onClick={() => {
                                  setSingleDeleteTarget(item);
                                  setPendingBulkAction("delete");
                                }}
                              >
                                <FontAwesomeIcon icon={faTrash} />
                              </ActionIcon>
                            </Tooltip>
                          )}
                        </Group>
                      </Table.Td>
                    </Table.Tr>
                  );
                })}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}

        {totalPages > 1 && (
          <Group justify="flex-end">
            <Pagination
              size="sm"
              total={totalPages}
              value={page}
              onChange={(p) => updateParams({ page: String(p) })}
            />
          </Group>
        )}
      </Stack>

      <SubtitlePreviewDrawer
        item={previewItem}
        onClose={() => setPreviewItem(null)}
        onToggleTrust={(item) => void handleSingleTrust(item)}
        onDelete={(item, exclude) => {
          setSingleDeleteTarget(item);
          setPendingBulkAction(exclude ? "delete_exclude" : "delete");
        }}
        canWrite={canWrite}
        canManage={canManage}
      />

      <ConfirmSubtitleBulkModal
        opened={pendingBulkAction !== null}
        onClose={() => {
          setPendingBulkAction(null);
          setSingleDeleteTarget(null);
        }}
        action={pendingBulkAction}
        selectedItems={selectedItems}
        selectAllMatching={!singleDeleteTarget && selectAllMatching}
        totalMatching={total}
        capabilities={capabilities}
        loading={busy}
        onConfirm={(opts) => void handleConfirmBulk(opts)}
      />

      <AiSampleModal
        opened={aiModalOpen}
        onClose={() => setAiModalOpen(false)}
        selectedCount={effectiveSelectedCount}
        capabilities={capabilities}
        loading={busy}
        onConfirm={() => void handleScan("ai_sample")}
      />
    </Container>
  );
};

export default SubtitlesManagerView;

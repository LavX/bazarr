import { FunctionComponent, useCallback, useMemo, useState } from "react";
import { Link } from "react-router";
import {
  ActionIcon,
  Anchor,
  Checkbox,
  Container,
  Group,
  Menu,
  Progress,
  Tooltip,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { faBookmark as farBookmark } from "@fortawesome/free-regular-svg-icons";
import {
  faArrowUp,
  faBookmark,
  faCircleDown,
  faEllipsisVertical,
  faFileExport,
  faHardDrive,
  faLanguage,
  faLayerGroup,
  faMagnifyingGlass,
  faPlay,
  faSpellCheck,
  faStop,
  faSync,
  faToolbox,
  faWrench,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { ColumnDef } from "@tanstack/react-table";
import {
  usePermissions,
  useSeriesModification,
  useSystemSettings,
} from "@/apis/hooks";
import { useSeriesLibrary } from "@/apis/hooks/library";
import { useAppTitle } from "@/apis/hooks/site";
import { useUpgradableItems } from "@/apis/hooks/subtitles";
import {
  getLibraryOwnerKey,
  getLibraryRowKey,
  libraryItemPath,
  LibraryRow,
} from "@/apis/raw/library";
import { BatchAction, BatchItem } from "@/apis/raw/subtitles";
import { Toolbox } from "@/components";
import { AudioList, ScorePill } from "@/components/bazarr";
import LanguageProfileName from "@/components/bazarr/LanguageProfile";
import SourceBadge from "@/components/bazarr/SourceBadge";
import { BatchModConfirmModal } from "@/components/forms/BatchModConfirmForm";
import { ItemEditModal } from "@/components/forms/ItemEditForm";
import { MassCombineModal } from "@/components/forms/MassCombineForm";
import { MassSyncModal } from "@/components/forms/MassSyncForm";
import {
  MassTranslateModal,
  WantedItem,
} from "@/components/forms/MassTranslateForm";
import ResponsiveMenu from "@/components/ResponsiveMenu";
import { SUBTITLE_TOOL_ACTIONS } from "@/constants/batch";
import { useModals } from "@/modules/modals";
import ItemView, {
  ScoreFilter,
  SeriesAiringStatus,
  SeriesStatusFilter,
  SubtitlesFilter,
  SubtitlesStatus,
} from "@/pages/views/ItemView";
import {
  LibrarySourceRowActions,
  LibrarySourceSelectionActions,
} from "@/pages/views/LibrarySourceActions";
import MediaSourcesBar from "@/pages/views/MediaSourcesBar";
import { useLibraryProfileEdit } from "@/pages/views/useLibraryProfileEdit";

function upgradableKey(upstreamId: number, arrInstanceId?: number | null) {
  return `${upstreamId}:${arrInstanceId ?? ""}`;
}

const SeriesView: FunctionComponent = () => {
  const { can } = usePermissions();
  const canManage = can("library.manage");
  const canTranslate = can("subtitles.translate");
  const mutation = useSeriesModification();
  const modals = useModals();

  const [search, setSearch] = useState("");
  const [audioLanguages, setAudioLanguages] = useState<string[]>([]);
  const [excludeLanguages, setExcludeLanguages] = useState<string[]>([]);
  const [subtitlesFilter, setSubtitlesFilter] =
    useState<SubtitlesFilter>("any");
  const [seriesStatusFilter, setSeriesStatusFilter] =
    useState<SeriesStatusFilter>("all");
  const [scoreFilter, setScoreFilter] = useState<ScoreFilter>("any");
  const [tagFilter, setTagFilter] = useState<string[]>([]);

  // The acceptance threshold that labels the "below threshold" score group and
  // drives it; undefined until settings load. Series use the episode minimum.
  const { data: settings } = useSystemSettings();
  const scoreThreshold = settings?.general.minimum_score;

  const scoreValue = useCallback(
    (series: LibraryRow<Item.Series>) => series.lowest_subtitle_score ?? null,
    [],
  );

  const subtitlesStatus = useCallback(
    (series: LibraryRow<Item.Series>): SubtitlesStatus => {
      if (series.episodeFileCount === 0) return "untracked";
      // Source episodes can have their own profiles when the group has none.
      if (series.origin === "source" && series.episodeMissingCount > 0)
        return "missing";
      if (series.profileId == null) return "untracked";
      return series.episodeMissingCount === 0 ? "complete" : "missing";
    },
    [],
  );

  const seriesAiringStatus = useCallback(
    (series: LibraryRow<Item.Series>): SeriesAiringStatus => {
      if (series.origin === "source" || typeof series.ended !== "boolean") {
        return "unknown";
      }
      return series.ended ? "ended" : "continuing";
    },
    [],
  );

  // Ask the backend for the lowest-score aggregate only while the score filter
  // is active, mirroring how the list already fetches all rows for filtering.
  const {
    query,
    labels,
    arrNames,
    defaultArr,
    hasSources,
    showBadge,
    showAttention,
    ownerFilter,
    canUseSourceLibrary,
    needsAttention,
    onNeedsAttentionChange,
    clearSourceFilters,
  } = useSeriesLibrary(scoreFilter !== "any");
  const { data: upgradableData } = useUpgradableItems();
  const upgradableSeriesKeys = useMemo(
    () =>
      new Set(
        upgradableData?.seriesKeys?.map((item) =>
          upgradableKey(item.sonarrSeriesId, item.arr_instance_id),
        ) ??
          upgradableData?.series.map((id) => upgradableKey(id)) ??
          [],
      ),
    [upgradableData?.seriesKeys, upgradableData?.series],
  );

  const [selections, setSelections] = useState<LibraryRow<Item.Series>[]>([]);
  const { profileToolbar } = useLibraryProfileEdit(
    "series",
    selections,
    mutation.mutateAsync,
  );

  const columns = useMemo<ColumnDef<LibraryRow<Item.Series>>[]>(
    () => [
      ...(canManage
        ? [
            {
              id: "selection",
              header: ({ table }) => (
                <Checkbox
                  aria-label="Select all"
                  id="series-select-all"
                  indeterminate={table.getIsSomeRowsSelected()}
                  checked={table.getIsAllRowsSelected()}
                  onChange={table.getToggleAllRowsSelectedHandler()}
                />
              ),
              cell: ({ row }) => (
                <Checkbox
                  aria-label={`Select ${row.original.title}`}
                  id={`series-select-${row.index}`}
                  checked={row.getIsSelected()}
                  onChange={row.getToggleSelectedHandler()}
                />
              ),
            } as ColumnDef<LibraryRow<Item.Series>>,
          ]
        : []),
      {
        id: "status",
        cell: ({ row: { original } }) =>
          original.origin === "source" ? null : (
            <Group gap="xs" wrap="nowrap">
              <Tooltip
                label={
                  original.monitored
                    ? "Monitored in Sonarr"
                    : "Unmonitored in Sonarr"
                }
              >
                <FontAwesomeIcon
                  icon={original.monitored ? faBookmark : farBookmark}
                />
              </Tooltip>

              <Tooltip label={original.ended ? "Ended" : "Continuing"}>
                <FontAwesomeIcon icon={original.ended ? faStop : faPlay} />
              </Tooltip>
            </Group>
          ),
      },
      {
        id: "upgradable",
        cell: ({ row: { original } }) =>
          original.origin !== "source" &&
          upgradableSeriesKeys.has(
            upgradableKey(original.sonarrSeriesId, original.arr_instance_id),
          ) ? (
            <Tooltip label="Low match score, upgrading may find a better subtitle">
              <FontAwesomeIcon
                icon={faCircleDown}
                color="var(--bz-text-tertiary)"
                size="sm"
              />
            </Tooltip>
          ) : null,
      },
      {
        header: "Name",
        accessorKey: "title",
        cell: ({ row: { original } }) => {
          const target = libraryItemPath("series", original);
          return (
            <Anchor className="table-primary" component={Link} to={target}>
              {original.title}
            </Anchor>
          );
        },
      },
      ...(showBadge
        ? [
            {
              id: "instance",
              header: hasSources ? "Source" : "Instance",
              cell: ({ row: { original } }) => (
                <SourceBadge
                  row={original}
                  labels={labels}
                  arrNames={arrNames}
                  defaultArr={defaultArr}
                />
              ),
            } as ColumnDef<LibraryRow<Item.Series>>,
          ]
        : []),
      {
        header: "Audio",
        accessorKey: "audio_language",
        cell: ({
          row: {
            original: { audio_language: audioLanguage },
          },
        }) => {
          return <AudioList audios={audioLanguage}></AudioList>;
        },
      },
      {
        header: "Languages Profile",
        accessorKey: "profileId",
        cell: ({ row: { original } }) => {
          return (
            <LanguageProfileName
              index={original.profileId}
              empty=""
            ></LanguageProfileName>
          );
        },
      },
      {
        header: "Episodes",
        accessorKey: "episodeFileCount",
        cell: (row) => {
          const { episodeFileCount, episodeMissingCount, profileId, title } =
            row.row.original;

          const label = `${episodeFileCount - episodeMissingCount}/${episodeFileCount}`;
          return (
            <Progress.Root
              key={title}
              size="xl"
              radius="xl"
              style={{ minWidth: 80, background: "var(--bz-hover-bg)" }}
            >
              <Tooltip label={label} withArrow>
                <Progress.Section
                  value={
                    episodeFileCount === 0 || !profileId
                      ? 0
                      : (1.0 - episodeMissingCount / episodeFileCount) * 100.0
                  }
                  aria-label={`${title}: ${label} episodes have subtitles`}
                  color={episodeMissingCount === 0 ? "brand" : "yellow"}
                  style={{ borderRadius: "var(--bz-radius-xl)" }}
                >
                  <Progress.Label
                    style={{ fontSize: "0.75rem", fontWeight: 600 }}
                  >
                    {label}
                  </Progress.Label>
                </Progress.Section>
              </Tooltip>
              {episodeMissingCount === episodeFileCount && (
                <Progress.Label
                  styles={{
                    label: {
                      position: "absolute",
                      top: "50%",
                      left: "50%",
                      transform: "translate(-50%, -50%)",
                      fontSize: "0.75rem",
                      fontWeight: 600,
                    },
                  }}
                >
                  {label}
                </Progress.Label>
              )}
            </Progress.Root>
          );
        },
      },
      // Lowest current-subtitle score, shown only while the score filter is
      // narrowing the list. A dim dash marks a series with no known score.
      ...(scoreFilter !== "any"
        ? [
            {
              id: "lowestScore",
              header: "Lowest score",
              cell: ({
                row: {
                  original: { lowest_subtitle_score: lowestScore },
                },
              }) => <ScorePill score={lowestScore} />,
            } as ColumnDef<LibraryRow<Item.Series>>,
          ]
        : []),
      ...(canManage
        ? [
            {
              id: "actions",
              cell: ({ row: { original } }) => {
                if (original.origin === "source")
                  return (
                    <LibrarySourceRowActions
                      kind="series"
                      row={original}
                      canUseLibrary={canUseSourceLibrary}
                    />
                  );
                const batchItem: BatchItem = {
                  type: "series",
                  sonarrSeriesId: original.sonarrSeriesId,
                  arr_instance_id: original.arr_instance_id ?? undefined,
                };
                const wantedItem: WantedItem = {
                  type: "series",
                  sonarrSeriesId: original.sonarrSeriesId,
                  title: original.title,
                  arrInstanceId: original.arr_instance_id ?? undefined,
                };
                return (
                  <ResponsiveMenu
                    shadow="md"
                    width={220}
                    position="bottom-end"
                    sheetTitle={original.title}
                  >
                    <Menu.Target>
                      <Tooltip label="Actions">
                        <ActionIcon
                          aria-label="Actions"
                          variant="subtle"
                          size="sm"
                        >
                          <FontAwesomeIcon icon={faEllipsisVertical} />
                        </ActionIcon>
                      </Tooltip>
                    </Menu.Target>
                    <ResponsiveMenu.Dropdown>
                      <Menu.Item
                        leftSection={
                          <FontAwesomeIcon icon={faWrench} size="sm" />
                        }
                        onClick={() =>
                          modals.openContextModal(
                            ItemEditModal,
                            { mutation, item: original },
                            { title: original.title },
                          )
                        }
                      >
                        Edit
                      </Menu.Item>
                      <Menu.Divider />
                      <Menu.Item
                        leftSection={
                          <FontAwesomeIcon icon={faSync} size="sm" />
                        }
                        onClick={() =>
                          modals.openContextModal(MassSyncModal, {
                            items: [batchItem],
                          })
                        }
                      >
                        Sync Subtitles
                      </Menu.Item>
                      {canTranslate && (
                        <Menu.Item
                          leftSection={
                            <FontAwesomeIcon icon={faLanguage} size="sm" />
                          }
                          onClick={() =>
                            modals.openContextModal(MassTranslateModal, {
                              items: [wantedItem],
                            })
                          }
                        >
                          Translate
                        </Menu.Item>
                      )}
                      <Menu.Item
                        leftSection={
                          <FontAwesomeIcon icon={faLayerGroup} size="sm" />
                        }
                        onClick={() =>
                          modals.openContextModal(MassCombineModal, {
                            items: [wantedItem],
                          })
                        }
                      >
                        Combine Subtitles
                      </Menu.Item>
                      <Menu.Divider />
                      <Menu.Label>Subtitle Tools</Menu.Label>
                      {SUBTITLE_TOOL_ACTIONS.map(([action, label]) => (
                        <Menu.Item
                          key={action}
                          onClick={() =>
                            modals.openContextModal(BatchModConfirmModal, {
                              items: [batchItem],
                              action,
                            })
                          }
                        >
                          {label}
                        </Menu.Item>
                      ))}
                      <Menu.Divider />
                      <Menu.Item
                        leftSection={
                          <FontAwesomeIcon icon={faHardDrive} size="sm" />
                        }
                        onClick={() =>
                          modals.openContextModal(BatchModConfirmModal, {
                            items: [batchItem],
                            action: "scan-disk" as BatchAction,
                          })
                        }
                      >
                        Scan Disk
                      </Menu.Item>
                      <Menu.Item
                        leftSection={
                          <FontAwesomeIcon icon={faFileExport} size="sm" />
                        }
                        onClick={() =>
                          modals.openContextModal(BatchModConfirmModal, {
                            items: [batchItem],
                            action: "extract" as BatchAction,
                          })
                        }
                      >
                        Extract Embedded Tracks
                      </Menu.Item>
                      <Menu.Item
                        leftSection={
                          <FontAwesomeIcon icon={faSpellCheck} size="sm" />
                        }
                        onClick={() =>
                          modals.openContextModal(BatchModConfirmModal, {
                            items: [batchItem],
                            action: "ocr" as BatchAction,
                          })
                        }
                      >
                        OCR Image Subtitles
                      </Menu.Item>
                      <Menu.Item
                        leftSection={
                          <FontAwesomeIcon icon={faMagnifyingGlass} size="sm" />
                        }
                        onClick={() =>
                          modals.openContextModal(BatchModConfirmModal, {
                            items: [batchItem],
                            action: "search-missing" as BatchAction,
                          })
                        }
                      >
                        Search Missing
                      </Menu.Item>
                      <Menu.Item
                        leftSection={
                          <FontAwesomeIcon icon={faArrowUp} size="sm" />
                        }
                        onClick={() =>
                          modals.openContextModal(BatchModConfirmModal, {
                            items: [batchItem],
                            action: "upgrade" as BatchAction,
                          })
                        }
                      >
                        Upgrade
                      </Menu.Item>
                    </ResponsiveMenu.Dropdown>
                  </ResponsiveMenu>
                );
              },
            } as ColumnDef<LibraryRow<Item.Series>>,
          ]
        : []),
    ],
    [
      canManage,
      canTranslate,
      mutation,
      modals,
      upgradableSeriesKeys,
      showBadge,
      canUseSourceLibrary,
      hasSources,
      labels,
      arrNames,
      defaultArr,
      scoreFilter,
    ],
  );

  const selectionToolbar = useMemo(() => {
    if (selections.length === 0) return undefined;
    const sourceRows = selections.filter((item) => item.origin === "source");
    const arrRows = selections.filter((item) => item.origin !== "source");

    const toBatchItems = (): BatchItem[] =>
      arrRows.map((s) => ({
        type: "series" as const,
        sonarrSeriesId: s.sonarrSeriesId,
        arr_instance_id: s.arr_instance_id ?? undefined,
      }));

    if (sourceRows.length > 0)
      return (
        <LibrarySourceSelectionActions
          kind="series"
          rows={sourceRows}
          arrItems={toBatchItems()}
          canUseLibrary={canUseSourceLibrary}
        />
      );

    const toWantedItems = (): WantedItem[] =>
      arrRows.map((s) => ({
        type: "series" as const,
        sonarrSeriesId: s.sonarrSeriesId,
        title: s.title,
        arrInstanceId: s.arr_instance_id ?? undefined,
      }));

    return (
      <Group gap="xs">
        <Toolbox.Button
          icon={faSync}
          onClick={() =>
            modals.openContextModal(MassSyncModal, { items: toBatchItems() })
          }
        >
          Sync Subtitles
        </Toolbox.Button>

        <Menu shadow="md" width={220}>
          <Menu.Target>
            <div>
              <Toolbox.Button icon={faToolbox}>Subtitle Tools</Toolbox.Button>
            </div>
          </Menu.Target>
          <Menu.Dropdown>
            {SUBTITLE_TOOL_ACTIONS.map(([action, label]) => (
              <Menu.Item
                key={action}
                onClick={() =>
                  modals.openContextModal(BatchModConfirmModal, {
                    items: toBatchItems(),
                    action,
                  })
                }
              >
                {label}
              </Menu.Item>
            ))}
          </Menu.Dropdown>
        </Menu>

        {canTranslate && (
          <Toolbox.Button
            icon={faLanguage}
            onClick={() =>
              modals.openContextModal(MassTranslateModal, {
                items: toWantedItems(),
              })
            }
          >
            Translate
          </Toolbox.Button>
        )}

        <Toolbox.Button
          icon={faLayerGroup}
          onClick={() =>
            modals.openContextModal(MassCombineModal, {
              items: toWantedItems(),
            })
          }
        >
          Combine
        </Toolbox.Button>

        <Menu shadow="md" width={220}>
          <Menu.Target>
            <div>
              <Toolbox.Button icon={faEllipsisVertical}>More</Toolbox.Button>
            </div>
          </Menu.Target>
          <Menu.Dropdown>
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faHardDrive} size="sm" />}
              onClick={() =>
                modals.openContextModal(BatchModConfirmModal, {
                  items: toBatchItems(),
                  action: "scan-disk" as BatchAction,
                })
              }
            >
              Scan Disk
            </Menu.Item>
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faFileExport} size="sm" />}
              onClick={() =>
                modals.openContextModal(BatchModConfirmModal, {
                  items: toBatchItems(),
                  action: "extract" as BatchAction,
                })
              }
            >
              Extract Embedded Tracks
            </Menu.Item>
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faSpellCheck} size="sm" />}
              onClick={() =>
                modals.openContextModal(BatchModConfirmModal, {
                  items: toBatchItems(),
                  action: "ocr" as BatchAction,
                })
              }
            >
              OCR Image Subtitles
            </Menu.Item>
            <Menu.Item
              leftSection={
                <FontAwesomeIcon icon={faMagnifyingGlass} size="sm" />
              }
              onClick={() =>
                modals.openContextModal(BatchModConfirmModal, {
                  items: toBatchItems(),
                  action: "search-missing" as BatchAction,
                })
              }
            >
              Search Missing
            </Menu.Item>
            <Menu.Item
              leftSection={<FontAwesomeIcon icon={faArrowUp} size="sm" />}
              onClick={() =>
                modals.openContextModal(BatchModConfirmModal, {
                  items: toBatchItems(),
                  action: "upgrade" as BatchAction,
                })
              }
            >
              Upgrade
            </Menu.Item>
          </Menu.Dropdown>
        </Menu>
      </Group>
    );
  }, [selections, modals, canUseSourceLibrary, canTranslate]);

  useDocumentTitle(`Series - ${useAppTitle()}`);

  return (
    <Container px={0} fluid>
      <MediaSourcesBar mediaKind="series" />
      <ItemView
        query={query}
        columns={columns}
        searchValue={search}
        onSearchChange={setSearch}
        audioLanguages={audioLanguages}
        includeSourceAudio={hasSources}
        onAudioLanguagesChange={setAudioLanguages}
        excludeLanguages={excludeLanguages}
        onExcludeLanguagesChange={setExcludeLanguages}
        subtitlesFilter={subtitlesFilter}
        onSubtitlesFilterChange={setSubtitlesFilter}
        subtitlesStatus={subtitlesStatus}
        seriesStatusFilter={seriesStatusFilter}
        onSeriesStatusFilterChange={setSeriesStatusFilter}
        seriesAiringStatus={seriesAiringStatus}
        scoreFilter={scoreFilter}
        onScoreFilterChange={setScoreFilter}
        scoreValue={scoreValue}
        scoreThreshold={scoreThreshold}
        instanceOptions={ownerFilter.options}
        instanceValues={ownerFilter.values}
        onInstanceValuesChange={ownerFilter.onChange}
        instanceLabel={ownerFilter.label}
        showSingleInstance={ownerFilter.showSingle}
        getInstanceValue={getLibraryOwnerKey}
        needsAttention={needsAttention}
        onNeedsAttentionChange={
          showAttention ? onNeedsAttentionChange : undefined
        }
        clearSourceFilters={clearSourceFilters}
        getRowId={getLibraryRowKey}
        tagValues={tagFilter}
        onTagValuesChange={setTagFilter}
        enableRowSelection={canManage}
        onSelectionChanged={setSelections}
        selectionToolbar={canManage ? selectionToolbar : undefined}
        profileToolbar={canManage ? profileToolbar : undefined}
        itemNoun={{ one: "series", other: "series" }}
      ></ItemView>
    </Container>
  );
};

export default SeriesView;

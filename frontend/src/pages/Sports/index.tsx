import { FunctionComponent, useCallback, useMemo, useState } from "react";
import { Link } from "react-router";
import {
  ActionIcon,
  Anchor,
  Badge,
  Checkbox,
  Container,
  Group,
  Menu,
  Text,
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
  faSpellCheck,
  faSync,
  faToolbox,
  faWrench,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { ColumnDef } from "@tanstack/react-table";
import { usePermissions } from "@/apis/hooks";
import { useArrInstanceLabels } from "@/apis/hooks/arrInstances";
import { useAudioLanguages } from "@/apis/hooks/languages";
import { useSourceFilter } from "@/apis/hooks/mediaSources";
import { useInstanceName } from "@/apis/hooks/site";
import {
  SportsLeagueRow,
  sportsRowOwner,
  useSportsAvailability,
  useSportsLeaguesPagination,
  useSportsProfile,
  useSportsProfiles,
  useSyncSports,
} from "@/apis/hooks/sports";
import { useUpgradableItems } from "@/apis/hooks/subtitles";
import type { ArrInstance } from "@/apis/raw/arrInstances";
import { BatchAction, BatchItem } from "@/apis/raw/subtitles";
import { Toolbox } from "@/components";
import { AudioList } from "@/components/bazarr";
import LanguageProfileName from "@/components/bazarr/LanguageProfile";
import SourceBadge from "@/components/bazarr/SourceBadge";
import { BatchModConfirmModal } from "@/components/forms/BatchModConfirmForm";
import { ChangeProfileModal } from "@/components/forms/ChangeProfileForm";
import { MassCombineModal } from "@/components/forms/MassCombineForm";
import { MassSyncModal } from "@/components/forms/MassSyncForm";
import {
  MassTranslateModal,
  WantedItem,
} from "@/components/forms/MassTranslateForm";
import ResponsiveMenu from "@/components/ResponsiveMenu";
import { SUBTITLE_TOOL_ACTIONS } from "@/constants/batch";
import { useModals } from "@/modules/modals";
import ItemView from "@/pages/views/ItemView";
import MediaSourcesBar from "@/pages/views/MediaSourcesBar";
import { LIBRARY_ROUTES } from "@/Router/mediaRoutes";

// Sports renders through the same ItemView table as Series and Movies. It used
// to be a bespoke grid of poster cards with its own instance select and its own
// pagination, which meant none of the shared filtering, row selection or batch
// tooling reached it and it looked nothing like the other two media types.
// The per-row menu Series and Movies carry. A league had none at all, so
// acting on one meant ticking its checkbox first.
//
// Its own component rather than an inline cell: the menu needs the modals and
// profile hooks, and hook objects get a new identity on every render. Listing
// them in the columns useMemo deps rebuilt the whole column set on each render,
// which unmounted the open dropdown before anything could be clicked.
const LeagueRowActions: FunctionComponent<{
  league: SportsLeagueRow;
  canTranslate: boolean;
}> = ({ league, canTranslate }) => {
  const modals = useModals();
  const assign = useSportsProfile();

  const batchItem: BatchItem = {
    type: "sportsLeague",
    sportsLeagueId: league.id,
    arr_instance_id: league.arr_instance_id,
  };
  const wantedItem: WantedItem = {
    type: "sportsLeague",
    sportsLeagueId: league.id,
    title: league.title,
    arrInstanceId: league.arr_instance_id,
  };
  const batchAction = (action: BatchAction) => () =>
    modals.openContextModal(BatchModConfirmModal, {
      items: [batchItem],
      action,
    });

  return (
    <ResponsiveMenu
      shadow="md"
      width={220}
      position="bottom-end"
      sheetTitle={league.title}
    >
      <Menu.Target>
        <Tooltip label="Actions">
          <ActionIcon aria-label="Actions" variant="subtle" size="sm">
            <FontAwesomeIcon icon={faEllipsisVertical} />
          </ActionIcon>
        </Tooltip>
      </Menu.Target>
      <ResponsiveMenu.Dropdown>
        <Menu.Item
          leftSection={<FontAwesomeIcon icon={faWrench} size="sm" />}
          onClick={() =>
            modals.openContextModal(
              ChangeProfileModal,
              {
                onSelect: (profileId: number | null) =>
                  assign.mutate({
                    id: league.id,
                    owner: league.arr_instance_id,
                    profileId,
                  }),
              },
              { title: league.title },
            )
          }
        >
          Change Profile
        </Menu.Item>
        <Menu.Divider />
        <Menu.Item
          leftSection={<FontAwesomeIcon icon={faSync} size="sm" />}
          onClick={() =>
            modals.openContextModal(MassSyncModal, { items: [batchItem] })
          }
        >
          Sync Subtitles
        </Menu.Item>
        {canTranslate && (
          <Menu.Item
            leftSection={<FontAwesomeIcon icon={faLanguage} size="sm" />}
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
          leftSection={<FontAwesomeIcon icon={faLayerGroup} size="sm" />}
          onClick={() =>
            modals.openContextModal(MassCombineModal, { items: [wantedItem] })
          }
        >
          Combine Subtitles
        </Menu.Item>
        <Menu.Divider />
        <Menu.Item
          leftSection={<FontAwesomeIcon icon={faHardDrive} size="sm" />}
          onClick={batchAction("scan-disk")}
        >
          Scan Disk
        </Menu.Item>
        <Menu.Item
          leftSection={<FontAwesomeIcon icon={faFileExport} size="sm" />}
          onClick={batchAction("extract")}
        >
          Extract Embedded Tracks
        </Menu.Item>
        <Menu.Item
          leftSection={<FontAwesomeIcon icon={faSpellCheck} size="sm" />}
          onClick={batchAction("ocr")}
        >
          OCR Image Subtitles
        </Menu.Item>
        <Menu.Item
          leftSection={<FontAwesomeIcon icon={faMagnifyingGlass} size="sm" />}
          onClick={batchAction("search-missing")}
        >
          Search Missing
        </Menu.Item>
        <Menu.Item
          leftSection={<FontAwesomeIcon icon={faArrowUp} size="sm" />}
          onClick={batchAction("upgrade")}
        >
          Upgrade
        </Menu.Item>
      </ResponsiveMenu.Dropdown>
    </ResponsiveMenu>
  );
};

const SportarrLeagues: FunctionComponent<{ instances: ArrInstance[] }> = ({
  instances,
}) => {
  const { can } = usePermissions();
  const canManage = can("library.manage");
  const canTranslate = can("subtitles.translate");
  const { sourceBrowsable } = useSportsAvailability();
  const { data: audioCatalogue } = useAudioLanguages(true, sourceBrowsable);
  const nameToCode = useMemo(
    () => new Map(audioCatalogue?.map(({ name, code2 }) => [name, code2])),
    [audioCatalogue],
  );
  const modals = useModals();
  const ownerFilter = useSourceFilter("sports", "sportarr");
  const getInstanceValue = useCallback(
    (item: SportsLeagueRow) =>
      sourceBrowsable
        ? (item.source_key ?? `arr:${item.arr_instance_id}`)
        : String(item.arr_instance_id),
    [sourceBrowsable],
  );

  const [search, setSearch] = useState("");
  const [audioLanguages, setAudioLanguages] = useState<string[]>([]);
  const [excludeLanguages, setExcludeLanguages] = useState<string[]>([]);
  const [instanceFilter, setInstanceFilter] = useState<string[]>([]);
  const [tagFilter, setTagFilter] = useState<string[]>([]);
  const [selections, setSelections] = useState<SportsLeagueRow[]>([]);

  const {
    multiInstance,
    nameById: instanceNameById,
    defaultId: instanceDefaultId,
    options: instanceOptions,
  } = useArrInstanceLabels("sportarr");

  // ItemView filters what is in query.data, so a filter that is active has to
  // see the whole library rather than the page on screen. Same shape as the
  // Series and Movies pages.
  const hasActiveFilter =
    search.length > 0 ||
    audioLanguages.length > 0 ||
    excludeLanguages.length > 0 ||
    instanceFilter.length > 0 ||
    tagFilter.length > 0;
  const sourceKeys = instanceFilter.length
    ? instanceFilter.map<MediaSourceKey>((value) =>
        value.includes(":")
          ? (value as MediaSourceKey)
          : `arr:${Number(value)}`,
      )
    : ownerFilter.sourceKeys;
  const query = useSportsLeaguesPagination(hasActiveFilter, nameToCode, {
    includeSources: ownerFilter.includeSources,
    sourceKeys,
  });
  // The same low-score marker Series and Movies show. Sports had no way to
  // consume /api/subtitles/upgradable because the endpoint sent no sports key,
  // so a league whose subtitles would benefit from an upgrade looked identical
  // to one that would not.
  const { data: upgradableData } = useUpgradableItems();
  const upgradableLeagueKeys = useMemo(
    () =>
      new Set(
        upgradableData?.sportsKeys?.map(
          (item) => `${item.sportsLeagueId}:${item.arr_instance_id ?? ""}`,
        ) ?? [],
      ),
    [upgradableData],
  );
  const assignMany = useSportsProfiles();
  const sync = useSyncSports();

  const syncLeagues = useCallback(
    () => sync.mutateAsync(instances.map((instance) => instance.id)),
    [sync, instances],
  );

  // One request for the whole selection, matching what Series and Movies do.
  // This used to fire one PATCH per league, each with its own transaction and
  // its own re-index, so a 200-league edit meant 200 requests and a partial
  // failure left the selection half-applied with no aggregate status.
  const setProfiles = useCallback(
    (profileId: number | null) => {
      if (selections.length === 0) return;
      void assignMany.mutateAsync(
        selections.map((league) => ({
          id: league.id,
          owner: league.arr_instance_id,
          profileId,
        })),
      );
    },
    [selections, assignMany],
  );

  const profileToolbar = useMemo(() => {
    if (!canManage || selections.length === 0) return undefined;
    return (
      <Group gap="xs">
        <Toolbox.Button
          icon={faSync}
          onClick={() => {
            modals.openContextModal(ChangeProfileModal, {
              onSelect: setProfiles,
            });
          }}
        >
          Change Profile
        </Toolbox.Button>
      </Group>
    );
  }, [canManage, selections, modals, setProfiles]);

  // The same batch toolbar Series and Movies carry. A league is the sports
  // equivalent of a show, so it batches as one: the backend expands it into its
  // events. Every item carries its owner because a sports path mapping is
  // always per instance, with no global mapping to fall back on.
  const selectionToolbar = useMemo(() => {
    if (!canManage || selections.length === 0) return undefined;

    const toBatchItems = (): BatchItem[] =>
      selections.map((league) => ({
        type: "sportsLeague" as const,
        sportsLeagueId: league.id,
        arr_instance_id: league.arr_instance_id,
      }));

    const toWantedItems = (): WantedItem[] =>
      selections.map((league) => ({
        type: "sportsLeague" as const,
        sportsLeagueId: league.id,
        title: league.title,
        arrInstanceId: league.arr_instance_id,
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
  }, [canManage, canTranslate, selections, modals]);

  const columns = useMemo<ColumnDef<SportsLeagueRow>[]>(
    () => [
      ...(canManage
        ? [
            {
              id: "selection",
              header: ({ table }) =>
                instances.length > 0 && (
                  <Checkbox
                    aria-label="Select all"
                    id="sports-select-all"
                    indeterminate={table.getIsSomeRowsSelected()}
                    checked={table.getIsAllRowsSelected()}
                    onChange={table.getToggleAllRowsSelectedHandler()}
                  />
                ),
              cell: ({ row }) =>
                row.getCanSelect() && (
                  <Checkbox
                    aria-label={`Select ${row.original.title}`}
                    id={`sports-select-${row.index}`}
                    checked={row.getIsSelected()}
                    onChange={row.getToggleSelectedHandler()}
                  />
                ),
            } as ColumnDef<SportsLeagueRow>,
          ]
        : []),
      {
        id: "status",
        cell: ({ row: { original } }) => (
          <Tooltip label={original.monitored ? "Monitored" : "Unmonitored"}>
            <FontAwesomeIcon
              icon={original.monitored ? faBookmark : farBookmark}
            />
          </Tooltip>
        ),
      },
      {
        id: "upgradable",
        cell: ({ row: { original } }) =>
          original.origin !== "source" &&
          upgradableLeagueKeys.has(
            `${original.id}:${original.arr_instance_id ?? ""}`,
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
        cell: ({ row: { original } }) => (
          <Anchor
            className="table-primary"
            component={Link}
            to={
              original.origin === "source"
                ? `/sports/source/${original.id}`
                : `${LIBRARY_ROUTES.sportarr}/${original.id}?instance=${original.arr_instance_id}`
            }
          >
            {original.title}
          </Anchor>
        ),
      },
      {
        header: "Sport",
        accessorKey: "sport",
        cell: ({ row: { original } }) =>
          original.sport ? (
            <Badge variant="light">{original.sport}</Badge>
          ) : (
            "-"
          ),
      },
      // Owning Sportarr instance, shown only when more than one is configured,
      // matching how Series and Movies label their rows.
      ...(multiInstance || sourceBrowsable
        ? [
            {
              id: "instance",
              header: sourceBrowsable ? "Source" : "Instance",
              cell: ({ row: { original } }) => (
                <SourceBadge
                  row={sportsRowOwner(original)}
                  labels={ownerFilter.labels}
                  defaultArr={instanceDefaultId}
                  arrNames={instanceNameById}
                />
              ),
            } as ColumnDef<SportsLeagueRow>,
          ]
        : []),
      {
        header: "Audio",
        accessorKey: "audio_language",
        cell: ({
          row: {
            original: { audio_language: audioLanguage },
          },
        }) => <AudioList audios={audioLanguage}></AudioList>,
      },
      {
        header: "Languages Profile",
        accessorKey: "profileId",
        cell: ({ row: { original } }) => (
          <LanguageProfileName
            index={original.profileId}
            empty=""
          ></LanguageProfileName>
        ),
      },
      {
        header: "Events",
        accessorKey: "eventFileCount",
        cell: ({ row: { original } }) => {
          // Counts, not a completion ratio. These two measure different
          // things: eventCount is distinct upstream events, eventFileCount is
          // playable files, and one two-part event makes that "2/1" and drives
          // a progress bar past 100% while colouring a complete league yellow.
          //
          // There is no fraction to show here in the first place. Every row in
          // the sports events table is a playable file, so a league has no
          // known-but-missing events the way a series has episodes without
          // files. Showing both numbers plainly says what is actually known.
          const { eventCount, eventFileCount } = original;
          const parts = eventFileCount > eventCount;
          return (
            <Tooltip
              withArrow
              label={
                parts
                  ? `${eventFileCount} playable files across ${eventCount} events`
                  : `${eventCount} events`
              }
            >
              <Text size="sm">
                {parts ? `${eventCount} (${eventFileCount} files)` : eventCount}
              </Text>
            </Tooltip>
          );
        },
      },
      {
        header: "Missing",
        cell: ({ row: { original } }) => {
          // The D4 league-list indicator: an aggregate of how many of the
          // league's events still want a language, computed in the leagues
          // query, never per row here. It mirrors the events-count text in
          // style and shows nothing while the league is fully covered.
          const { missingLanguageCount } = original;
          if (!missingLanguageCount) return null;
          const label =
            missingLanguageCount === 1
              ? "1 event with missing subtitles"
              : `${missingLanguageCount} events with missing subtitles`;
          return (
            <Tooltip withArrow label={label}>
              <Text size="sm">{missingLanguageCount}</Text>
            </Tooltip>
          );
        },
      },
      ...(canManage
        ? [
            {
              id: "actions",
              cell: ({ row: { original } }) =>
                original.origin === "source" ? null : (
                  <LeagueRowActions
                    league={original}
                    canTranslate={canTranslate}
                  />
                ),
            } as ColumnDef<SportsLeagueRow>,
          ]
        : []),
    ],
    // upgradableLeagueKeys is a memoised Set, so it is stable between
    // fetches and does not rebuild the columns on every render.
    [
      canManage,
      canTranslate,
      instances.length,
      multiInstance,
      sourceBrowsable,
      ownerFilter.labels,
      instanceDefaultId,
      instanceNameById,
      upgradableLeagueKeys,
    ],
  );

  return (
    <Container px={0} fluid>
      <MediaSourcesBar mediaKind="sports" />
      {canManage && instances.length > 0 && (
        <Toolbox>
          <Toolbox.MutateButton icon={faSync} promise={syncLeagues}>
            Sync Leagues
          </Toolbox.MutateButton>
        </Toolbox>
      )}
      <ItemView
        query={query}
        columns={columns}
        searchValue={search}
        onSearchChange={setSearch}
        audioLanguages={audioLanguages}
        onAudioLanguagesChange={setAudioLanguages}
        excludeLanguages={excludeLanguages}
        onExcludeLanguagesChange={setExcludeLanguages}
        includeSourceAudio={sourceBrowsable}
        instanceOptions={
          sourceBrowsable
            ? [...ownerFilter.labels].map(([value, label]) => ({
                value,
                label,
              }))
            : multiInstance
              ? instanceOptions
              : undefined
        }
        instanceLabel={sourceBrowsable ? "Source" : "Instance"}
        showSingleInstance={sourceBrowsable}
        getInstanceValue={getInstanceValue}
        instanceValues={instanceFilter}
        onInstanceValuesChange={setInstanceFilter}
        tagValues={tagFilter}
        onTagValuesChange={setTagFilter}
        getRowId={(item) => `${item.origin ?? "arr"}:${item.id}`}
        enableRowSelection={(row) =>
          canManage && row.original.origin !== "source"
        }
        onSelectionChanged={setSelections}
        selectionToolbar={selectionToolbar}
        profileToolbar={profileToolbar}
        itemNoun={{ one: "league", other: "leagues" }}
      ></ItemView>
    </Container>
  );
};

const Sports: FunctionComponent = () => {
  const { instances, enabled, isLoading } = useSportsAvailability();
  useDocumentTitle(`Sports - ${useInstanceName()}`);

  if (isLoading) return null;
  if (enabled) return <SportarrLeagues instances={instances} />;
  return (
    <Container px={0} fluid>
      <MediaSourcesBar mediaKind="sports" />
      <Text p="md">
        Enable a Sportarr instance in Connections to view sports.
      </Text>
    </Container>
  );
};

export default Sports;

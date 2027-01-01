/* eslint-disable camelcase */
import { useCallback, useMemo, useRef, useState } from "react";
import { Link, Navigate, useNavigate, useParams } from "react-router";
import {
  Alert,
  Anchor,
  Badge,
  Breadcrumbs,
  Container,
  Group,
  Stack,
  Text,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import {
  faCircleChevronDown,
  faCircleChevronRight,
  faCloudUploadAlt,
  faHardDrive,
  faHdd,
  faLanguage,
  faMicrophone,
  faSearch,
  faServer,
  faSliders,
  faToolbox,
  faTriangleExclamation,
  faWrench,
} from "@fortawesome/free-solid-svg-icons";
import { ColumnDef, Table as TableInstance } from "@tanstack/react-table";
import { usePermissions } from "@/apis/hooks";
import { useMediaSources } from "@/apis/hooks/mediaSources";
import { useAppTitle } from "@/apis/hooks/site";
import { Toolbox } from "@/components";
import { QueryOverlay } from "@/components/async";
import Language from "@/components/bazarr/Language";
import SourceBadge from "@/components/bazarr/SourceBadge";
import { ChangeProfileModal } from "@/components/forms/ChangeProfileForm";
import { WhisperOverrideModal } from "@/components/forms/WhisperOverrideForm";
import { WhisperTranscribeModal } from "@/components/forms/WhisperTranscribeForm";
import HiddenTracks from "@/components/HiddenTracks";
import { FullPageDropzone } from "@/components/inputs";
import PlayOnMenu from "@/components/PlayOnMenu";
import PluginMediaActionsMenu from "@/components/PluginMediaActionsMenu";
import PluginMediaPanels from "@/components/PluginMediaPanels";
import SimpleTable from "@/components/tables/SimpleTable";
import { useModals, withModal } from "@/modules/modals";
import ItemOverview, { OverviewItem } from "@/pages/views/ItemOverview";
import { basename } from "@/utilities/files";
import { subtitleCodecLabel } from "@/utilities/subtitles";
import {
  sameSourceItem,
  sourceDetailApi,
  sourceError,
  SourceGroup,
  SourceItem,
  sourceItemHasFile,
  type SourceTmdbMetadata,
  useSourceEpisodesAll,
  useSourceGroup,
  useSourceGroupHistory,
  useSourceItem,
  useSourceLeagueEvents,
  useSourceOwnerAvailable,
  useSourceScan,
  useSourceSearch,
  useSourceTmdbMetadata,
  useSourceWrite,
} from "./api";
import SourceEpisodeTable, { SourceLeagueEventsTable } from "./EpisodeTable";
import {
  SourceDropUploadModal,
  SourceIdentityModal,
  SourceManualSearchModal,
  SourceUploadModal,
} from "./forms";
import { SourceHistoryButton, SourceUpgradeButton } from "./History";
import {
  OpenSourceEditor,
  SourceCombineButton,
  SourceMissingSubtitleMenu,
  SourceSubtitleMenu,
} from "./SubtitleActions";
import { SourceToolsModal } from "./Tools";

function asOverview(
  item: SourceGroup | SourceItem,
  tmdb?: SourceTmdbMetadata | null,
  audioFallback?: (string | null)[],
): OverviewItem {
  const itemAudio =
    "audio_language" in item && item.audio_language?.length
      ? item.audio_language
      : (audioFallback ?? []);
  return {
    title: item.title,
    year: item.year ?? "",
    path: item.path ?? "",
    poster: item.poster || tmdb?.poster_url || "",
    profileId:
      item.effective_profile_id !== undefined
        ? item.effective_profile_id
        : item.profile_id,
    monitored: item.monitored,
    imdbId: item.imdb_id ?? "",
    tags: [],
    audio_language: itemAudio,
    fanart: tmdb?.backdrop_url ?? "",
    overview: tmdb?.overview ?? "",
    alternativeTitles: [],
  };
}

function SourceDetailBadge({ item }: { item: SourceGroup | SourceItem }) {
  const { data } = useMediaSources();
  const source = data?.data.find((value) => value.id === item.source_id);
  return (
    <SourceBadge
      row={{
        origin: "source",
        source_key: `source:${item.source_id}`,
        source_name: source?.name ?? null,
        source_kind: source?.kind,
      }}
      labels={new Map()}
      arrNames={new Map()}
      defaultArr={null}
    />
  );
}

export function SourceProfileAction({
  item,
  kind,
}: {
  item: SourceGroup | SourceItem;
  kind: "groups" | "items";
}) {
  const { can } = usePermissions();
  const modals = useModals();
  const write = useSourceWrite();
  if (!can("library.manage")) {
    return null;
  }
  return (
    <Stack gap="xs">
      <Toolbox.Button
        icon={faLanguage}
        loading={write.isPending}
        onClick={() =>
          modals.openContextModal(ChangeProfileModal, {
            onSelect: (profileId) => {
              void write
                .mutateAsync(() =>
                  sourceDetailApi.updateProfile(
                    kind,
                    item.id,
                    profileId,
                    item.kind,
                  ),
                )
                .catch(() => undefined);
            },
          })
        }
      >
        Change Profile
      </Toolbox.Button>
      {write.isError && <Alert color="red">{sourceError(write.error)}</Alert>}
    </Stack>
  );
}

export function SourceMovieActions({
  item,
  openEditor,
}: {
  item: SourceItem;
  openEditor: OpenSourceEditor;
}) {
  const { can } = usePermissions();
  const canWrite = can("subtitles.write");
  const canManage = can("library.manage");
  const modals = useModals();
  const search = useSourceSearch();
  const scan = useSourceScan();
  const available = useSourceOwnerAvailable(item);
  const filesAvailable =
    available && Boolean(item.path) && !item.server_missing;
  const hasFile = available && sourceItemHasFile(item);
  const canTranscribe = item.kind === "sports_event" ? filesAvailable : hasFile;
  const effectiveProfileId =
    item.effective_profile_id !== undefined
      ? item.effective_profile_id
      : item.profile_id;
  const ready =
    effectiveProfileId !== null &&
    hasFile &&
    ["identified", "parsed"].includes(item.identity_state);
  const manualReady = item.kind === "sports_event" ? filesAvailable : ready;
  // An episode's actions are the active modal body. The movie page stays
  // mounted underneath dialogs, where the foreground upload owns the drop.
  const acceptsPageDrop =
    ready && (item.kind === "episode" || modals.modals.length === 0);
  return (
    <Stack gap="xs">
      {canWrite && item.kind !== "sports_event" && (
        <FullPageDropzone
          active={acceptsPageDrop}
          onDrop={(files) =>
            modals.openContextModal(SourceDropUploadModal, { item, files })
          }
        />
      )}
      <Group gap="xs">
        {canWrite && (
          <>
            <Toolbox.Button
              icon={faSearch}
              loading={search.isPending}
              disabled={!ready}
              onClick={() => search.mutate(item.id)}
            >
              Search
            </Toolbox.Button>
            <Toolbox.Button
              icon={faSearch}
              disabled={!manualReady}
              onClick={() =>
                modals.openContextModal(SourceManualSearchModal, { item })
              }
            >
              Manual Search
            </Toolbox.Button>
            <Toolbox.Button
              icon={faMicrophone}
              disabled={!canTranscribe}
              onClick={() =>
                modals.openContextModal(WhisperTranscribeModal, {
                  target: {
                    kind: "source",
                    itemId: item.id,
                    title: item.title,
                    profileId: effectiveProfileId,
                  },
                })
              }
            >
              Transcribe with WhisperAI
            </Toolbox.Button>
          </>
        )}
        {canManage && (
          <>
            <Toolbox.Button
              icon={faSliders}
              disabled={!available}
              onClick={() =>
                modals.openContextModal(WhisperOverrideModal, {
                  target: {
                    kind: "source_item",
                    itemId: item.id,
                    itemKind: item.kind,
                    title: item.title,
                    whisperFallback: item.whisper_fallback,
                    effectiveWhisperFallback: item.effective_whisper_fallback,
                    groupWhisperFallback: item.group_whisper_fallback,
                  },
                })
              }
            >
              WhisperAI Rule
            </Toolbox.Button>
            <Toolbox.Button
              icon={faHardDrive}
              loading={scan.isPending}
              disabled={!available}
              onClick={() => scan.mutate(item)}
            >
              Scan Disk
            </Toolbox.Button>
          </>
        )}
        {canWrite && (
          <Toolbox.Button
            icon={faCloudUploadAlt}
            disabled={!manualReady}
            onClick={() => modals.openContextModal(SourceUploadModal, { item })}
          >
            Upload
          </Toolbox.Button>
        )}
        <SourceProfileAction item={item} kind="items" />
        <SourceHistoryButton item={item} />
        {canWrite && (
          <>
            <SourceUpgradeButton item={item} disabled={!ready} />
            <SourceCombineButton item={item} disabled={!hasFile} />
            <Toolbox.Button
              icon={faToolbox}
              disabled={
                !hasFile || !item.subtitles.some((subtitle) => subtitle.path)
              }
              onClick={() =>
                modals.openContextModal(SourceToolsModal, {
                  targets: [item],
                  openEditor,
                })
              }
            >
              Subtitle Tools
            </Toolbox.Button>
          </>
        )}
        {canManage && (
          <Toolbox.Button
            icon={faWrench}
            onClick={() =>
              modals.openContextModal(SourceIdentityModal, {
                item,
                kind: "items",
              })
            }
          >
            Identity fix
          </Toolbox.Button>
        )}
        {!item.server_missing && (
          <>
            {hasFile && (
              <PluginMediaActionsMenu
                mediaType="source"
                id={item.id}
                itemLabel={item.title}
                variant="toolbox"
              />
            )}
            <PlayOnMenu
              mediaType={
                item.kind === "sports_event"
                  ? "sports"
                  : item.kind === "episode"
                    ? "episode"
                    : "movie"
              }
              origin="source"
              id={item.id}
              itemLabel={item.title}
              variant="toolbox"
            />
          </>
        )}
      </Group>
      {search.isError && <Alert color="red">{sourceError(search.error)}</Alert>}
      {scan.isError && <Alert color="red">{sourceError(scan.error)}</Alert>}
    </Stack>
  );
}

export function SourceSeriesActions({
  item,
  episodes = [],
}: {
  item: SourceGroup;
  episodes?: SourceItem[];
}) {
  const { can } = usePermissions();
  const canWrite = can("subtitles.write");
  const canManage = can("library.manage");
  const modals = useModals();
  const openEditor = useNavigate();
  const scan = useSourceScan();
  const search = useSourceSearch("groups");
  const available = useSourceOwnerAvailable(item);
  const pluginTargets = useMemo(
    () =>
      episodes
        .filter(
          (episode) => sourceItemHasFile(episode) && !episode.server_missing,
        )
        .map((episode) => ({
          id: episode.id,
          label: episode.title,
        })),
    [episodes],
  );
  return (
    <Stack gap="xs">
      <Group gap="xs">
        {canManage && (
          <>
            <Toolbox.Button
              icon={faSearch}
              loading={search.isPending}
              disabled={!available}
              onClick={() => search.mutate(item.id)}
            >
              Search
            </Toolbox.Button>
            <Toolbox.Button
              icon={faHardDrive}
              loading={scan.isPending}
              disabled={!available}
              onClick={() => scan.mutate(item)}
            >
              Scan Disk
            </Toolbox.Button>
            <SourceProfileAction item={item} kind="groups" />
            <Toolbox.Button
              icon={faSliders}
              disabled={!available}
              onClick={() =>
                modals.openContextModal(WhisperOverrideModal, {
                  target: {
                    kind: "source_group",
                    groupId: item.id,
                    groupKind: item.kind,
                    title: item.title,
                    whisperFallback: item.whisper_fallback,
                    effectiveWhisperFallback: item.effective_whisper_fallback,
                  },
                })
              }
            >
              WhisperAI Rule
            </Toolbox.Button>
          </>
        )}
        {canWrite && (
          <Toolbox.Button
            icon={faToolbox}
            disabled={!available || item.kind !== "show"}
            onClick={() =>
              modals.openContextModal(SourceToolsModal, {
                targets: [{ ...item, kind: "show" }],
                openEditor,
              })
            }
          >
            Subtitle Tools
          </Toolbox.Button>
        )}
        {canManage && (
          <Toolbox.Button
            icon={faWrench}
            onClick={() =>
              modals.openContextModal(SourceIdentityModal, {
                item,
                kind: "groups",
              })
            }
          >
            Identity fix
          </Toolbox.Button>
        )}
        {item.kind === "show" && available && (
          <>
            <PluginMediaActionsMenu
              mediaType="source"
              targets={pluginTargets}
              itemLabel={item.title}
              scopeLabel="episodes"
              variant="toolbox"
            />
            <PlayOnMenu
              mediaType="series"
              origin="source"
              id={item.id}
              itemLabel={item.title}
              variant="toolbox"
            />
          </>
        )}
      </Group>
      {scan.isError && <Alert color="red">{sourceError(scan.error)}</Alert>}
      {search.isError && <Alert color="red">{sourceError(search.error)}</Alert>}
    </Stack>
  );
}

const SOURCE_MISSING_SUBTITLE_PATH = "Missing Subtitles";

export function SourceSubtitleTable({
  item,
  openEditor,
}: {
  item: SourceItem;
  openEditor: OpenSourceEditor;
}) {
  const available = useSourceOwnerAvailable(item);
  const canSearch = available && sourceItemHasFile(item);
  const rows = useMemo<Subtitle[]>(() => {
    const missing: Subtitle[] = (item.missing_subtitles ?? []).map((lang) => ({
      ...lang,
      hi: Boolean(lang.hi),
      forced: Boolean(lang.forced),
      path: SOURCE_MISSING_SUBTITLE_PATH,
    }));
    return [...(item.subtitles ?? []), ...missing];
  }, [item.subtitles, item.missing_subtitles]);
  const columns = useMemo<ColumnDef<Subtitle>[]>(
    () => [
      {
        header: "Language",
        accessorKey: "code2",
        cell: ({ row }) => {
          const isMissing = row.original.path === SOURCE_MISSING_SUBTITLE_PATH;
          return (
            <Badge
              variant={isMissing ? "missing" : undefined}
              style={{ whiteSpace: "nowrap" }}
            >
              <Language.Text value={row.original} />
            </Badge>
          );
        },
      },
      {
        header: "Type",
        id: "type",
        cell: ({ row }) => {
          if (row.original.path === SOURCE_MISSING_SUBTITLE_PATH) {
            return "Missing";
          }
          return row.original.path ? "External" : "Embedded";
        },
      },
      {
        header: "Subtitle Path",
        accessorKey: "path",
        cell: ({ row }) => {
          if (row.original.path === SOURCE_MISSING_SUBTITLE_PATH) {
            return (
              <Text size="sm" c="var(--bz-text-tertiary)">
                {SOURCE_MISSING_SUBTITLE_PATH}
              </Text>
            );
          }
          return row.original.path ? (
            <Text size="sm" style={{ overflowWrap: "anywhere" }}>
              {basename(row.original.path)}
            </Text>
          ) : (
            <Group gap={6} wrap="nowrap">
              <Text size="sm">Video File Subtitle Track</Text>
              {row.original.codec && (
                <Badge size="xs" variant="light">
                  {subtitleCodecLabel(row.original.codec) ?? row.original.codec}
                </Badge>
              )}
            </Group>
          );
        },
      },
      {
        id: "actions",
        cell: ({ row }) => {
          if (row.original.path === SOURCE_MISSING_SUBTITLE_PATH) {
            return canSearch ? (
              <SourceMissingSubtitleMenu item={item} language={row.original} />
            ) : null;
          }
          return canSearch ? (
            <SourceSubtitleMenu
              item={item}
              subtitle={row.original}
              openEditor={openEditor}
            />
          ) : null;
        },
      },
    ],
    [item, canSearch, openEditor],
  );
  return (
    <Stack gap="xs">
      <SimpleTable
        columns={columns}
        data={rows}
        getRowId={(row, index) =>
          row.path === SOURCE_MISSING_SUBTITLE_PATH
            ? `missing:${row.code2}:${row.hi}:${row.forced}:${index}`
            : `${row.code2}:${row.hi}:${row.forced}:${row.path ?? index}`
        }
        tableStyles={{ emptyText: "No subtitles" }}
      />
      <HiddenTracks mediaType="source" mediaId={item.id} align="end" />
    </Stack>
  );
}

function SourceEpisodeView({
  item,
  openEditor,
}: {
  item: SourceItem;
  openEditor: OpenSourceEditor;
}) {
  const query = useSourceItem(item.id, item.kind);
  const moved = query.data && !sameSourceItem(item, query.data);
  const current = !query.isError && !moved ? query.data : undefined;
  const sports = item.kind === "sports_event";
  if (query.data === null || moved) {
    return (
      <Alert color="red" role="alert">
        {sports
          ? "This event is no longer available."
          : "This episode moved or is no longer available."}
      </Alert>
    );
  }
  return (
    <QueryOverlay result={query}>
      <Stack>
        {query.isError && <Alert color="red">{sourceError(query.error)}</Alert>}
        {current && (
          <>
            <SourceMovieActions item={current} openEditor={openEditor} />
            <SourceSubtitleTable item={current} openEditor={openEditor} />
            <PluginMediaPanels mediaType="source" itemId={current.id} />
          </>
        )}
      </Stack>
    </QueryOverlay>
  );
}

const SourceEpisodeModal = withModal(SourceEpisodeView, "source-episode", {
  title: "Episode",
  size: "xl",
});

const SourceSportsEventModal = withModal(
  SourceEpisodeView,
  "source-sports-event",
  {
    title: "Event",
    size: "xl",
  },
);

function SourceSportsEventTitle({ event }: { event: SourceItem }) {
  const { data } = useSourceItem(event.id, "sports_event");
  return data === null || (data && !sameSourceItem(event, data))
    ? "Event unavailable"
    : (data?.title ?? event.title);
}

function validId(value: string | undefined) {
  return value &&
    /^[1-9][0-9]*$/.test(value) &&
    Number.isSafeInteger(Number(value))
    ? Number(value)
    : NaN;
}

export function SourceMovieDetailView() {
  const id = validId(useParams().id);
  const openEditor = useNavigate();
  const query = useSourceItem(id);
  const item = !query.isError ? query.data : undefined;
  const { data: tmdb } = useSourceTmdbMetadata("movie", item?.tmdb_id);
  useDocumentTitle(
    `${item?.title ?? "Unknown Movie"} - ${useAppTitle()} (Movies)`,
  );
  if (!Number.isFinite(id) || (item && item.kind !== "movie"))
    return <Navigate to="/not-found" />;
  return (
    <Container fluid px={0}>
      <nav aria-label="Breadcrumb">
        <Breadcrumbs mb="md" ml="xs">
          <Anchor component={Link} to="/movies" size="sm">
            Movies
          </Anchor>
          <Text size="sm" aria-current="page">
            {item?.title ?? "Loading..."}
          </Text>
        </Breadcrumbs>
      </nav>
      <QueryOverlay result={query}>
        {query.isError && <Alert color="red">{sourceError(query.error)}</Alert>}
        {item && (
          <>
            <Toolbox wrapOnPhone>
              <SourceMovieActions item={item} openEditor={openEditor} />
            </Toolbox>
            <Stack>
              <SourceDetailBadge item={item} />
              <ItemOverview item={asOverview(item, tmdb)} />
              <SourceSubtitleTable item={item} openEditor={openEditor} />
              <PluginMediaPanels mediaType="source" itemId={item.id} />
            </Stack>
          </>
        )}
      </QueryOverlay>
    </Container>
  );
}

export function SourceSeriesDetailView() {
  const id = validId(useParams().id);
  const modals = useModals();
  const openEditor = useNavigate();
  const query = useSourceGroup(id);
  const item = query.data;
  const episodesQuery = useSourceEpisodesAll(id);
  const { data: history } = useSourceGroupHistory(id);
  const { data: tmdb } = useSourceTmdbMetadata("show", item?.tmdb_id);
  const { data: sourcesData } = useMediaSources();
  const tableRef = useRef<TableInstance<SourceItem> | null>(null);
  const [isAllRowExpanded, setIsAllRowExpanded] = useState(false);

  const episodes = useMemo(
    () => episodesQuery.data?.data ?? [],
    [episodesQuery.data],
  );

  const fallbackAudios = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    for (const ep of episodes) {
      for (const audio of ep.audio_language ?? []) {
        if (audio && !seen.has(audio)) {
          seen.add(audio);
          out.push(audio);
        }
      }
    }
    return out;
  }, [episodes]);

  const ownerSource = useMemo(
    () => sourcesData?.data.find((value) => value.id === item?.source_id),
    [sourcesData, item?.source_id],
  );

  const details = useMemo(() => {
    if (!item) return [];
    const fileCount = item.episode_file_count ?? episodes.length;
    const missingCount =
      item.episode_missing_count ??
      episodes.reduce(
        (sum, ep) => sum + (ep.missing_subtitles?.length ?? 0),
        0,
      );
    return [
      ...(ownerSource?.name
        ? [{ icon: faServer, text: ownerSource.name }]
        : []),
      {
        icon: faHdd,
        text: `${fileCount} ${fileCount === 1 ? "file" : "files"}`,
      },
      {
        icon: faTriangleExclamation,
        text: `${missingCount} missing ${missingCount === 1 ? "subtitle" : "subtitles"}`,
      },
    ];
  }, [item, episodes, ownerSource]);

  const handleOpenEpisode = useCallback(
    (episode: SourceItem) => {
      modals.openContextModal(
        SourceEpisodeModal,
        { item: episode, openEditor },
        { title: episode.title },
      );
    },
    [modals, openEditor],
  );

  useDocumentTitle(
    `${item?.title ?? "Unknown Series"} - ${useAppTitle()} (Series)`,
  );
  if (!Number.isFinite(id) || (item && item.kind !== "show"))
    return <Navigate to="/not-found" />;
  return (
    <Container fluid px={0}>
      <nav aria-label="Breadcrumb">
        <Breadcrumbs mb="md" ml="xs">
          <Anchor component={Link} to="/series" size="sm">
            Series
          </Anchor>
          <Text size="sm" aria-current="page">
            {item?.title ?? "Loading..."}
          </Text>
        </Breadcrumbs>
      </nav>
      <QueryOverlay result={query}>
        {query.isError && <Alert color="red">{sourceError(query.error)}</Alert>}
        {item && (
          <>
            <Toolbox wrapOnPhone>
              <SourceSeriesActions item={item} episodes={episodes} />
              <Group gap="xs">
                <Toolbox.Button
                  icon={
                    isAllRowExpanded
                      ? faCircleChevronRight
                      : faCircleChevronDown
                  }
                  disabled={episodes.length === 0}
                  onClick={() => {
                    tableRef.current?.toggleAllRowsExpanded();
                  }}
                >
                  {isAllRowExpanded ? "Collapse All" : "Expand All"}
                </Toolbox.Button>
              </Group>
            </Toolbox>
            <Stack>
              <ItemOverview
                item={asOverview(item, tmdb, fallbackAudios)}
                details={details}
              />
              <QueryOverlay result={episodesQuery}>
                {episodesQuery.isError && (
                  <Alert color="red">{sourceError(episodesQuery.error)}</Alert>
                )}
                <SourceEpisodeTable
                  key={id}
                  ref={tableRef}
                  group={item}
                  episodes={episodes}
                  history={history}
                  openEditor={openEditor}
                  onOpenEpisode={handleOpenEpisode}
                  onAllRowsExpandedChanged={setIsAllRowExpanded}
                />
              </QueryOverlay>
              <PluginMediaPanels
                mediaType="source"
                entity="group"
                itemId={item.id}
              />
            </Stack>
          </>
        )}
      </QueryOverlay>
    </Container>
  );
}

function SourceLeagueActions({
  item,
  events,
  openEditor,
}: {
  item: SourceGroup;
  events: SourceItem[];
  openEditor: OpenSourceEditor;
}) {
  const modals = useModals();
  const scan = useSourceScan();
  const available = useSourceOwnerAvailable(item);
  const toolTargets = useMemo(
    () =>
      events.filter(
        (event) =>
          sourceItemHasFile(event) &&
          event.subtitles.some((subtitle) => subtitle.path),
      ),
    [events],
  );
  const pluginTargets = useMemo(
    () =>
      events
        .filter((event) => sourceItemHasFile(event) && !event.server_missing)
        .map((event) => ({
          id: event.id,
          label: event.title,
        })),
    [events],
  );
  return (
    <Stack gap="xs">
      <Group gap="xs">
        <Toolbox.Button
          icon={faHardDrive}
          loading={scan.isPending}
          disabled={!available}
          onClick={() => scan.mutate(item)}
        >
          Scan Disk
        </Toolbox.Button>
        <SourceProfileAction item={item} kind="groups" />
        <Toolbox.Button
          icon={faSliders}
          disabled={!available}
          onClick={() =>
            modals.openContextModal(WhisperOverrideModal, {
              target: {
                kind: "source_group",
                groupId: item.id,
                groupKind: item.kind,
                title: item.title,
                whisperFallback: item.whisper_fallback,
                effectiveWhisperFallback: item.effective_whisper_fallback,
              },
            })
          }
        >
          WhisperAI Rule
        </Toolbox.Button>
        <Toolbox.Button
          icon={faToolbox}
          disabled={!available || toolTargets.length === 0}
          onClick={() =>
            modals.openContextModal(SourceToolsModal, {
              targets: toolTargets,
              openEditor,
            })
          }
        >
          Subtitle Tools
        </Toolbox.Button>
        {available && (
          <PluginMediaActionsMenu
            mediaType="source"
            targets={pluginTargets}
            itemLabel={item.title}
            scopeLabel="events"
            variant="toolbox"
          />
        )}
      </Group>
      {scan.isError && <Alert color="red">{sourceError(scan.error)}</Alert>}
    </Stack>
  );
}

export function SourceLeagueDetailView() {
  const id = validId(useParams().id);
  const modals = useModals();
  const openEditor = useNavigate();
  const query = useSourceGroup(id, "league");
  const item = query.data;
  const unavailable = item === null;
  const eventsQuery = useSourceLeagueEvents(id);
  const { data: history } = useSourceGroupHistory(id, "league");
  const { data: sourcesData } = useMediaSources();
  const tableRef = useRef<TableInstance<SourceItem> | null>(null);
  const [isAllRowExpanded, setIsAllRowExpanded] = useState(false);

  const events = useMemo(() => eventsQuery.data ?? [], [eventsQuery.data]);

  const fallbackAudios = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    for (const ev of events) {
      for (const audio of ev.audio_language ?? []) {
        if (audio && !seen.has(audio)) {
          seen.add(audio);
          out.push(audio);
        }
      }
    }
    return out;
  }, [events]);

  const ownerSource = useMemo(
    () => sourcesData?.data.find((value) => value.id === item?.source_id),
    [sourcesData, item?.source_id],
  );

  const details = useMemo(() => {
    if (!item) return [];
    const fileCount = item.event_file_count ?? events.length;
    const missingCount =
      item.event_missing_count ??
      events.reduce((sum, ev) => sum + (ev.missing_subtitles?.length ?? 0), 0);
    return [
      ...(ownerSource?.name
        ? [{ icon: faServer, text: ownerSource.name }]
        : []),
      {
        icon: faHdd,
        text: `${fileCount} ${fileCount === 1 ? "file" : "files"}`,
      },
      {
        icon: faTriangleExclamation,
        text: `${missingCount} missing ${missingCount === 1 ? "subtitle" : "subtitles"}`,
      },
    ];
  }, [item, events, ownerSource]);

  const handleOpenEvent = useCallback(
    (event: SourceItem) => {
      modals.openContextModal(
        SourceSportsEventModal,
        { item: event, openEditor },
        { title: <SourceSportsEventTitle event={event} /> },
      );
    },
    [modals, openEditor],
  );

  useDocumentTitle(
    `${item?.title ?? "Unknown League"} - ${useAppTitle()} (Sports)`,
  );
  if (!Number.isFinite(id) || (item && item.kind !== "league"))
    return <Navigate to="/not-found" />;
  return (
    <Container fluid px={0}>
      <nav aria-label="Breadcrumb">
        <Breadcrumbs mb="md" ml="xs">
          <Anchor component={Link} to="/sports" size="sm">
            Sports
          </Anchor>
          <Text size="sm" aria-current="page">
            {item?.title ?? (unavailable ? "League unavailable" : "Loading...")}
          </Text>
        </Breadcrumbs>
      </nav>
      <QueryOverlay result={query}>
        {unavailable ? (
          <Alert color="red" role="alert">
            This league is no longer available.
          </Alert>
        ) : (
          query.isError && <Alert color="red">{sourceError(query.error)}</Alert>
        )}
        {item && (
          <>
            <Toolbox wrapOnPhone>
              <SourceLeagueActions
                item={item}
                events={events}
                openEditor={openEditor}
              />
              <Group gap="xs">
                <Toolbox.Button
                  icon={
                    isAllRowExpanded
                      ? faCircleChevronRight
                      : faCircleChevronDown
                  }
                  disabled={eventsQuery.data === null || events.length === 0}
                  onClick={() => {
                    tableRef.current?.toggleAllRowsExpanded();
                  }}
                >
                  {isAllRowExpanded ? "Collapse All" : "Expand All"}
                </Toolbox.Button>
              </Group>
            </Toolbox>
            <Stack>
              <ItemOverview
                item={asOverview(item, undefined, fallbackAudios)}
                details={details}
              />
              {eventsQuery.data === null ? (
                <Alert color="red" role="alert">
                  These events are no longer available.
                </Alert>
              ) : (
                <QueryOverlay result={eventsQuery}>
                  {eventsQuery.isError && (
                    <Alert color="red">{sourceError(eventsQuery.error)}</Alert>
                  )}
                  <SourceLeagueEventsTable
                    key={id}
                    ref={tableRef}
                    group={item}
                    events={events}
                    history={history}
                    openEditor={openEditor}
                    onOpenEvent={handleOpenEvent}
                    onAllRowsExpandedChanged={setIsAllRowExpanded}
                  />
                </QueryOverlay>
              )}
              <PluginMediaPanels
                mediaType="source"
                entity="group"
                itemId={item.id}
              />
            </Stack>
          </>
        )}
      </QueryOverlay>
    </Container>
  );
}

import {
  FunctionComponent,
  useCallback,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link, Navigate, useParams } from "react-router";
import {
  Anchor,
  Breadcrumbs,
  Container,
  Group,
  Menu,
  Stack,
  Text,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { showNotification } from "@mantine/notifications";
import {
  faAdjust,
  faBriefcase,
  faCalendar,
  faCircleChevronDown,
  faCircleChevronRight,
  faCloudUploadAlt,
  faDownload,
  faEllipsisVertical,
  faHardDrive,
  faHdd,
  faLayerGroup,
  faMicrophone,
  faPlay,
  faSearch,
  faServer,
  faStop,
  faSync,
  faTriangleExclamation,
  faWrench,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { Table as TableInstance } from "@tanstack/react-table";
import {
  useEpisodesBySeriesId,
  useEpisodesHistory,
  useIsAnyActionRunning,
  usePermissions,
  useSeriesAction,
  useSeriesById,
  useSeriesModification,
  useSystemSettings,
} from "@/apis/hooks";
import { useArrInstanceLabels } from "@/apis/hooks/arrInstances";
import { useAppTitle } from "@/apis/hooks/site";
import { FullPageDropzone, Toolbox } from "@/components";
import { QueryOverlay } from "@/components/async";
import { CombineModal } from "@/components/forms/CombineForm";
import { ItemEditModal } from "@/components/forms/ItemEditForm";
import { SeriesUploadModal } from "@/components/forms/SeriesUploadForm";
import { SubtitleDownloadModal } from "@/components/forms/SubtitleDownloadForm";
import {
  getEffectiveWhisperRule,
  getInheritedWhisperRule,
} from "@/components/forms/WhisperOverrideForm";
import { SubtitleToolsModal } from "@/components/modals";
import PlayOnMenu from "@/components/PlayOnMenu";
import PluginMediaActionsMenu from "@/components/PluginMediaActionsMenu";
import PluginMediaPanels from "@/components/PluginMediaPanels";
import { useModals } from "@/modules/modals";
import { notification } from "@/modules/notification";
import ItemOverview from "@/pages/views/ItemOverview";
import { RouterNames } from "@/Router/RouterNames";
import { useLanguageProfileBy } from "@/utilities/languages";
import {
  isCombinedOutputSubtitle,
  isSyncOutputSubtitle,
} from "@/utilities/subtitles";
import Table from "./table";

const SeriesEpisodesView: FunctionComponent = () => {
  const params = useParams();
  const id = Number.parseInt(params.id as string);
  const { can } = usePermissions();
  const canWrite = can("subtitles.write");
  const canManage = can("library.manage");
  const canTranslate = can("subtitles.translate");

  const seriesQuery = useSeriesById(id);
  const episodesQuery = useEpisodesBySeriesId(id);
  const { data: episodesHistory } = useEpisodesHistory(id);
  const { multiInstance, nameById: instanceNameById } =
    useArrInstanceLabels("sonarr");

  const { data: episodes } = episodesQuery;
  const { data: series, isFetched } = seriesQuery;

  const mutation = useSeriesModification();
  const { mutateAsync: action } = useSeriesAction();
  const { data: settings } = useSystemSettings();

  const available = episodes?.length !== 0;

  const inheritedSeriesWhisper = getInheritedWhisperRule(settings, "series");
  const effectiveSeriesWhisper = getEffectiveWhisperRule(
    series?.whisper_fallback,
    inheritedSeriesWhisper,
    series?.effective_whisper_fallback,
  );

  const details = useMemo(
    () => [
      ...(multiInstance && series?.arr_instance_id != null
        ? [
            {
              icon: faServer,
              text:
                instanceNameById.get(series.arr_instance_id) ??
                `#${series.arr_instance_id}`,
            },
          ]
        : []),
      {
        icon: faHdd,
        text: `${series?.episodeFileCount} files`,
      },
      {
        icon: faTriangleExclamation,
        text: `${series?.episodeMissingCount} missing subtitles`,
      },
      {
        icon: series?.ended ? faStop : faPlay,
        text: series?.ended ? "Ended" : "Continuing",
      },
      {
        icon: faCalendar,
        text: `Last ${series?.ended ? "aired on" : "known airdate"}: ${series?.lastAired}`,
      },
      {
        icon: faAdjust,
        text: series?.seriesType ?? "",
      },
      ...(series
        ? [
            {
              icon: faMicrophone,
              text: effectiveSeriesWhisper
                ? "WhisperAI: Enabled"
                : "WhisperAI: Disabled",
            },
          ]
        : []),
    ],
    [series, multiInstance, instanceNameById, effectiveSeriesWhisper],
  );

  const modals = useModals();

  const profile = useLanguageProfileBy(series?.profileId);

  const hasTask = useIsAnyActionRunning();

  const seriesAvailableLangs = useMemo(() => {
    const seen = new Set<string>();
    for (const episode of episodes ?? []) {
      for (const s of episode.subtitles) {
        if (
          s.path &&
          !isSyncOutputSubtitle(s) &&
          !isCombinedOutputSubtitle(s)
        ) {
          seen.add(s.code2);
        }
      }
    }
    return Array.from(seen);
  }, [episodes]);

  // Every base language with a file on disk, sync/combined outputs included:
  // the bundle download ships whatever exists, not just original subtitles.
  const downloadableLangs = useMemo(() => {
    const seen = new Set<string>();
    for (const episode of episodes ?? []) {
      for (const s of episode.subtitles) {
        if (s.path) {
          seen.add(s.code2);
        }
      }
    }
    return Array.from(seen).sort((a, b) => a.localeCompare(b));
  }, [episodes]);

  const languagesBySeason = useMemo(() => {
    const bySeason: Record<number, string[]> = {};
    const seen = new Map<number, Set<string>>();
    for (const episode of episodes ?? []) {
      for (const s of episode.subtitles) {
        if (s.path) {
          if (!seen.has(episode.season)) {
            seen.set(episode.season, new Set());
          }
          seen.get(episode.season)!.add(s.code2);
        }
      }
    }
    for (const [season, codes] of seen) {
      bySeason[season] = Array.from(codes).sort((a, b) => a.localeCompare(b));
    }
    return bySeason;
  }, [episodes]);

  // Only seasons that actually have a file on disk: offering an empty season
  // would just produce a guaranteed 404 bundle.
  const seasons = useMemo(
    () =>
      Array.from(
        new Set(
          (episodes ?? [])
            .filter((e) => e.subtitles.some((s) => s.path))
            .map((e) => e.season),
        ),
      ).sort((a, b) => a - b),
    [episodes],
  );

  const pluginEpisodeTargets = useMemo(
    () =>
      (episodes ?? [])
        .filter((e) => Boolean(e.path))
        .map((e) => ({
          id: e.sonarrEpisodeId,
          arrInstanceId: e.arr_instance_id,
          label: e.title,
        })),
    [episodes],
  );

  const onDrop = useCallback(
    (files: File[]) => {
      if (series && profile) {
        modals.openContextModal(SeriesUploadModal, {
          files,
          series,
        });
      } else {
        showNotification(
          notification.warn(
            "Cannot Upload Files",
            "series or language profile is not ready",
          ),
        );
      }
    },
    [modals, profile, series],
  );

  useDocumentTitle(
    `${series?.title ?? "Unknown Series"} - ${useAppTitle()} (Series)`,
  );

  const tableRef = useRef<TableInstance<Item.Episode> | null>(null);

  const [isAllRowExpanded, setIsAllRowExpanded] = useState(
    tableRef?.current?.getIsAllRowsExpanded(),
  );

  const openDropzone = useRef<VoidFunction>(null);

  if (isNaN(id) || (isFetched && !series)) {
    return <Navigate to={RouterNames.NotFound}></Navigate>;
  }

  return (
    <Container px={0} fluid>
      <nav aria-label="Breadcrumb">
        <Breadcrumbs mb="md" ml="xs">
          <Anchor component={Link} to="/series" size="sm">
            Series
          </Anchor>
          <Text size="sm" c="var(--bz-text-primary)" aria-current="page">
            {series?.title ?? "Loading..."}
          </Text>
        </Breadcrumbs>
      </nav>
      <QueryOverlay result={seriesQuery}>
        {canWrite && (
          <FullPageDropzone
            openRef={openDropzone}
            active={profile !== undefined}
            onDrop={onDrop}
          />
        )}
        <Toolbox wrapOnPhone>
          <Group gap="xs">
            {canManage && (
              <>
                <Toolbox.Button
                  icon={faSync}
                  disabled={!available || hasTask}
                  onClick={async () => {
                    if (series) {
                      await action({
                        action: "sync",
                        seriesid: series.sonarrSeriesId,
                        arr_instance_id: series.arr_instance_id,
                      });
                    }
                  }}
                >
                  Sync
                </Toolbox.Button>
                <Toolbox.Button
                  icon={faSearch}
                  onClick={async () => {
                    if (series) {
                      await action({
                        action: "search-missing",
                        seriesid: series.sonarrSeriesId,
                        arr_instance_id: series.arr_instance_id,
                      });
                    }
                  }}
                  disabled={
                    series === undefined ||
                    series.episodeFileCount === 0 ||
                    series.profileId === null ||
                    !available
                  }
                  loading={hasTask}
                >
                  Search
                </Toolbox.Button>
              </>
            )}
            {canWrite && (
              <>
                <Toolbox.Button
                  icon={faLayerGroup}
                  disabled={seriesAvailableLangs.length < 2}
                  onClick={() => {
                    if (series) {
                      modals.openContextModal(CombineModal, {
                        scope: {
                          kind: "series",
                          seriesId: series.sonarrSeriesId,
                          arrInstanceId: series.arr_instance_id ?? undefined,
                        },
                        availableLanguages: seriesAvailableLangs,
                      });
                    }
                  }}
                >
                  Combine across series
                </Toolbox.Button>
                <Toolbox.Button
                  disabled={
                    series === undefined ||
                    series.episodeFileCount === 0 ||
                    !available ||
                    hasTask
                  }
                  icon={faBriefcase}
                  onClick={() => {
                    if (episodes) {
                      modals.openContextModal(SubtitleToolsModal, {
                        payload: episodes,
                      });
                    }
                  }}
                >
                  Mass Edit
                </Toolbox.Button>
                <Toolbox.Button
                  disabled={
                    series === undefined ||
                    series.episodeFileCount === 0 ||
                    series.profileId === null ||
                    !available ||
                    hasTask
                  }
                  icon={faCloudUploadAlt}
                  onClick={() => openDropzone.current?.()}
                >
                  Upload
                </Toolbox.Button>
              </>
            )}
            <Toolbox.Button
              disabled={
                series === undefined ||
                !available ||
                downloadableLangs.length === 0
              }
              icon={faDownload}
              onClick={() => {
                if (series) {
                  modals.openContextModal(SubtitleDownloadModal, {
                    scope: {
                      kind: "series",
                      seriesId: series.sonarrSeriesId,
                      arrInstanceId: series.arr_instance_id ?? undefined,
                      seasons,
                      languagesBySeason,
                    },
                    availableLanguages: downloadableLangs,
                  });
                }
              }}
            >
              Download
            </Toolbox.Button>
            {series && (
              <>
                {canWrite && (
                  <PluginMediaActionsMenu
                    mediaType="episode"
                    targets={pluginEpisodeTargets}
                    itemLabel={series.title}
                    scopeLabel="episodes"
                    variant="toolbox"
                    disabled={hasTask || !available}
                  />
                )}
                <PlayOnMenu
                  mediaType="series"
                  id={series.id}
                  itemLabel={series.title}
                  variant="toolbox"
                />
              </>
            )}
          </Group>
          <Group gap="xs">
            <Toolbox.Button
              icon={
                isAllRowExpanded ? faCircleChevronRight : faCircleChevronDown
              }
              onClick={() => {
                tableRef.current?.toggleAllRowsExpanded();
              }}
            >
              {isAllRowExpanded ? "Collapse All" : "Expand All"}
            </Toolbox.Button>
            {canManage && (
              <Menu shadow="md" width={200}>
                <Menu.Target>
                  <div>
                    <Toolbox.Button icon={faEllipsisVertical}>
                      More
                    </Toolbox.Button>
                  </div>
                </Menu.Target>
                <Menu.Dropdown>
                  <Menu.Item
                    leftSection={
                      <FontAwesomeIcon icon={faHardDrive} size="sm" />
                    }
                    disabled={!available || hasTask}
                    onClick={() => {
                      if (series) {
                        // Queued as a backend job: the request returns at once and the
                        // scan reports through the jobs drawer. HTTP errors are
                        // already reported by the API client.
                        action({
                          action: "scan-disk",
                          seriesid: series.sonarrSeriesId,
                          arr_instance_id: series.arr_instance_id,
                        }).catch(() => undefined);
                      }
                    }}
                  >
                    Scan Disk
                  </Menu.Item>
                  <Menu.Item
                    leftSection={<FontAwesomeIcon icon={faWrench} size="sm" />}
                    disabled={hasTask}
                    onClick={() => {
                      if (series) {
                        modals.openContextModal(
                          ItemEditModal,
                          {
                            item: series,
                            mutation,
                          },
                          { title: series.title },
                        );
                      }
                    }}
                  >
                    Edit Series
                  </Menu.Item>
                </Menu.Dropdown>
              </Menu>
            )}
          </Group>
        </Toolbox>
        <Stack>
          <ItemOverview item={series ?? null} details={details}></ItemOverview>
          <QueryOverlay result={episodesQuery}>
            <Table
              ref={tableRef}
              episodes={episodes ?? null}
              history={episodesHistory}
              profile={profile}
              seriesWhisperFallback={series?.whisper_fallback}
              disabled={hasTask || !series || series.profileId === null}
              canWrite={canWrite}
              canManage={canManage}
              canTranslate={canTranslate}
              onAllRowsExpandedChanged={setIsAllRowExpanded}
            ></Table>
          </QueryOverlay>
          {series && (
            <PluginMediaPanels
              mediaType="series"
              itemId={series.sonarrSeriesId}
              arrInstanceId={series.arr_instance_id}
            />
          )}
        </Stack>
      </QueryOverlay>
    </Container>
  );
};

export default SeriesEpisodesView;

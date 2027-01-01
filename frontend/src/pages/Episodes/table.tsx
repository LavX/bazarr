import React, {
  createContext,
  forwardRef,
  useCallback,
  useContext,
  useEffect,
  useMemo,
} from "react";
import { Badge, Group, Popover, Text, Tooltip } from "@mantine/core";
import { faBookmark as farBookmark } from "@fortawesome/free-regular-svg-icons";
import {
  faBan,
  faBookmark,
  faHistory,
  faLayerGroup,
  faMagnifyingGlass,
  faMicrophone,
  faRotate,
  faSliders,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  CellContext,
  ColumnDef,
  Row,
  Table as TableInstance,
} from "@tanstack/react-table";
import {
  useDownloadEpisodeSubtitles,
  useEmbeddedHiddenTracks,
  useEpisodeForcedSearch,
  useEpisodesProvider,
  useUiSettings,
} from "@/apis/hooks";
import { useShowOnlyDesired } from "@/apis/hooks/site";
import { Action, GroupTable } from "@/components";
import { AudioList } from "@/components/bazarr";
import { CombineModal } from "@/components/forms/CombineForm";
import { WhisperOverrideModal } from "@/components/forms/WhisperOverrideForm";
import { WhisperTranscribeModal } from "@/components/forms/WhisperTranscribeForm";
import HiddenTracks from "@/components/HiddenTracks";
import { EpisodeHistoryModal } from "@/components/modals";
import { EpisodeSearchModal } from "@/components/modals/ManualSearchModal";
import PlayOnMenu from "@/components/PlayOnMenu";
import PluginMediaActionsMenu from "@/components/PluginMediaActionsMenu";
import { PluginMediaPanelsActionButton } from "@/components/PluginMediaPanelsModal";
import TextPopover from "@/components/TextPopover";
import { useModals } from "@/modules/modals";
import { filterSubtitleBy } from "@/utilities";
import {
  canForceDuplicateSearch,
  episodeCode,
  wantedLanguagesForAudio,
} from "@/utilities/episodes";
import { useProfileItemsToLanguages } from "@/utilities/languages";
import {
  buildSubtitleLanguageKey,
  isCombinedOutputSubtitle,
  isSyncOutputSubtitle,
} from "@/utilities/subtitles";
import { sortHistoryNewestFirst } from "@/utilities/time";
import { Subtitle, SubtitleScoreInfo } from "./components";

/**
 * How many subtitle badges an episode row draws before the rest go behind a
 * count.
 *
 * A release can carry several dozen embedded tracks and Apple TV+ WEB-DLs run
 * past eighty, and the row used to draw every one of them in a single
 * nowrap line. Flex items shrink, so past a certain count each badge was
 * squeezed below the width of its own label and the column read as a row of
 * single letters that pushed the table wider than its container.
 *
 * Wrapping alone keeps them legible but lets one episode own the page, so the
 * row wraps up to this many and the remainder moves behind a count that opens.
 */
const MAX_CELL_SUBTITLES = 12;

function SubtitlesOverflow({
  count,
  children,
}: {
  count: number;
  children: React.ReactNode;
}) {
  return (
    <Popover position="bottom-start" withArrow shadow="md" withinPortal>
      <Popover.Target>
        <Badge
          variant="light"
          color="gray"
          style={{ cursor: "pointer", flexShrink: 0 }}
          aria-label={`Show the ${count} further subtitles on this episode`}
        >
          +{count}
        </Badge>
      </Popover.Target>
      <Popover.Dropdown>
        <Group gap="xs" wrap="wrap" maw={420}>
          {children}
        </Group>
      </Popover.Dropdown>
    </Popover>
  );
}
import tableStyles from "@/components/tables/BaseTable.module.scss";

interface Props {
  episodes: Item.Episode[] | null;
  // Whole-series episode history (one request per detail page); used to show a
  // match score inside each downloaded/embedded subtitle badge.
  history?: History.Episode[];
  disabled?: boolean;
  profile?: Language.Profile;
  seriesWhisperFallback?: boolean | null;
  canWrite?: boolean;
  canManage?: boolean;
  canTranslate?: boolean;
  onAllRowsExpandedChanged: (isAllRowsExpanded: boolean) => void;
}

// History stores a single hi-priority modifier: forced is dropped when hi is
// set. Match that for history lookups. Mirrors the movie detail table.
function buildHistoryLanguageKey(sub: {
  code2: string;
  hi?: boolean;
  forced?: boolean;
}): string {
  if (sub.hi) return `${sub.code2}:hi`;
  if (sub.forced) return `${sub.code2}:forced`;
  return sub.code2;
}

// An Embedded Source row records a forced and HI track as forced, so a track
// with both flags is looked up under that key first. The HI key follows for the
// rows an older version wrote.
function embeddedHistoryLanguageKeys(sub: {
  code2: string;
  hi?: boolean;
  forced?: boolean;
}): string[] {
  return sub.hi && sub.forced
    ? [`${sub.code2}:forced`, `${sub.code2}:hi`]
    : [buildHistoryLanguageKey(sub)];
}

function scoreInfoFromHistory(
  record: History.Episode | undefined,
): SubtitleScoreInfo | undefined {
  if (!record?.score) return undefined;
  return {
    score: record.score,
    provider: record.provider,
    matches: record.matches,
    notMatches: record.dont_matches,
  };
}

// What the cells read from the table. The cells and the columns live at module
// scope and take these from here: a cell component declared inside the
// table's render is a new component type on every render, so each refetch
// remounted every cell and closed any badge menu an episode had open, even on
// an episode whose own subtitles had not changed.
interface EpisodesTableValue {
  disabled?: boolean;
  canWrite: boolean;
  canManage: boolean;
  canTranslate: boolean;
  // "Treat Embedded Subtitles as Downloaded". The duplicate search is offered
  // only while it is on.
  embeddedAsDownloaded: boolean;
  // Every episode's disclosure asks with this same list, so the page makes
  // one request for all of them.
  episodeIds: number[];
  onlyDesired: boolean;
  profileItems: ReturnType<typeof useProfileItemsToLanguages>;
  // The raw profile: its items carry the audio rules the languages above lack.
  profile?: Language.Profile;
  seriesWhisperFallback?: boolean | null;
  historyMap: Map<string, History.Episode>;
  // The manual score (action 9) of a file that no newer record replaced.
  manualScoreMap: Map<string, History.Episode>;
  // general.local_subtitle_score: the percentage a hand upload or a file with
  // no history record is scored at, 0 for none. The subtitle lists use it too.
  localScore: number;
  embeddedScoreMap: Map<string, History.Episode>;
  download: (item: Item.Episode, result: SearchResultType) => Promise<void>;
}

const EpisodesTableContext = createContext<EpisodesTableValue | null>(null);

function useEpisodesTable(): EpisodesTableValue {
  const value = useContext(EpisodesTableContext);
  if (value === null) {
    throw new Error("Episode cells render only inside the episodes table");
  }
  return value;
}

const SubtitlesCell = React.memo(({ row }: { row: Row<Item.Episode> }) => {
  const episode = row.original;
  const {
    disabled,
    canWrite,
    canTranslate,
    episodeIds,
    onlyDesired,
    profile,
    profileItems,
    historyMap,
    manualScoreMap,
    localScore,
    embeddedScoreMap,
  } = useEpisodesTable();
  const seriesId = episode.sonarrSeriesId;

  const elements = useMemo(() => {
    const episodeId = episode.sonarrEpisodeId;

    // Match score for a subtitle, from this episode's history: file rows
    // by path, embedded tracks by language key.
    const scoreFor = (val: Subtitle): SubtitleScoreInfo | undefined => {
      if (!val.path) {
        for (const key of embeddedHistoryLanguageKeys(val)) {
          const record = embeddedScoreMap.get(
            JSON.stringify([episode.id, key]),
          );
          if (record) return scoreInfoFromHistory(record);
        }
        return undefined;
      }
      const key = JSON.stringify([episode.id, val.path]);
      const record = historyMap.get(key);
      const base =
        record && [1, 2, 3, 8].includes(record.action)
          ? scoreInfoFromHistory(record)
          : record && record.action === 6 && record.score
            ? { score: record.score }
            : undefined;
      // A pinned score replaces the one the file came with and keeps the rest.
      const manual = manualScoreMap.get(key);
      if (manual?.score) return { ...base, score: manual.score };
      if (base) return base;
      // A hand upload and a file with no history record take the local score,
      // as in the subtitle lists. 0 leaves them unscored.
      if ((record === undefined || record.action === 4) && localScore > 0) {
        return { score: `${localScore}%` };
      }
      return undefined;
    };

    // The API does not expose embedded track ids. Distinguish repeated tracks
    // by their occurrence within a language, keeping file keys independent of
    // the order of other subtitles.
    const occurrences = new Map<string, number>();
    const subtitleKey = (val: Subtitle, kind: string) => {
      const identity = [
        episode.id,
        kind,
        val.path || buildSubtitleLanguageKey(val),
      ];
      const key = JSON.stringify(identity);
      const occurrence = occurrences.get(key) ?? 0;
      occurrences.set(key, occurrence + 1);
      return JSON.stringify([...identity, occurrence]);
    };

    const missing = episode.missing_subtitles.map((val) => (
      <Subtitle
        missing
        key={subtitleKey(val, "missing")}
        seriesId={seriesId}
        episodeId={episodeId}
        localEpisodeId={episode.id}
        arrInstanceId={episode.arr_instance_id}
        subtitle={val}
        availableSubtitles={episode.subtitles}
        episode={episode}
        profileId={profile?.profileId ?? null}
        readOnly={!canWrite}
        canTranslate={canTranslate}
      ></Subtitle>
    ));

    let filteredSubtitles = episode.subtitles;
    if (onlyDesired) {
      filteredSubtitles = filterSubtitleBy(filteredSubtitles, profileItems);
    }

    // Files before tracks. A release can carry several dozen embedded
    // tracks and a handful of files, and the files are the ones a reader
    // can act on, so they must not be the ones an overflow cuts off.
    const files = filteredSubtitles.filter((val) => val.path);
    const embedded = filteredSubtitles.filter((val) => !val.path);

    const render = (val: Subtitle, kind: string) => (
      <Subtitle
        key={subtitleKey(val, kind)}
        seriesId={seriesId}
        episodeId={episodeId}
        localEpisodeId={episode.id}
        arrInstanceId={episode.arr_instance_id}
        subtitle={val}
        availableSubtitles={episode.subtitles}
        scoreInfo={scoreFor(val)}
        readOnly={!canWrite}
        canTranslate={canTranslate}
      ></Subtitle>
    );

    return [
      ...missing,
      ...files.map((val) => render(val, "file")),
      ...embedded.map((val) => render(val, "embedded")),
    ];
  }, [
    episode,
    seriesId,
    onlyDesired,
    profile?.profileId,
    profileItems,
    historyMap,
    manualScoreMap,
    localScore,
    embeddedScoreMap,
    canWrite,
    canTranslate,
  ]);

  const visible = elements.slice(0, MAX_CELL_SUBTITLES);
  const overflow = elements.length - visible.length;

  return (
    <Group gap="xs" wrap="wrap">
      {visible}
      {overflow > 0 && (
        <SubtitlesOverflow count={overflow}>
          {elements.slice(MAX_CELL_SUBTITLES)}
        </SubtitlesOverflow>
      )}
      <HiddenTracks
        mediaType="episode"
        mediaId={episode.id}
        batchIds={episodeIds}
        disabled={disabled || !canWrite}
      />
      {/* Shown whatever the setting and the tracks are now, so a flag set
          earlier never hides. */}
      {episode.forced_search_pending && (
        // Focusable so a keyboard or a tap opens the explanation too.
        <Tooltip
          multiline
          w={260}
          events={{ hover: true, focus: true, touch: true }}
          label="The next wanted search ignores this episode's embedded subtitles and looks for external ones."
        >
          <Badge variant="light" color="yellow" tabIndex={0}>
            Duplicate search pending
          </Badge>
        </Tooltip>
      )}
      {episode.whisper_fallback !== null &&
        episode.whisper_fallback !== undefined && (
          <Badge
            variant="light"
            color={episode.whisper_fallback ? "teal" : "gray"}
          >
            WhisperAI:{" "}
            {episode.whisper_fallback ? "Always Allow" : "Never Allow"}
          </Badge>
        )}
    </Group>
  );
});

const ActionsCell = ({ episode }: { episode: Item.Episode }) => {
  const {
    disabled,
    canWrite,
    canManage,
    download,
    embeddedAsDownloaded,
    episodeIds,
    profile,
    seriesWhisperFallback,
  } = useEpisodesTable();
  const modals = useModals();
  const { set: setForcedSearch, clear: clearForcedSearch } =
    useEpisodeForcedSearch();
  // The same request the hidden-tracks disclosures make, so it costs nothing
  // extra.
  const { data: hiddenTracks } = useEmbeddedHiddenTracks("episode", episodeIds);
  const pending = episode.forced_search_pending === true;
  const canForce = canForceDuplicateSearch({
    embeddedAsDownloaded,
    // Only the languages the audio rules keep, as the search itself does.
    wantedLanguages: wantedLanguagesForAudio(
      profile?.items ?? [],
      episode.audio_language ?? [],
    ),
    subtitles: episode.subtitles ?? [],
    hiddenLanguages: (hiddenTracks?.get(episode.id) ?? []).map(
      (track) => track.code2,
    ),
  });
  const forcedSearchParams = {
    seriesId: episode.sonarrSeriesId,
    episodeId: episode.sonarrEpisodeId,
    arrInstanceId: episode.arr_instance_id ?? undefined,
  };

  const episodeAvailableLangs = Array.from(
    new Set(
      (episode.subtitles ?? [])
        .filter(
          (s) =>
            s.path && !isSyncOutputSubtitle(s) && !isCombinedOutputSubtitle(s),
        )
        .map((s) => s.code2),
    ),
  );
  return (
    <Group gap="xs" wrap="nowrap">
      {canWrite && (
        <>
          <Action
            label="Manual Search"
            disabled={disabled}
            className={tableStyles.actionIcon}
            onClick={() => {
              modals.openContextModal(EpisodeSearchModal, {
                item: episode,
                download,
                query: useEpisodesProvider,
              });
            }}
            icon={faMagnifyingGlass}
          ></Action>
          <Action
            label="Combine Subtitles"
            disabled={disabled || episodeAvailableLangs.length < 2}
            className={tableStyles.actionIcon}
            onClick={() => {
              modals.openContextModal(CombineModal, {
                scope: {
                  kind: "episode",
                  episodeId: episode.sonarrEpisodeId,
                  arrInstanceId: episode.arr_instance_id ?? undefined,
                },
                availableLanguages: episodeAvailableLangs,
              });
            }}
            icon={faLayerGroup}
          ></Action>
        </>
      )}
      <Action
        label="History"
        disabled={disabled}
        className={tableStyles.actionIcon}
        onClick={() => {
          modals.openContextModal(
            EpisodeHistoryModal,
            {
              episode,
            },
            {
              title: `History - ${episode.title}`,
            },
          );
        }}
        icon={faHistory}
      ></Action>
      {canWrite &&
        (pending ? (
          <Action
            label="Clear duplicate search"
            disabled={disabled}
            isLoading={clearForcedSearch.isPending}
            className={tableStyles.actionIcon}
            onClick={() => clearForcedSearch.mutate(forcedSearchParams)}
            icon={faBan}
          ></Action>
        ) : (
          canForce && (
            <Action
              label="Force duplicate search"
              disabled={disabled}
              isLoading={setForcedSearch.isPending}
              className={tableStyles.actionIcon}
              onClick={() => {
                modals.openConfirmModal({
                  title: "Search again for this episode?",
                  size: "lg",
                  children: (
                    <Text size="sm">
                      The next wanted search, Search All or series Search will
                      ignore the embedded subtitles on this episode and look for
                      external ones in your profile languages. A download can
                      replace an external file of the same language. The
                      embedded tracks are not changed.
                    </Text>
                  ),
                  labels: { confirm: "Search again", cancel: "Cancel" },
                  onConfirm: () => setForcedSearch.mutate(forcedSearchParams),
                });
              }}
              icon={faRotate}
            ></Action>
          )
        ))}
      {canManage && (
        <Action
          label="WhisperAI Rule"
          disabled={disabled}
          className={tableStyles.actionIcon}
          onClick={() => {
            modals.openContextModal(WhisperOverrideModal, {
              target: {
                kind: "episode",
                id: episode.id,
                arrInstanceId: episode.arr_instance_id ?? undefined,
                title: `${episodeCode(episode.season, episode.episode)} ${episode.title}`,
                whisperFallback: episode.whisper_fallback,
                effectiveWhisperFallback: episode.effective_whisper_fallback,
                seriesWhisperFallback,
              },
            });
          }}
          icon={faSliders}
        ></Action>
      )}
      {canWrite && (
        <>
          <Action
            label="Transcribe with WhisperAI"
            disabled={disabled}
            className={tableStyles.actionIcon}
            onClick={() => {
              modals.openContextModal(WhisperTranscribeModal, {
                target: {
                  kind: "episode",
                  seriesId: episode.sonarrSeriesId,
                  episodeId: episode.sonarrEpisodeId,
                  arrInstanceId: episode.arr_instance_id ?? undefined,
                  title: `${episodeCode(episode.season, episode.episode)} ${episode.title}`,
                  profileId: profile?.profileId ?? null,
                },
              });
            }}
            icon={faMicrophone}
          ></Action>
          <PluginMediaActionsMenu
            mediaType="episode"
            id={episode.sonarrEpisodeId}
            arrInstanceId={episode.arr_instance_id}
            itemLabel={episodeCode(episode.season, episode.episode)}
            variant="action"
            disabled={disabled}
            className={tableStyles.actionIcon}
          />
        </>
      )}
      <PluginMediaPanelsActionButton
        mediaType="episode"
        itemId={episode.sonarrEpisodeId}
        arrInstanceId={episode.arr_instance_id}
        title={episode.title || "Episode"}
        disabled={!episode.path}
        className={tableStyles.actionIcon}
      />
    </Group>
  );
};

// Play on, defined once with the other cells. A cell created inside a render is
// a new component type on every render, so a menu open in it would be unmounted
// under the user.
const EpisodePlayCell = ({ row }: CellContext<Item.Episode, unknown>) => (
  <PlayOnMenu
    mediaType="episode"
    id={row.original.id}
    itemLabel={episodeCode(row.original.season, row.original.episode)}
    variant="action"
    className={tableStyles.actionIcon}
  />
);

const columns: ColumnDef<Item.Episode>[] = [
  {
    id: "monitored",
    cell: ({
      row: {
        original: { monitored },
      },
    }) => {
      return (
        <Tooltip
          label={monitored ? "Monitored in Sonarr" : "Unmonitored in Sonarr"}
        >
          <FontAwesomeIcon icon={monitored ? faBookmark : farBookmark} />
        </Tooltip>
      );
    },
  },
  {
    header: "",
    accessorKey: "season",
    cell: ({
      row: {
        original: { season },
      },
    }) => {
      return <Text span>Season {season}</Text>;
    },
  },
  {
    header: "Episode",
    accessorKey: "episode",
    cell: ({
      row: {
        original: { episode },
      },
    }) => {
      return <span className={tableStyles.episodeNumber}>{episode}</span>;
    },
  },
  {
    header: "Title",
    accessorKey: "title",
    cell: ({
      row: {
        original: { sceneName, title },
      },
    }) => {
      return (
        <TextPopover text={sceneName}>
          <Text className={`table-primary ${tableStyles.episodeTitle}`}>
            {title}
          </Text>
        </TextPopover>
      );
    },
  },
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
    header: "Subtitles",
    accessorKey: "missing_subtitles",
    cell: SubtitlesCell,
  },
  {
    header: "Actions",
    cell: ({ row: { original } }) => <ActionsCell episode={original} />,
  },
  { id: "play", cell: EpisodePlayCell },
];

// The local episode id, so a row keeps its id, and its mounted cells, when an
// episode sorted before it is added or removed. The default is the position
// in the list.
const getEpisodeRowId = (episode: Item.Episode) => String(episode.id);

const Table = forwardRef<TableInstance<Item.Episode> | null, Props>(
  (
    {
      episodes,
      history,
      profile,
      seriesWhisperFallback,
      disabled,
      canWrite = true,
      canManage = true,
      canTranslate = true,
      onAllRowsExpandedChanged,
    },
    ref,
  ) => {
    const onlyDesired = useShowOnlyDesired();

    const orderedHistory = useMemo(
      () => sortHistoryNewestFirst(history),
      [history],
    );

    // Score for a downloaded subtitle: keyed by (episode local id, file path)
    // from the newest file mutation, including replacements and deletions.
    // An extraction from an embedded track (8) writes a new file too, and its
    // score is the track's.
    const historyMap = useMemo(() => {
      const map = new Map<string, History.Episode>();
      orderedHistory.forEach((h) => {
        if (!h.subtitles_path) return;
        if ([0, 1, 2, 3, 4, 6, 8].includes(h.action)) {
          const key = JSON.stringify([h.id, h.subtitles_path]);
          if (!map.has(key)) map.set(key, h);
        }
      });
      return map;
    }, [orderedHistory]);

    // A pinned score (action 9) applies to a file until a newer record puts a
    // different file at the path: keyed like historyMap, newest first.
    const manualScoreMap = useMemo(() => {
      const map = new Map<string, History.Episode>();
      const settled = new Set<string>();
      orderedHistory.forEach((h) => {
        if (!h.subtitles_path) return;
        const key = JSON.stringify([h.id, h.subtitles_path]);
        if (h.action === 9) {
          if (!settled.has(key) && !map.has(key)) map.set(key, h);
        } else if ([0, 1, 2, 3, 4, 6, 8].includes(h.action)) {
          settled.add(key);
        }
      });
      return map;
    }, [orderedHistory]);

    // Score for an embedded track: keyed by (episode local id, language key)
    // from the "treat embedded as downloaded" action=7 records.
    const embeddedScoreMap = useMemo(() => {
      const map = new Map<string, History.Episode>();
      orderedHistory.forEach((h) => {
        if (h.action === 7 && h.language?.code2) {
          const key = JSON.stringify([
            h.id,
            buildHistoryLanguageKey(h.language),
          ]);
          if (!map.has(key)) map.set(key, h);
        }
      });
      return map;
    }, [orderedHistory]);

    const tableRef =
      ref as React.MutableRefObject<TableInstance<Item.Episode> | null>;

    const profileItems = useProfileItemsToLanguages(profile);

    const { mutateAsync } = useDownloadEpisodeSubtitles();

    const { data: settings } = useUiSettings();
    const embeddedAsDownloaded = settings?.general?.use_embedded_subs === true;
    const localScore = settings?.general?.local_subtitle_score ?? 0;

    const episodeIds = useMemo(
      () => (episodes ?? []).map((episode) => episode.id),
      [episodes],
    );

    const download = useCallback(
      async (item: Item.Episode, result: SearchResultType) => {
        const {
          language,
          hearing_impaired: hi,
          forced,
          provider,
          subtitle,
          original_format: originalFormat,
        } = result;
        const { sonarrSeriesId: seriesId, sonarrEpisodeId: episodeId } = item;

        await mutateAsync({
          seriesId,
          episodeId,
          // Scope the download to the episode's owning instance (#156); the
          // backend dual-uses the upstream ids + this to disambiguate.
          arrInstanceId: item.arr_instance_id,
          form: {
            language,
            hi,
            forced,
            provider,
            subtitle,
            // eslint-disable-next-line camelcase
            original_format: originalFormat,
          },
        });
      },
      [mutateAsync],
    );

    const maxSeason = useMemo(
      () =>
        episodes?.reduce<number>(
          (prev, curr) => Math.max(prev, curr.season),
          0,
        ) ?? 0,
      [episodes],
    );

    useEffect(() => {
      tableRef?.current?.setExpanded(() => ({ [`season:${maxSeason}`]: true }));
    }, [tableRef, maxSeason]);

    const tableValue = useMemo<EpisodesTableValue>(
      () => ({
        disabled,
        canWrite,
        canManage,
        canTranslate,
        embeddedAsDownloaded,
        episodeIds,
        onlyDesired,
        profileItems,
        profile,
        seriesWhisperFallback,
        historyMap,
        manualScoreMap,
        localScore,
        embeddedScoreMap,
        download,
      }),
      [
        disabled,
        canWrite,
        canManage,
        canTranslate,
        embeddedAsDownloaded,
        episodeIds,
        onlyDesired,
        profileItems,
        profile,
        seriesWhisperFallback,
        historyMap,
        manualScoreMap,
        localScore,
        embeddedScoreMap,
        download,
      ],
    );

    return (
      <EpisodesTableContext.Provider value={tableValue}>
        <GroupTable
          columns={columns}
          data={episodes ?? []}
          getRowId={getEpisodeRowId}
          instanceRef={tableRef}
          onAllRowsExpandedChanged={onAllRowsExpandedChanged}
          initialState={{
            sorting: [
              { id: "season", desc: true },
              { id: "episode", desc: true },
            ],
            grouping: ["season"],
          }}
          tableStyles={{ emptyText: "No Episode Found For This Series" }}
        ></GroupTable>
      </EpisodesTableContext.Provider>
    );
  },
);

export default Table;

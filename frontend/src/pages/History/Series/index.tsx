/* eslint-disable camelcase */
import { FunctionComponent, useEffect, useMemo, useState } from "react";
import { Link } from "react-router";
import { Anchor, Badge, Group, Switch, Text } from "@mantine/core";
import { faFileExcel } from "@fortawesome/free-solid-svg-icons";
import { CellContext, ColumnDef } from "@tanstack/react-table";
import {
  useEpisodeAddBlacklist,
  useEpisodeHistoryPagination,
  usePermissions,
} from "@/apis/hooks";
import { MutateAction } from "@/components/async";
import HistoryProvider from "@/components/bazarr/HistoryProvider";
import Language from "@/components/bazarr/Language";
import SourceBadge from "@/components/bazarr/SourceBadge";
import PlayOnMenu from "@/components/PlayOnMenu";
import StateIcon from "@/components/StateIcon";
import TextPopover from "@/components/TextPopover";
import {
  HistoryAction,
  historyAnchors,
  HistoryInfo,
  HistoryUpgrade,
} from "@/pages/History/HistoryCells";
import { HistoryOriginFilter } from "@/pages/History/HistoryOriginFilter";
import {
  useHistorySourcePresentation,
  useHistorySources,
} from "@/pages/History/sourceHistory";
import HistoryView from "@/pages/views/HistoryView";
import SourceFilter from "@/pages/views/SourceFilter";
import { episodeCodeOf } from "@/utilities/episodes";

// Defined once, so the columns being rebuilt never remount an open menu.
const EpisodePlayCell = ({
  row: { original },
}: CellContext<History.EpisodeRow, unknown>) =>
  original.origin === "source" ? null : (
    <PlayOnMenu
      mediaType="episode"
      id={original.id}
      itemLabel={`${original.seriesTitle} ${episodeCodeOf(original.episode_number)}`}
      variant="action"
    />
  );

const SeriesHistoryView: FunctionComponent = () => {
  const { can } = usePermissions();
  const canManage = can("library.manage");
  const addToBlacklist = useEpisodeAddBlacklist();
  const [includeEmbedded, setIncludeEmbedded] = useState(false);
  const [providerFilter, setProviderFilter] = useState<string | null>(null);
  const [originFilter, setOriginFilter] = useState<string | null>(null);
  const [knownProviders, setKnownProviders] = useState<string[]>([]);
  const sources = useHistorySources("sonarr");
  const historyOptions = useMemo(
    () => ({
      ...sources.options,
      ...(providerFilter ? { provider: providerFilter } : {}),
      ...(originFilter ? { origin: originFilter } : {}),
    }),
    [originFilter, providerFilter, sources.options],
  );
  const query = useEpisodeHistoryPagination(
    includeEmbedded,
    historyOptions,
    sources.enabled,
  );
  const {
    labels,
    nativeFallback,
    selected,
    query: presentedQuery,
  } = useHistorySourcePresentation(sources, query);
  const { names: arrNames, defaultId: defaultArr } = sources.arrOwners;
  const showBadge = !nativeFallback;
  const rows = presentedQuery.data?.data;
  useEffect(() => {
    if (!rows?.length) return;
    setKnownProviders((prev) => {
      const merged = new Set(prev);
      let changed = false;
      for (const row of rows) {
        if (row.provider && !merged.has(row.provider)) {
          merged.add(row.provider);
          changed = true;
        }
      }
      return changed ? Array.from(merged) : prev;
    });
  }, [rows]);
  const availableProviders = useMemo(
    () =>
      providerFilter && !knownProviders.includes(providerFilter)
        ? [...knownProviders, providerFilter]
        : knownProviders,
    [knownProviders, providerFilter],
  );
  const anchors = useMemo(() => historyAnchors(rows ?? []), [rows]);

  const columns = useMemo<ColumnDef<History.EpisodeRow>[]>(
    () => [
      {
        id: "action",
        cell: ({ row: { original } }) => <HistoryAction row={original} />,
      },
      {
        header: "Series",
        accessorKey: "seriesTitle",
        cell: ({ row: { original } }) => {
          if (original.origin === "source") return original.group_title;
          const { seriesTitle, series_id: seriesId } = original;
          const target = `/series/${seriesId}`;

          return (
            <Anchor className="table-primary" component={Link} to={target}>
              {seriesTitle}
            </Anchor>
          );
        },
      },
      {
        header: "Episode",
        accessorKey: "episode_number",
      },
      { id: "play", cell: EpisodePlayCell },
      {
        header: "Title",
        accessorKey: "episodeTitle",
        cell: ({ row: { original } }) => (
          <Text className="table-no-wrap">
            {original.origin === "source"
              ? original.item_title || original.video_path
              : original.episodeTitle}
          </Text>
        ),
      },
      ...(showBadge
        ? [
            {
              header: "Source",
              id: "source",
              cell: ({ row: { original } }) => (
                <SourceBadge
                  row={original}
                  labels={labels}
                  arrNames={arrNames}
                  defaultArr={defaultArr}
                  preferSnapshot={
                    original.origin === "source" && original.item_id === null
                  }
                />
              ),
            } satisfies ColumnDef<History.EpisodeRow>,
          ]
        : []),
      {
        header: "Language",
        accessorKey: "language",
        cell: ({
          row: {
            original: { language },
          },
        }) => {
          if (language) {
            return (
              <Badge>
                <Language.Text value={language} long></Language.Text>
              </Badge>
            );
          } else {
            return null;
          }
        },
      },
      {
        header: "Provider",
        accessorKey: "provider",
        cell: ({ row: { original } }) => (
          <HistoryProvider
            provider={original.provider}
            aiTranslated={original.ai_translated}
            machineTranslated={original.machine_translated}
            action={original.action}
          />
        ),
      },
      {
        header: "Score",
        accessorKey: "score",
      },
      {
        header: "Match",
        accessorKey: "matches",
        cell: (row) => {
          const { matches, dont_matches: dont } = row.row.original;
          if (matches.length || dont.length) {
            return (
              <StateIcon
                matches={matches}
                dont={dont}
                isHistory={true}
              ></StateIcon>
            );
          } else {
            return null;
          }
        },
      },
      {
        header: "Date",
        accessorKey: "timestamp",
        cell: ({
          row: {
            original: { timestamp, parsed_timestamp },
          },
        }) => {
          if (timestamp) {
            return (
              <TextPopover text={parsed_timestamp}>
                <Text>{timestamp}</Text>
              </TextPopover>
            );
          } else {
            return null;
          }
        },
      },
      {
        header: "Info",
        accessorKey: "description",
        cell: ({ row: { original } }) => <HistoryInfo row={original} />,
      },
      {
        header: "Upgradable",
        accessorKey: "upgradable",
        cell: ({ row: { original } }) => (
          <HistoryUpgrade row={original} anchors={anchors} />
        ),
      },
      {
        header: "Excluded",
        accessorKey: "blacklisted",
        cell: ({ row }) => {
          if (row.original.origin === "source" || !canManage) {
            return row.original.blacklisted ? (
              <Text size="sm">Excluded</Text>
            ) : null;
          }
          const {
            sonarrEpisodeId,
            sonarrSeriesId,
            provider,
            subs_id,
            language,
            subtitles_path,
            blacklisted,
            arr_instance_id,
          } = row.original;
          if (subs_id && provider && language) {
            return (
              <MutateAction
                label="Exclude"
                disabled={blacklisted}
                icon={faFileExcel}
                mutation={addToBlacklist}
                args={() => ({
                  seriesId: sonarrSeriesId,
                  episodeId: sonarrEpisodeId,
                  form: {
                    provider,
                    subs_id,
                    subtitles_path,
                    language: language.code2,
                    arr_instance_id,
                  },
                })}
              ></MutateAction>
            );
          } else {
            return null;
          }
        },
      },
    ],
    [
      canManage,
      addToBlacklist,
      anchors,
      arrNames,
      defaultArr,
      labels,
      showBadge,
    ],
  );

  return (
    <HistoryView
      name="Series"
      query={presentedQuery}
      columns={columns}
      toolbar={
        <Group justify="space-between" mb="xs" wrap="wrap">
          <HistoryOriginFilter
            mediaType="episode"
            providers={availableProviders}
            providerFilter={providerFilter}
            onProviderChange={setProviderFilter}
            originFilter={originFilter}
            onOriginChange={setOriginFilter}
          />
          <Group gap="sm">
            <SourceFilter
              labels={labels}
              value={selected}
              onChange={sources.onChange}
              includeSources={!nativeFallback}
              showSingleOwner={!sources.sourceOnly && labels.size > 0}
            />
            <Switch
              label="Show Embedded Source records"
              checked={includeEmbedded}
              onChange={(event) =>
                setIncludeEmbedded(event.currentTarget.checked)
              }
            ></Switch>
          </Group>
        </Group>
      }
    ></HistoryView>
  );
};

export default SeriesHistoryView;

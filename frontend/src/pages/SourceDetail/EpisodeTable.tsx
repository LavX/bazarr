import React, {
  createContext,
  CSSProperties,
  forwardRef,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import {
  Anchor,
  Badge,
  Group,
  List,
  MantineColor,
  Popover,
  Stack,
  Text,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import { faBookmark as farBookmark } from "@fortawesome/free-regular-svg-icons";
import {
  faBookmark,
  faEllipsisVertical,
  faHistory,
  faLayerGroup,
  faMagnifyingGlass,
  faMicrophone,
  faMinus,
  faPlus,
  faSliders,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  CellContext,
  ColumnDef,
  Row,
  Table as TableInstance,
} from "@tanstack/react-table";
import { useSystemSettings } from "@/apis/hooks";
import { useShowOnlyDesired } from "@/apis/hooks/site";
import { Action, GroupTable } from "@/components";
import { AudioList, CombinedSubtitleBadge } from "@/components/bazarr";
import Language from "@/components/bazarr/Language";
import { WhisperOverrideModal } from "@/components/forms/WhisperOverrideForm";
import { WhisperTranscribeModal } from "@/components/forms/WhisperTranscribeForm";
import HiddenTracks from "@/components/HiddenTracks";
import PlayOnMenu from "@/components/PlayOnMenu";
import { PluginMediaPanelsActionButton } from "@/components/PluginMediaPanelsModal";
import TextPopover from "@/components/TextPopover";
import { useModals } from "@/modules/modals";
import { BuildKey, filterSubtitleBy } from "@/utilities";
import { episodeCode } from "@/utilities/episodes";
import {
  useLanguageProfileBy,
  useProfileItemsToLanguages,
} from "@/utilities/languages";
import {
  buildSubtitleLanguageKey,
  describeEmbeddedTrack,
  getSyncEngineLabel,
  isCombinedOutputSubtitle,
  isSyncOutputSubtitle,
} from "@/utilities/subtitles";
import {
  type SourceGroup,
  type SourceGroupHistoryRow,
  type SourceItem,
  sourceItemHasFile,
  useSourceOwnerAvailable,
} from "./api";
import { SourceManualSearchModal } from "./forms";
import { SourceHistoryModal } from "./History";
import {
  type OpenSourceEditor,
  SourceMissingSubtitleMenu,
  SourceSubtitleMenu,
  useSourceCombineAction,
} from "./SubtitleActions";
import tableStyles from "@/components/tables/BaseTable.module.scss";

const MAX_CELL_SUBTITLES = 12;

interface SubtitleScoreInfo {
  score?: string;
  provider?: string;
  matches?: string[];
  notMatches?: string[];
}

function scoreBandColor(pct: number): MantineColor {
  if (pct >= 90) return "green";
  return pct >= 70 ? "yellow" : "red";
}

function buildHistoryLanguageKey(sub: {
  code2: string;
  hi?: boolean;
  forced?: boolean;
}): string {
  if (sub.hi) return `${sub.code2}:hi`;
  if (sub.forced) return `${sub.code2}:forced`;
  return sub.code2;
}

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
  record: SourceGroupHistoryRow | undefined,
): SubtitleScoreInfo | undefined {
  if (!record?.score) return undefined;
  return {
    score: record.score,
    provider: record.provider ?? undefined,
    matches: record.matches,
    notMatches: record.dont_matches,
  };
}

function toAudioLanguages(
  raw: (string | Language.Info | null)[] | undefined,
): Language.Info[] {
  if (!raw || raw.length === 0) return [];
  const result: Language.Info[] = [];
  for (const entry of raw) {
    if (!entry) continue;
    if (typeof entry === "string") {
      const name = entry.trim();
      if (name) {
        result.push({ code2: name.toLowerCase(), name });
      }
    } else if (entry.name) {
      result.push(entry);
    }
  }
  return result;
}

function formatEpisodeLabel(episode: SourceItem): string {
  if (episode.season != null && episode.episode != null) {
    return `${episodeCode(episode.season, episode.episode)} ${episode.title}`;
  }
  return episode.title;
}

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
          aria-label={`Show the ${count} further subtitles`}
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

function ScoreTooltipLabel({
  score,
  provider,
  source,
  matches,
  notMatches,
}: {
  score: string;
  provider?: string;
  source: string;
  matches: string[];
  notMatches: string[];
}) {
  return (
    <Stack gap={6}>
      <Text size="sm" fw={700}>
        Score: {score}
      </Text>
      {provider && <Text size="sm">Provider: {provider}</Text>}
      <Text size="sm" c="dimmed">
        {source}
      </Text>
      {(matches.length > 0 || notMatches.length > 0) && (
        <Group align="flex-start" justify="left" gap="xl" wrap="nowrap" grow>
          <Stack align="flex-start" gap={2}>
            <Text size="sm" c="green">
              <FontAwesomeIcon icon={faPlus} /> Matching
            </Text>
            <List size="sm" c="green">
              {matches.map((v, idx) => (
                <List.Item key={BuildKey(idx, v, "match")}>{v}</List.Item>
              ))}
            </List>
          </Stack>
          <Stack align="flex-start" gap={2}>
            <Text size="sm" c="yellow">
              <FontAwesomeIcon icon={faMinus} /> Not matching
            </Text>
            <List size="sm" c="yellow">
              {notMatches.map((v, idx) => (
                <List.Item key={BuildKey(idx, v, "miss")}>{v}</List.Item>
              ))}
            </List>
          </Stack>
        </Group>
      )}
    </Stack>
  );
}

interface SourceEpisodesTableValue {
  group: SourceGroup;
  available: boolean;
  onlyDesired: boolean;
  itemIds: number[];
  localScore: number;
  historyMap: Map<string, SourceGroupHistoryRow>;
  manualScoreMap: Map<string, SourceGroupHistoryRow>;
  embeddedScoreMap: Map<string, SourceGroupHistoryRow>;
  openEditor: OpenSourceEditor;
  onOpenEpisode: (episode: SourceItem) => void;
}

const SourceEpisodesTableContext =
  createContext<SourceEpisodesTableValue | null>(null);

function useSourceEpisodesTable(): SourceEpisodesTableValue {
  const value = useContext(SourceEpisodesTableContext);
  if (value === null) {
    throw new Error(
      "Source episode cells render only inside SourceEpisodeTable",
    );
  }
  return value;
}

function resolvePillAppearance(
  scoreInfo: SubtitleScoreInfo | undefined,
  isEmbedded: boolean,
  opened: boolean,
): {
  validPct: number | undefined;
  scored: boolean;
  variant: MantineColor | undefined;
  scoreStyle: CSSProperties;
} {
  const scorePct = scoreInfo?.score ? parseFloat(scoreInfo.score) : undefined;
  const validPct =
    scorePct !== undefined && !Number.isNaN(scorePct) ? scorePct : undefined;
  const scoreColor =
    validPct === undefined ? undefined : scoreBandColor(validPct);
  const scored = scoreColor !== undefined;

  let variant: MantineColor | undefined;
  if (opened) {
    variant = "highlight";
  } else if (scored) {
    variant = "light";
  } else if (isEmbedded) {
    variant = "disabled";
  }

  const scoreStyle: CSSProperties =
    scored && !opened
      ? {
          color: `var(--mantine-color-${scoreColor}-light-color)`,
          backgroundColor: `var(--mantine-color-${scoreColor}-light)`,
          border: "1px solid transparent",
        }
      : {};

  return { validPct, scored, variant, scoreStyle };
}

function resolveSubtitleScore(
  itemId: number,
  subtitle: Subtitle,
  historyMap: Map<string, SourceGroupHistoryRow>,
  manualScoreMap: Map<string, SourceGroupHistoryRow>,
  embeddedScoreMap: Map<string, SourceGroupHistoryRow>,
  localScore: number,
): SubtitleScoreInfo | undefined {
  if (!subtitle.path) {
    for (const key of embeddedHistoryLanguageKeys(subtitle)) {
      const record = embeddedScoreMap.get(JSON.stringify([itemId, key]));
      if (record) return scoreInfoFromHistory(record);
    }
    return undefined;
  }
  const key = JSON.stringify([itemId, subtitle.path]);
  const record = historyMap.get(key);
  const base =
    record && [1, 2, 3, 8].includes(record.action)
      ? scoreInfoFromHistory(record)
      : record && record.action === 6 && record.score
        ? { score: record.score }
        : undefined;
  const manual = manualScoreMap.get(key);
  if (manual?.score) return { ...base, score: manual.score };
  if (base) return base;
  if ((record === undefined || record.action === 4) && localScore > 0) {
    return { score: `${localScore}%` };
  }
  return undefined;
}

function makeSubtitleKeyGenerator(itemId: number) {
  const occurrences = new Map<string, number>();
  return (val: Language.Info & { path?: string | null }, kind: string) => {
    const identity = [
      itemId,
      kind,
      val.path ||
        buildSubtitleLanguageKey({
          ...val,
          hi: Boolean(val.hi),
          forced: Boolean(val.forced),
          path: val.path ?? null,
        }),
    ];
    const key = JSON.stringify(identity);
    const occurrence = occurrences.get(key) ?? 0;
    occurrences.set(key, occurrence + 1);
    return JSON.stringify([...identity, occurrence]);
  };
}

function SourceSubtitlePill({
  episode,
  subtitle,
  scoreInfo,
  interactive,
  openEditor,
}: {
  episode: SourceItem;
  subtitle: Subtitle;
  scoreInfo?: SubtitleScoreInfo;
  interactive: boolean;
  openEditor: OpenSourceEditor;
}) {
  const [opened, setOpened] = useState(false);
  const isEmbedded = !subtitle.path;
  const combined = !isEmbedded && isCombinedOutputSubtitle(subtitle);

  if (combined) {
    const badge = (
      <UnstyledButton aria-label="Combined subtitle">
        <CombinedSubtitleBadge subtitle={subtitle} />
      </UnstyledButton>
    );
    return interactive ? (
      <SourceSubtitleMenu
        item={episode}
        subtitle={subtitle}
        openEditor={openEditor}
        target={badge}
        onOpenChange={setOpened}
      />
    ) : (
      badge
    );
  }

  const { validPct, scored, variant, scoreStyle } = resolvePillAppearance(
    scoreInfo,
    isEmbedded,
    opened,
  );
  const badgeTitle = isEmbedded
    ? describeEmbeddedTrack("Embedded in the video file", subtitle.codec)
    : `File: ${subtitle.path!.split(/[\\/]/).pop()}`;

  const languageBadge = (
    <Badge
      variant={variant}
      title={scored ? undefined : badgeTitle}
      style={{
        whiteSpace: "nowrap",
        flexShrink: 0,
        cursor: interactive ? "pointer" : undefined,
        ...scoreStyle,
      }}
    >
      <Language.Text value={subtitle} long={false} span />
      {scored ? ` ${validPct}%` : null}
    </Badge>
  );

  const badgeEl = (
    <Group gap={4} wrap="nowrap">
      {scored ? (
        <Tooltip
          multiline
          w={480}
          maw="90vw"
          withinPortal
          events={{ hover: true, focus: false, touch: true }}
          disabled={opened}
          label={
            <ScoreTooltipLabel
              score={scoreInfo!.score!}
              provider={scoreInfo!.provider}
              source={badgeTitle}
              matches={scoreInfo!.matches ?? []}
              notMatches={scoreInfo!.notMatches ?? []}
            />
          }
        >
          {languageBadge}
        </Tooltip>
      ) : (
        languageBadge
      )}
      {isSyncOutputSubtitle(subtitle) && (
        <Badge
          color="gray"
          size="xs"
          variant="light"
          style={{ whiteSpace: "nowrap" }}
        >
          {getSyncEngineLabel(subtitle.modifier)}
        </Badge>
      )}
    </Group>
  );

  if (!interactive) {
    return badgeEl;
  }

  return (
    <SourceSubtitleMenu
      item={episode}
      subtitle={subtitle}
      openEditor={openEditor}
      target={badgeEl}
      onOpenChange={setOpened}
    />
  );
}

function MissingSubtitlePill({
  episode,
  language,
  canSearch,
}: {
  episode: SourceItem;
  language: Language.Info;
  canSearch: boolean;
}) {
  const badgeEl = (
    <Badge
      variant="missing"
      title="Missing"
      style={{
        whiteSpace: "nowrap",
        flexShrink: 0,
        cursor: canSearch ? "pointer" : undefined,
      }}
    >
      <Language.Text value={language} long={false} span />
    </Badge>
  );

  if (!canSearch) {
    return badgeEl;
  }

  return (
    <SourceMissingSubtitleMenu
      item={episode}
      language={language}
      target={badgeEl}
    />
  );
}

const SourceSubtitlesCell = React.memo(({ row }: { row: Row<SourceItem> }) => {
  const episode = row.original;
  const {
    available,
    onlyDesired,
    itemIds,
    localScore,
    historyMap,
    manualScoreMap,
    embeddedScoreMap,
    openEditor,
  } = useSourceEpisodesTable();

  const filesAvailable =
    available && Boolean(episode.path) && !episode.server_missing;
  const hasFile = available && sourceItemHasFile(episode);
  const effectiveProfileId =
    episode.effective_profile_id !== undefined
      ? episode.effective_profile_id
      : episode.profile_id;
  const rowProfile = useLanguageProfileBy(effectiveProfileId ?? undefined);
  const rowProfileItems = useProfileItemsToLanguages(rowProfile);
  const ready =
    effectiveProfileId !== null &&
    hasFile &&
    ["identified", "parsed"].includes(episode.identity_state);
  const canSearch = episode.kind === "sports_event" ? filesAvailable : ready;

  const elements = useMemo(() => {
    const subtitleKey = makeSubtitleKeyGenerator(episode.id);
    const scoreFor = (val: Subtitle) =>
      resolveSubtitleScore(
        episode.id,
        val,
        historyMap,
        manualScoreMap,
        embeddedScoreMap,
        localScore,
      );

    const missing = (episode.missing_subtitles ?? []).map((val) => (
      <MissingSubtitlePill
        key={subtitleKey(val, "missing")}
        episode={episode}
        language={val}
        canSearch={canSearch}
      />
    ));

    const filtered = onlyDesired
      ? filterSubtitleBy(episode.subtitles ?? [], rowProfileItems)
      : (episode.subtitles ?? []);
    const files = filtered.filter((val) => val.path);
    const embedded = filtered.filter((val) => !val.path);

    const renderPill = (val: Subtitle, kind: "file" | "embedded") => (
      <SourceSubtitlePill
        key={subtitleKey(val, kind)}
        episode={episode}
        subtitle={val}
        scoreInfo={scoreFor(val)}
        interactive={hasFile}
        openEditor={openEditor}
      />
    );

    return [
      ...missing,
      ...files.map((val) => renderPill(val, "file")),
      ...embedded.map((val) => renderPill(val, "embedded")),
    ];
  }, [
    episode,
    canSearch,
    onlyDesired,
    rowProfileItems,
    historyMap,
    manualScoreMap,
    embeddedScoreMap,
    localScore,
    hasFile,
    openEditor,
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
        mediaType="source"
        mediaId={episode.id}
        batchIds={itemIds}
        disabled={!available}
      />
    </Group>
  );
});

function SourceEpisodeActionsCell({ episode }: { episode: SourceItem }) {
  const { group, available, onOpenEpisode } = useSourceEpisodesTable();
  const modals = useModals();
  const { canCombine, openCombine } = useSourceCombineAction(episode);
  const filesAvailable =
    available && Boolean(episode.path) && !episode.server_missing;
  const hasFile = available && sourceItemHasFile(episode);
  const canTranscribe =
    episode.kind === "sports_event" ? filesAvailable : hasFile;
  const effectiveProfileId =
    episode.effective_profile_id !== undefined
      ? episode.effective_profile_id
      : episode.profile_id;
  const ready =
    effectiveProfileId !== null &&
    hasFile &&
    ["identified", "parsed"].includes(episode.identity_state);
  const manualReady = episode.kind === "sports_event" ? filesAvailable : ready;
  const label =
    episode.kind === "sports_event"
      ? episode.title
      : formatEpisodeLabel(episode);

  return (
    <Group gap="xs" wrap="nowrap">
      <Action
        label="Manual Search"
        disabled={!manualReady}
        className={tableStyles.actionIcon}
        onClick={() =>
          modals.openContextModal(SourceManualSearchModal, { item: episode })
        }
        icon={faMagnifyingGlass}
      />
      <Action
        label="Combine Subtitles"
        disabled={!hasFile || !canCombine}
        className={tableStyles.actionIcon}
        onClick={openCombine}
        icon={faLayerGroup}
      />
      <Action
        label="History"
        className={tableStyles.actionIcon}
        onClick={() =>
          modals.openContextModal(
            SourceHistoryModal,
            { item: episode },
            { title: `History - ${episode.title}` },
          )
        }
        icon={faHistory}
      />
      <Action
        label="WhisperAI Rule"
        disabled={!available}
        className={tableStyles.actionIcon}
        onClick={() =>
          modals.openContextModal(WhisperOverrideModal, {
            target: {
              kind: "source_item",
              itemId: episode.id,
              itemKind: episode.kind,
              title: label,
              whisperFallback: episode.whisper_fallback,
              effectiveWhisperFallback: episode.effective_whisper_fallback,
              groupWhisperFallback:
                episode.group_whisper_fallback ?? group.whisper_fallback,
            },
          })
        }
        icon={faSliders}
      />
      <Action
        label="Transcribe with WhisperAI"
        disabled={!canTranscribe}
        className={tableStyles.actionIcon}
        onClick={() =>
          modals.openContextModal(WhisperTranscribeModal, {
            target: {
              kind: "source",
              itemId: episode.id,
              title: label,
              profileId: effectiveProfileId,
            },
          })
        }
        icon={faMicrophone}
      />
      <PluginMediaPanelsActionButton
        mediaType="source"
        itemId={episode.id}
        title={label || "Episode"}
        disabled={!available || Boolean(episode.server_missing)}
        className={tableStyles.actionIcon}
      />
      <Action
        label="Edit"
        className={tableStyles.actionIcon}
        onClick={() => onOpenEpisode(episode)}
        icon={faEllipsisVertical}
      />
    </Group>
  );
}

function SourceEpisodeTitleCell({
  row: { original: episode },
}: CellContext<SourceItem, unknown>) {
  const { onOpenEpisode } = useSourceEpisodesTable();
  return (
    <Group gap="xs" wrap="nowrap">
      <TextPopover text={episode.scene_name}>
        <Anchor
          component="button"
          className={`table-primary ${tableStyles.episodeTitle}`}
          onClick={() => onOpenEpisode(episode)}
        >
          {episode.title}
        </Anchor>
      </TextPopover>
      {episode.arr_shadow && (
        <Badge color="gray" size="xs">
          Managed by{" "}
          {episode.shadowed_by ||
            (episode.kind === "sports_event" ? "Sportarr" : "Sonarr")}
        </Badge>
      )}
    </Group>
  );
}

function SourceEpisodePlayCell({
  row: { original: episode },
}: CellContext<SourceItem, unknown>) {
  if (episode.server_missing) return null;
  const label =
    episode.season != null && episode.episode != null
      ? episodeCode(episode.season, episode.episode)
      : episode.title;
  return (
    <PlayOnMenu
      mediaType="episode"
      origin="source"
      id={episode.id}
      itemLabel={label}
      variant="action"
      className={tableStyles.actionIcon}
    />
  );
}

const columns: ColumnDef<SourceItem>[] = [
  {
    id: "monitored",
    cell: ({
      row: {
        original: { monitored },
      },
    }) => (
      <Tooltip label={monitored ? "Monitored" : "Unmonitored"}>
        <FontAwesomeIcon icon={monitored ? faBookmark : farBookmark} />
      </Tooltip>
    ),
  },
  {
    id: "season",
    header: "",
    accessorFn: (row) => row.season ?? -1,
    cell: ({
      row: {
        original: { season },
      },
    }) => (
      <Text span>{season == null ? "Unknown season" : `Season ${season}`}</Text>
    ),
  },
  {
    id: "episode",
    header: "Episode",
    accessorFn: (row) => row.episode ?? -1,
    cell: ({
      row: {
        original: { episode },
      },
    }) => (
      <span className={tableStyles.episodeNumber}>
        {episode == null ? "-" : episode}
      </span>
    ),
  },
  {
    header: "Title",
    accessorKey: "title",
    cell: SourceEpisodeTitleCell,
  },
  {
    header: "Audio",
    accessorKey: "audio_language",
    cell: ({
      row: {
        original: { audio_language: audioLanguage },
      },
    }) => <AudioList audios={toAudioLanguages(audioLanguage)} />,
  },
  {
    header: "Subtitles",
    accessorKey: "missing_subtitles",
    cell: SourceSubtitlesCell,
  },
  {
    header: "Actions",
    cell: ({ row: { original } }) => (
      <SourceEpisodeActionsCell episode={original} />
    ),
  },
  {
    id: "play",
    cell: SourceEpisodePlayCell,
  },
];

function SourceLeagueEventPlayCell({
  row: { original: event },
}: CellContext<SourceItem, unknown>) {
  if (!event.path || event.server_missing) return null;
  return (
    <PlayOnMenu
      mediaType="sports"
      origin="source"
      id={event.id}
      itemLabel={event.title}
      variant="action"
      className={tableStyles.actionIcon}
    />
  );
}

const leagueColumns: ColumnDef<SourceItem>[] = [
  {
    id: "monitored",
    cell: ({
      row: {
        original: { monitored },
      },
    }) => (
      <Tooltip label={monitored ? "Monitored" : "Unmonitored"}>
        <FontAwesomeIcon icon={monitored ? faBookmark : farBookmark} />
      </Tooltip>
    ),
  },
  {
    id: "season",
    header: "",
    accessorFn: (row) => row.season ?? -1,
    cell: ({
      row: {
        original: { season },
      },
    }) => (
      <Text span>{season == null ? "Unknown season" : `Season ${season}`}</Text>
    ),
  },
  {
    header: "Event",
    accessorKey: "title",
    cell: SourceEpisodeTitleCell,
  },
  {
    id: "episode",
    header: "Round",
    accessorFn: (row) => row.episode ?? -1,
    cell: ({
      row: {
        original: { episode },
      },
    }) => (
      <span className={tableStyles.episodeNumber}>
        {episode == null ? "-" : episode}
      </span>
    ),
  },
  {
    header: "Part",
    accessorKey: "part_name",
    cell: ({ row }) => row.original.part_name || "-",
  },
  {
    header: "Date",
    accessorKey: "event_date",
    cell: ({ row }) => (
      <Text size="sm" c="dimmed">
        {row.original.event_date || "-"}
      </Text>
    ),
  },
  {
    header: "Audio",
    accessorKey: "audio_language",
    cell: ({
      row: {
        original: { audio_language: audioLanguage },
      },
    }) => <AudioList audios={toAudioLanguages(audioLanguage)} />,
  },
  {
    header: "Subtitles",
    accessorKey: "missing_subtitles",
    cell: SourceSubtitlesCell,
  },
  {
    header: "Actions",
    cell: ({ row: { original } }) => (
      <SourceEpisodeActionsCell episode={original} />
    ),
  },
  {
    id: "play",
    cell: SourceLeagueEventPlayCell,
  },
];

const getSourceEpisodeRowId = (episode: SourceItem) => `source:${episode.id}`;

function useSourceGroupTableState({
  group,
  items,
  history,
  openEditor,
  onOpenItem,
  tableRef,
}: {
  group: SourceGroup;
  items: SourceItem[];
  history?: SourceGroupHistoryRow[];
  openEditor: OpenSourceEditor;
  onOpenItem: (item: SourceItem) => void;
  tableRef: React.MutableRefObject<TableInstance<SourceItem> | null>;
}) {
  const onlyDesired = useShowOnlyDesired();
  const available = useSourceOwnerAvailable(group);
  const { data: settings } = useSystemSettings();
  const localScore = settings?.general?.local_subtitle_score ?? 0;
  const itemIds = useMemo(() => items.map((item) => item.id), [items]);

  const orderedHistory = useMemo(
    () =>
      [...(history ?? [])].sort((a, b) => {
        if (
          a.timestamp_iso &&
          b.timestamp_iso &&
          a.timestamp_iso !== b.timestamp_iso
        ) {
          return a.timestamp_iso > b.timestamp_iso ? -1 : 1;
        }
        return (b.history_id ?? 0) - (a.history_id ?? 0);
      }),
    [history],
  );

  const historyMap = useMemo(() => {
    const map = new Map<string, SourceGroupHistoryRow>();
    for (const h of orderedHistory) {
      if (!h.subtitles_path || h.item_id == null) continue;
      if ([0, 1, 2, 3, 4, 6, 8].includes(h.action)) {
        const key = JSON.stringify([h.item_id, h.subtitles_path]);
        if (!map.has(key)) map.set(key, h);
      }
    }
    return map;
  }, [orderedHistory]);

  const manualScoreMap = useMemo(() => {
    const map = new Map<string, SourceGroupHistoryRow>();
    const settled = new Set<string>();
    for (const h of orderedHistory) {
      if (!h.subtitles_path || h.item_id == null) continue;
      const key = JSON.stringify([h.item_id, h.subtitles_path]);
      if ([0, 1, 2, 3, 4, 6, 8].includes(h.action)) {
        settled.add(key);
      } else if (h.action === 9 && !settled.has(key) && !map.has(key)) {
        map.set(key, h);
      }
    }
    return map;
  }, [orderedHistory]);

  const embeddedScoreMap = useMemo(() => {
    const map = new Map<string, SourceGroupHistoryRow>();
    for (const h of orderedHistory) {
      if (h.action === 7 && h.item_id != null && h.language?.code2) {
        const key = JSON.stringify([
          h.item_id,
          buildHistoryLanguageKey(h.language),
        ]);
        if (!map.has(key)) map.set(key, h);
      }
    }
    return map;
  }, [orderedHistory]);

  const maxSeason = useMemo(() => {
    if (items.length === 0) return null;
    return items.reduce<number>(
      (prev, curr) => Math.max(prev, curr.season ?? -1),
      -1,
    );
  }, [items]);

  useEffect(() => {
    if (maxSeason === null) return;
    tableRef?.current?.setExpanded(() => ({ [`season:${maxSeason}`]: true }));
  }, [tableRef, maxSeason]);

  return useMemo<SourceEpisodesTableValue>(
    () => ({
      group,
      available,
      onlyDesired,
      itemIds,
      localScore,
      historyMap,
      manualScoreMap,
      embeddedScoreMap,
      openEditor,
      onOpenEpisode: onOpenItem,
    }),
    [
      group,
      available,
      onlyDesired,
      itemIds,
      localScore,
      historyMap,
      manualScoreMap,
      embeddedScoreMap,
      openEditor,
      onOpenItem,
    ],
  );
}

interface SourceEpisodeTableProps {
  group: SourceGroup;
  episodes: SourceItem[];
  history?: SourceGroupHistoryRow[];
  openEditor: OpenSourceEditor;
  onOpenEpisode: (episode: SourceItem) => void;
  onAllRowsExpandedChanged: (isAllRowsExpanded: boolean) => void;
}

const SourceEpisodeTable = forwardRef<
  TableInstance<SourceItem> | null,
  SourceEpisodeTableProps
>(
  (
    {
      group,
      episodes,
      history,
      openEditor,
      onOpenEpisode,
      onAllRowsExpandedChanged,
    },
    ref,
  ) => {
    const tableRef =
      ref as React.MutableRefObject<TableInstance<SourceItem> | null>;
    const tableValue = useSourceGroupTableState({
      group,
      items: episodes,
      history,
      openEditor,
      onOpenItem: onOpenEpisode,
      tableRef,
    });

    return (
      <SourceEpisodesTableContext.Provider value={tableValue}>
        <GroupTable
          columns={columns}
          data={episodes}
          getRowId={getSourceEpisodeRowId}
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
        />
      </SourceEpisodesTableContext.Provider>
    );
  },
);

interface SourceLeagueEventsTableProps {
  group: SourceGroup;
  events: SourceItem[];
  history?: SourceGroupHistoryRow[];
  openEditor: OpenSourceEditor;
  onOpenEvent: (event: SourceItem) => void;
  onAllRowsExpandedChanged: (isAllRowsExpanded: boolean) => void;
}

export const SourceLeagueEventsTable = forwardRef<
  TableInstance<SourceItem> | null,
  SourceLeagueEventsTableProps
>(
  (
    {
      group,
      events,
      history,
      openEditor,
      onOpenEvent,
      onAllRowsExpandedChanged,
    },
    ref,
  ) => {
    const tableRef =
      ref as React.MutableRefObject<TableInstance<SourceItem> | null>;
    const tableValue = useSourceGroupTableState({
      group,
      items: events,
      history,
      openEditor,
      onOpenItem: onOpenEvent,
      tableRef,
    });

    return (
      <SourceEpisodesTableContext.Provider value={tableValue}>
        <GroupTable
          columns={leagueColumns}
          data={events}
          getRowId={getSourceEpisodeRowId}
          instanceRef={tableRef}
          onAllRowsExpandedChanged={onAllRowsExpandedChanged}
          initialState={{
            sorting: [{ id: "season", desc: true }],
            grouping: ["season"],
          }}
          tableStyles={{ emptyText: "No events" }}
        />
      </SourceEpisodesTableContext.Provider>
    );
  },
);

export default SourceEpisodeTable;

import React, {
  createContext,
  forwardRef,
  FunctionComponent,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import { useNavigate } from "react-router";
import { Badge, Group, Text, Tooltip, UnstyledButton } from "@mantine/core";
import { faBookmark as farBookmark } from "@fortawesome/free-regular-svg-icons";
import {
  faBookmark,
  faHistory,
  faLayerGroup,
  faMagnifyingGlass,
  faMicrophone,
  faQuestionCircle,
  faSliders,
  faSpinner,
  faSync,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  CellContext,
  ColumnDef,
  Table as TableInstance,
} from "@tanstack/react-table";
import {
  useEmbeddedTrackVisibility,
  useLanguages,
  usePermissions,
  useSubtitleFileDownload,
} from "@/apis/hooks";
import { useCombineSubtitles } from "@/apis/hooks/combine";
import { useShowOnlyDesired } from "@/apis/hooks/site";
import { useSportsSubtitleModification } from "@/apis/hooks/sports";
import { SportsEvent } from "@/apis/raw/sports";
import { Action, GroupTable } from "@/components";
import {
  AudioList,
  CombinedSubtitleBadge,
  HistoryIcon,
} from "@/components/bazarr";
import { WhisperOverrideModal } from "@/components/forms/WhisperOverrideForm";
import { WhisperTranscribeModal } from "@/components/forms/WhisperTranscribeForm";
import HiddenTracks from "@/components/HiddenTracks";
import { SportsSearchModal } from "@/components/modals/SportsSearchModal";
import SyncOutputCompareModal from "@/components/modals/SyncOutputCompareModal";
import PlayOnMenu from "@/components/PlayOnMenu";
import PluginMediaActionsMenu from "@/components/PluginMediaActionsMenu";
import { PluginMediaPanelsActionButton } from "@/components/PluginMediaPanelsModal";
import SubtitleToolsMenu from "@/components/SubtitleToolsMenu";
import TextPopover from "@/components/TextPopover";
import { useModals } from "@/modules/modals";
import { subtitleEditorUrl } from "@/pages/SubtitleEditor/editorScope";
import { BuildKey, filterSubtitleBy, toPython } from "@/utilities";
import { useProfileItemsToLanguages } from "@/utilities/languages";
import {
  buildSubtitleLanguageKey,
  canSynchronizeSubtitle,
  combineRequestForSubtitle,
  describeEmbeddedTrack,
  embeddedTrackLabel,
  embeddedTracksSharingKey,
  getSubtitleSyncStatusPresentation,
  isCombinedOutputSubtitle,
  isCompatibleSyncOutputSubtitle,
  isSyncOutputSubtitle,
  sortSyncOutputSubtitles,
} from "@/utilities/subtitles";
import { navigateApp } from "@/utilities/whatsNew";
import tableStyles from "@/components/tables/BaseTable.module.scss";

interface Props {
  events: SportsEvent[] | null;
  disabled?: boolean;
  indexingId?: number;
  /** The league's language profile, used to honour the only-desired rule. */
  profile?: Language.Profile;
  onIndex: (event: SportsEvent) => void;
  onAllRowsExpandedChanged: (isAllRowsExpanded: boolean) => void;
}

type SportsSubtitleTuple = SportsEvent["subtitles"][number];

// What the cells read from the table. The cells and the columns live at module
// scope and take these from here. The page hands the table a new onIndex on
// every render, and columns rebuilt from it are new component types, so each
// refetch remounted every cell and closed any badge menu an event had open,
// even on an event whose own subtitles had not changed.
interface EventsTableValue {
  disabled?: boolean;
  // Every event's disclosure asks with this same list, so the page makes one
  // request for all of them.
  eventIds: number[];
  indexingId?: number;
  profile?: Language.Profile;
  onIndex: (event: SportsEvent) => void;
}

const EventsTableContext = createContext<EventsTableValue | null>(null);

function useEventsTable(): EventsTableValue {
  const value = useContext(EventsTableContext);
  if (value === null) {
    throw new Error("Sports event cells render only inside the events table");
  }
  return value;
}

// Sports keeps a subtitle as a [language, path, size] tuple where episodes and
// movies hold a Subtitle object, so the tuple is widened here rather than
// teaching the shared menu a second shape. The language key carries the variant
// flags, "en", "en:hi", "en:sync-ffsubsync", "en:combined-es", which is the same
// convention the other two media types use, so the shared helpers read it as is.
export function toSportsSubtitle([
  language,
  path,
  ,
  codec,
  title,
  streamIndex,
]: SportsSubtitleTuple): Subtitle {
  const [code2, ...modifiers] = language.split(":");
  const lower = modifiers.map((modifier) => modifier.toLowerCase());
  return {
    code2,
    name: code2,
    language,
    modifier:
      modifiers.find((modifier) => {
        const value = modifier.toLowerCase();
        return value.startsWith("sync-") || value.startsWith("combined-");
      }) ?? null,
    forced: lower.includes("forced"),
    hi: lower.includes("hi"),
    path,
    codec: codec ?? null,
    ...(title ? { title } : {}),
    // eslint-disable-next-line camelcase
    stream_index: streamIndex ?? null,
  };
}

// The sports counterpart of buildEpisodeSubtitleToolSelections. The id is the
// local event id, which is what the modify endpoint resolves a sports row from,
// and every selection carries its owner because a sports path mapping is always
// per instance with no global mapping to fall back on.
export function buildSportsSubtitleToolSelections(
  event: SportsEvent,
  subtitle: Subtitle,
): FormType.ModifySubtitle[] {
  const isEmbedded = !subtitle.path;
  return [
    {
      id: event.id,
      type: "sports",
      path: isEmbedded ? "" : subtitle.path!,
      language: subtitle.code2,
      forced: toPython(subtitle.forced),
      hi: toPython(subtitle.hi),
      from_language: isEmbedded ? subtitle.code2 : undefined,
      // eslint-disable-next-line camelcase
      arr_instance_id: event.arr_instance_id,
      ...(isEmbedded && subtitle.stream_index != null
        ? // eslint-disable-next-line camelcase
          { stream_index: subtitle.stream_index }
        : {}),
    },
  ];
}

// One sports subtitle behind the same tools menu episodes and movies use.
// This column used to render bare badges: a missing language opened a search and
// a present one did nothing at all, so a subtitle that existed could not be
// viewed, edited, downloaded, translated, synced or deleted from the only page
// that lists it. The menu is the shared component rather than a sports copy, so
// the tool groups and their wording stay identical across the three media types.
const EventSubtitleBadge: FunctionComponent<{
  event: SportsEvent;
  subtitle: Subtitle;
  missing?: boolean;
  availableSubtitles: Subtitle[];
}> = ({ event, subtitle, missing = false, availableSubtitles }) => {
  const navigate = useNavigate();
  const modals = useModals();
  const { can } = usePermissions();
  const canWrite = can("subtitles.write");
  const combine = useCombineSubtitles();
  const fileDownload = useSubtitleFileDownload();
  const { remove } = useSportsSubtitleModification();
  const { hide } = useEmbeddedTrackVisibility();
  const { data: languages } = useLanguages();

  // A sports tuple carries only the language code. The hidden-tracks list
  // and the toast after a hide name the language as the server does,
  // "French", so the Hide confirmation names it the same way.
  const hideLabel = (track: Subtitle) =>
    embeddedTrackLabel({
      ...track,
      name:
        languages?.find((language) => language.code2 === track.code2)?.name ||
        track.code2,
    });

  const isEmbedded = !subtitle.path;
  const isCombinedOutput = !missing && isCombinedOutputSubtitle(subtitle);
  const manualScore =
    !missing && subtitle.path
      ? event.manual_subtitle_scores?.[subtitle.path]
      : undefined;

  const [compareOpened, setCompareOpened] = useState(false);

  // A missing language has no file to act on, so it carries no selections: the
  // menu then offers only what applies, which is a search and a translate from
  // one of the subtitles the event already has.
  const selections = useMemo(
    () => (missing ? [] : buildSportsSubtitleToolSelections(event, subtitle)),
    [event, subtitle, missing],
  );

  const translationSources = useMemo(
    () =>
      availableSubtitles.filter(
        (item) =>
          !isSyncOutputSubtitle(item) && !isCombinedOutputSubtitle(item),
      ),
    [availableSubtitles],
  );

  // The sync outputs of THIS subtitle: same base language and variant flags,
  // only the sync-engine modifier differs. Mirrors the episodes component so
  // the compare action means the same thing on all three media types.
  const syncOutputs = useMemo(
    () =>
      sortSyncOutputSubtitles(
        availableSubtitles.filter((item) =>
          isCompatibleSyncOutputSubtitle(subtitle, item),
        ),
      ),
    [availableSubtitles, subtitle],
  );

  const canCompareSyncOutputs =
    !missing &&
    !isEmbedded &&
    !isSyncOutputSubtitle(subtitle) &&
    syncOutputs.length > 0;

  // View, Edit and Download of an embedded track read it out of the video;
  // nothing is written next to it until the editor saves. The row's codec
  // picks between two text tracks that share a language key.
  const source = isEmbedded && !missing ? ("embedded" as const) : undefined;
  const codec = source ? (subtitle.codec ?? undefined) : undefined;
  const streamIndex = source ? (subtitle.stream_index ?? undefined) : undefined;
  const editorUrl = (action: "preview" | "edit") =>
    subtitleEditorUrl(
      action,
      "sports",
      event.id,
      buildSubtitleLanguageKey(subtitle),
      { arrInstanceId: event.arr_instance_id, source, codec, streamIndex },
    );

  const badgeEl = missing ? (
    <Badge
      color="yellow"
      variant="light"
      style={{ cursor: canWrite && event.hasFile ? "pointer" : undefined }}
      leftSection={
        canWrite ? <FontAwesomeIcon icon={faMagnifyingGlass} /> : undefined
      }
    >
      {subtitle.language ?? subtitle.code2}
    </Badge>
  ) : isCombinedOutput ? (
    <CombinedSubtitleBadge subtitle={subtitle} />
  ) : (
    // The raw language key, as this column has always shown it: it already
    // carries the variant, so "en:hi" and "en:sync-ffsubsync" say what they are
    // without a second badge.
    <Badge
      variant="light"
      style={{ cursor: "pointer", whiteSpace: "nowrap" }}
      title={subtitle.path || describeEmbeddedTrack("Embedded", subtitle.codec)}
    >
      {subtitle.language ?? subtitle.code2}
      {manualScore != null && (
        <span aria-label="Manual score" style={{ marginLeft: 4 }}>
          {manualScore}%
        </span>
      )}
    </Badge>
  );

  if (missing && !canWrite) {
    return badgeEl;
  }

  return (
    <>
      <SubtitleToolsMenu
        selections={selections}
        readOnly={!canWrite}
        menu={{ trigger: "click", position: "bottom-start" }}
        canSync={!missing && canSynchronizeSubtitle(subtitle)}
        canSearch={Boolean(missing && event.hasFile)}
        canTranscribe={Boolean(missing && event.hasFile)}
        canCompareSyncOutputs={canCompareSyncOutputs}
        isCombinedOutput={isCombinedOutput}
        missingLanguage={missing ? subtitle : undefined}
        translationSources={missing ? translationSources : undefined}
        mediaId={event.id}
        mediaType="sports"
        arrInstanceId={event.arr_instance_id}
        mediaLabel={event.title}
        embeddedTrack={
          isEmbedded
            ? {
                codec: subtitle.codec ?? null,
                // eslint-disable-next-line camelcase
                stream_index: subtitle.stream_index ?? null,
              }
            : undefined
        }
        trackLabel={hideLabel(subtitle)}
        coveredTracks={
          isEmbedded
            ? embeddedTracksSharingKey(subtitle, availableSubtitles).map(
                hideLabel,
              )
            : undefined
        }
        onAction={async (action) => {
          if (action === "view") {
            void navigate(editorUrl("preview"));
          } else if (action === "edit") {
            void navigate(editorUrl("edit"));
          } else if (action === "compare-sync") {
            setCompareOpened(true);
          } else if (action === "search") {
            if (!event.hasFile) return;
            modals.openContextModal(SportsSearchModal, {
              item: event,
              language: subtitle.code2,
              hi: subtitle.hi,
              forced: subtitle.forced,
            });
          } else if (action === "transcribe") {
            if (!event.hasFile) return;
            modals.openContextModal(WhisperTranscribeModal, {
              target: {
                kind: "sports",
                eventId: event.id,
                arrInstanceId: event.arr_instance_id,
                title: event.title,
                profileId: event.profileId,
              },
            });
          } else if (action === "download") {
            fileDownload.mutate({
              type: "sports",
              mediaId: event.id,
              language: buildSubtitleLanguageKey(subtitle),
              arrInstanceId: event.arr_instance_id,
              source,
              codec,
              streamIndex,
            });
          } else if (action === "rebuild") {
            combine.mutate({
              scope: {
                kind: "sports",
                eventId: event.id,
                arrInstanceId: event.arr_instance_id,
              },
              body: combineRequestForSubtitle(subtitle) ?? {},
            });
          } else if (action === "delete" && subtitle.path) {
            await remove.mutateAsync({
              eventId: event.id,
              owner: event.arr_instance_id,
              form: {
                language: subtitle.code2,
                hi: subtitle.hi,
                forced: subtitle.forced,
                path: subtitle.path,
              },
            });
          } else if (action === "hide" && isEmbedded) {
            // mutate, not mutateAsync: the hook reports a refusal, and the
            // menu does not await this callback.
            hide.mutate({
              /* eslint-disable camelcase */
              media_type: "sports",
              media_id: event.id,
              arr_instance_id: event.arr_instance_id,
              ...(subtitle.stream_index != null
                ? { stream_index: subtitle.stream_index }
                : {}),
              /* eslint-enable camelcase */
              language: subtitle.code2,
              hi: toPython(subtitle.hi),
              forced: toPython(subtitle.forced),
            });
          }
        }}
      >
        {isCombinedOutput ? (
          <UnstyledButton aria-label={`Combined subtitle ${subtitle.code2}`}>
            {badgeEl}
          </UnstyledButton>
        ) : (
          badgeEl
        )}
      </SubtitleToolsMenu>
      {canCompareSyncOutputs && (
        <SyncOutputCompareModal
          opened={compareOpened}
          onClose={() => setCompareOpened(false)}
          mediaType="sports"
          mediaId={event.id}
          arrInstanceId={event.arr_instance_id}
          original={subtitle}
          outputs={syncOutputs}
        />
      )}
    </>
  );
};

// Extracted for the same reason as EventRowActions below: it needs the modals
// hook, and hook objects change identity every render.
const EventSubtitles: FunctionComponent<{
  event: SportsEvent;
}> = ({ event }) => {
  const { disabled, eventIds, profile } = useEventsTable();
  // The shared only-desired rule Series and Movies apply to their subtitle
  // lists. The events table used to render every stored tuple, so an embedded
  // track the operator explicitly hid on the other two pages stayed visible
  // here. The filter lives at the frontend boundary, not in the serializer:
  // event.subtitles also feeds the Mass Edit payload and the badge menus, and
  // those must keep acting on every file, exactly as before.
  const onlyDesired = useShowOnlyDesired();
  const profileItems = useProfileItemsToLanguages(profile);

  // The subtitles the event already has are the translate sources for the ones
  // it does not, so the tuples are widened once and read by both lists. The
  // badges an operator sees are filtered by the only-desired rule; the sources
  // are not, matching how the Series table passes every subtitle to its menu.
  const allPresentSubtitles = useMemo(
    () => (event.subtitles ?? []).map(toSportsSubtitle),
    [event.subtitles],
  );
  const presentSubtitles = useMemo(
    () =>
      onlyDesired
        ? filterSubtitleBy(allPresentSubtitles, profileItems)
        : allPresentSubtitles,
    [allPresentSubtitles, onlyDesired, profileItems],
  );

  // One line, as wide as its content: the table sizes this column from the
  // cell's minimum width, and without one a phone-width table squeezed the
  // badges and the hidden-tracks trigger until their labels were cut off.
  return (
    <Group gap="xs" wrap="nowrap" miw="max-content">
      {event.missing_subtitles?.map((language, index) => (
        <EventSubtitleBadge
          key={BuildKey(index, language, "missing")}
          event={event}
          subtitle={toSportsSubtitle([language, null, null])}
          availableSubtitles={allPresentSubtitles}
          missing
        />
      ))}
      {presentSubtitles.map((subtitle, index) => (
        <EventSubtitleBadge
          key={BuildKey(index, subtitle.language ?? subtitle.code2, "present")}
          event={event}
          subtitle={subtitle}
          availableSubtitles={allPresentSubtitles}
        />
      ))}
      {!event.missing_subtitles?.length && !event.subtitles?.length ? (
        <Text size="sm" c="dimmed">
          {event.profileId == null ? "No profile" : "None"}
        </Text>
      ) : null}
      <HiddenTracks
        mediaType="sports"
        mediaId={event.id}
        batchIds={eventIds}
        disabled={disabled}
      />
      {event.whisper_fallback !== null &&
        event.whisper_fallback !== undefined && (
          <Badge
            variant="light"
            color={event.whisper_fallback ? "teal" : "gray"}
          >
            WhisperAI: {event.whisper_fallback ? "Always Allow" : "Never Allow"}
          </Badge>
        )}
    </Group>
  );
};

// The two indicators the movie Status cell renders while a sync runs or
// cannot be confirmed, reproduced here so the sports row shows the same
// language the shared sync-status endpoint reports. The history icon itself
// is the shared HistoryIcon component, so nothing diverges on the completed
// state.
const UnconfirmedSyncIcon: FunctionComponent<{ label: string }> = ({
  label,
}) => (
  <Tooltip
    label={label}
    openDelay={500}
    position="right"
    events={{ hover: true, focus: false, touch: true }}
  >
    <Text span c="yellow.5">
      <FontAwesomeIcon
        aria-label="Sync unconfirmed"
        icon={faQuestionCircle}
      ></FontAwesomeIcon>
    </Text>
  </Tooltip>
);

const ActiveSyncIcon: FunctionComponent<{ label: string }> = ({ label }) => (
  <Tooltip
    label={label}
    openDelay={500}
    position="right"
    events={{ hover: true, focus: false, touch: true }}
  >
    <Text span c="blue.4">
      <FontAwesomeIcon
        aria-label={label}
        icon={faSpinner}
        spin
      ></FontAwesomeIcon>
    </Text>
  </Tooltip>
);

// One subtitle's sync status, the sports counterpart of the movie Status cell:
// the shared presentation with listing-provided status, so the spinner, the unconfirmed
// state and the sync history icon mean the same thing on both media types.
const EventSubtitleStatus: FunctionComponent<{
  event: SportsEvent;
  subtitle: Subtitle;
}> = ({ event, subtitle }) => {
  const languageKey = buildSubtitleLanguageKey(subtitle);
  const canCheckSyncStatus =
    !!subtitle.path && !isCombinedOutputSubtitle(subtitle);
  const syncStatus = event.sync_status?.[languageKey];
  const presentation = syncStatus
    ? getSubtitleSyncStatusPresentation(syncStatus)
    : null;

  if (!canCheckSyncStatus) {
    return null;
  }
  if (!syncStatus) {
    return <UnconfirmedSyncIcon label="Sync status could not be verified" />;
  }
  if (presentation?.icon === "running") {
    return <ActiveSyncIcon label={presentation.label} />;
  }
  if (presentation?.icon === "question") {
    return <UnconfirmedSyncIcon label={presentation.label} />;
  }
  if (presentation?.icon === "sync") {
    return <HistoryIcon action={5} />;
  }
  return null;
};

// One indicator per present subtitle, in the same order as its badge, so the
// Status column lines up with the language it describes. Movies render one
// row per subtitle; an event holds its subtitles in one cell, so the column
// here is a group of the per-subtitle states instead.
export const EventSubtitleStatuses: FunctionComponent<{
  event: SportsEvent;
}> = ({ event }) => {
  const presentSubtitles = useMemo(
    () => (event.subtitles ?? []).map(toSportsSubtitle),
    [event.subtitles],
  );

  return (
    <Group gap="xs" wrap="nowrap">
      {presentSubtitles.map((subtitle, index) => (
        <EventSubtitleStatus
          key={BuildKey(index, subtitle.language ?? subtitle.code2, "status")}
          event={event}
          subtitle={subtitle}
        />
      ))}
    </Group>
  );
};

// Its own component so the modals and combine hooks live in the row. Those
// objects get a new identity on every render, and a column set rebuilt from
// them unmounted anything the row had opened, a menu or a modal, underneath
// the user.
const EventRowActions: FunctionComponent<{
  event: SportsEvent;
}> = ({ event }) => {
  const { disabled, indexingId, onIndex } = useEventsTable();
  const { can } = usePermissions();
  const canWrite = can("subtitles.write");
  const canManage = can("library.manage");
  const indexing = indexingId === event.id;
  const modals = useModals();
  const combine = useCombineSubtitles();

  return (
    <Group gap="xs" wrap="nowrap">
      {canWrite && (
        <>
          <Action
            label="Manual Search"
            disabled={disabled || !event.hasFile}
            className={tableStyles.actionIcon}
            onClick={() => {
              modals.openContextModal(SportsSearchModal, { item: event });
            }}
            icon={faMagnifyingGlass}
          ></Action>
          <Action
            label="Index Subtitles"
            disabled={disabled || !event.hasFile}
            loading={indexing}
            className={tableStyles.actionIcon}
            onClick={() => onIndex(event)}
            icon={faSync}
          ></Action>
          <Action
            label="Combine Subtitles"
            disabled={disabled || combine.isPending || !event.hasFile}
            loading={combine.isPending}
            className={tableStyles.actionIcon}
            onClick={() =>
              combine.mutate({
                scope: {
                  kind: "sports",
                  eventId: event.id,
                  arrInstanceId: event.arr_instance_id,
                },
                // No languages or format: a sports composition follows the combine
                // rule on its league's profile, and the engine refuses an override
                // alongside an owned publication.
                body: {},
              })
            }
            icon={faLayerGroup}
          ></Action>
        </>
      )}
      <Action
        label="History"
        className={tableStyles.actionIcon}
        onClick={() =>
          navigateApp(
            `/history/sports?instance=${event.arr_instance_id}&event_id=${event.id}`,
          )
        }
        icon={faHistory}
      ></Action>
      {canManage && (
        <Action
          label="WhisperAI Rule"
          disabled={disabled}
          className={tableStyles.actionIcon}
          onClick={() => {
            modals.openContextModal(WhisperOverrideModal, {
              target: {
                kind: "sports",
                eventId: event.id,
                owner: event.arr_instance_id,
                title: event.title,
                whisperFallback: event.whisper_fallback,
                effectiveWhisperFallback: event.effective_whisper_fallback,
              },
            });
          }}
          icon={faSliders}
        ></Action>
      )}
      {canWrite && (
        <Action
          label="Transcribe with WhisperAI"
          disabled={disabled || !event.hasFile}
          className={tableStyles.actionIcon}
          onClick={() => {
            modals.openContextModal(WhisperTranscribeModal, {
              target: {
                kind: "sports",
                eventId: event.id,
                arrInstanceId: event.arr_instance_id,
                title: event.title,
                profileId: event.profileId,
              },
            });
          }}
          icon={faMicrophone}
        ></Action>
      )}
      <PluginMediaActionsMenu
        mediaType="sports"
        id={event.id}
        arrInstanceId={event.arr_instance_id}
        itemLabel={event.title}
        variant="action"
        disabled={disabled || !event.hasFile}
        className={tableStyles.actionIcon}
      />
      <PluginMediaPanelsActionButton
        mediaType="sports_event"
        itemId={event.id}
        arrInstanceId={event.arr_instance_id}
        title={event.title || "Event"}
        disabled={disabled || !event.hasFile}
        className={tableStyles.actionIcon}
      />
    </Group>
  );
};

// Its own column, with a cell defined once at module scope like the other
// cells, so a menu open in it stays mounted while the table re-renders.
const SportsEventPlayCell = ({ row }: CellContext<SportsEvent, unknown>) => (
  <PlayOnMenu
    mediaType="sports"
    id={row.original.id}
    itemLabel={row.original.title}
    variant="action"
    className={tableStyles.actionIcon}
  />
);

const columns: ColumnDef<SportsEvent>[] = [
  {
    // The real monitored state, which is what gates automatic search.
    // This used to read hasFile, a literal True the serializer always
    // sends, so every event looked monitored and the unmonitored
    // branch was dead code. The file signal survives in the tooltip,
    // though the events serializer keeps sending True for now.
    id: "monitored",
    cell: ({ row: { original } }) => (
      <Tooltip
        label={`${original.monitored ? "Monitored" : "Unmonitored"} in Sportarr${original.hasFile ? "" : ", no file"}`}
      >
        <FontAwesomeIcon
          aria-label={original.monitored ? "Monitored" : "Unmonitored"}
          icon={original.monitored ? faBookmark : farBookmark}
        />
      </Tooltip>
    ),
  },
  {
    // Grouped on a normalised season: unlike an episode, a sports event
    // can legitimately have none, and grouping on a null key produces a
    // group the expanded-row state can never address, so every row stays
    // collapsed and the table looks empty.
    header: "",
    id: "season",
    accessorFn: (row) => row.season ?? 0,
    cell: ({ row: { original } }) => (
      <Text span>
        {original.season == null
          ? "Unknown season"
          : `Season ${original.season}`}
      </Text>
    ),
  },
  {
    header: "Event",
    id: "episode",
    accessorFn: (row) => row.episode ?? 0,
    cell: ({ row: { original } }) => (
      <span className={tableStyles.episodeNumber}>
        {original.episode ?? "-"}
      </span>
    ),
  },
  {
    header: "Title",
    accessorKey: "title",
    cell: ({ row: { original } }) => {
      const part =
        original.partName ||
        (original.partNumber && original.partNumber > 0
          ? `Part ${original.partNumber}`
          : null);
      // Built as one string, not two adjacent JSX children: React would
      // otherwise emit separate text nodes and the title would no longer
      // be matchable (or selectable) as a single label.
      const label = part ? `${original.title} (${part})` : original.title;
      return (
        <TextPopover text={original.sceneName}>
          <Text className={`table-primary ${tableStyles.episodeTitle}`}>
            {label}
          </Text>
        </TextPopover>
      );
    },
  },
  {
    header: "Date",
    accessorKey: "eventDate",
    cell: ({ row: { original } }) => (
      <Text size="sm" c="dimmed">
        {(original.broadcastDate || original.eventDate)?.slice(0, 10) ||
          "Unknown"}
      </Text>
    ),
  },
  {
    header: "Audio",
    accessorKey: "audio_language",
    cell: ({ row: { original } }) => (
      // The indexer reads these off the file and the table never showed
      // them, though which audio an event carries is exactly what
      // decides whether a subtitle is wanted. Bare codes here, not the
      // Language.Info objects the episodes rows carry.
      <AudioList
        audios={(original.audio_language ?? []).map((code) => ({
          code2: code,
          name: code,
        }))}
      ></AudioList>
    ),
  },
  {
    header: "Subtitles",
    accessorKey: "missing_subtitles",
    cell: ({ row: { original } }) => <EventSubtitles event={original} />,
  },
  {
    header: "Status",
    cell: ({ row: { original } }) => <EventSubtitleStatuses event={original} />,
  },
  {
    header: "Actions",
    cell: ({ row: { original } }) => <EventRowActions event={original} />,
  },
  { id: "play", cell: SportsEventPlayCell },
];

// The local event id, so a row keeps its id, and its mounted cells, when an
// event sorted before it is added or removed. The default is the position in
// the list.
const getEventRowId = (event: SportsEvent) => String(event.id);

// Mirrors the Episodes table: same grouping by season, same column order, same
// icon actions. Sports events carry their subtitles as [language, path] tuples
// rather than the Subtitle objects episodes use, so the cells render badges
// directly instead of reusing the episode Subtitle component.
const Table = forwardRef<TableInstance<SportsEvent> | null, Props>(
  (
    {
      events,
      disabled,
      indexingId,
      profile,
      onIndex,
      onAllRowsExpandedChanged,
    },
    ref,
  ) => {
    const tableRef =
      ref as React.MutableRefObject<TableInstance<SportsEvent> | null>;

    const eventIds = useMemo(
      () => (events ?? []).map((event) => event.id),
      [events],
    );

    const maxSeason = useMemo(
      () =>
        events?.reduce<number>(
          (prev, curr) => Math.max(prev, curr.season ?? 0),
          0,
        ) ?? 0,
      [events],
    );

    useEffect(() => {
      tableRef?.current?.setExpanded(() => ({ [`season:${maxSeason}`]: true }));
    }, [tableRef, maxSeason]);

    const tableValue = useMemo<EventsTableValue>(
      () => ({ disabled, eventIds, indexingId, profile, onIndex }),
      [disabled, eventIds, indexingId, profile, onIndex],
    );

    return (
      <EventsTableContext.Provider value={tableValue}>
        <GroupTable
          columns={columns}
          data={events ?? []}
          getRowId={getEventRowId}
          instanceRef={tableRef}
          onAllRowsExpandedChanged={onAllRowsExpandedChanged}
          initialState={{
            sorting: [
              { id: "season", desc: true },
              { id: "episode", desc: true },
            ],
            grouping: ["season"],
          }}
          tableStyles={{ emptyText: "No Event Found For This League" }}
        ></GroupTable>
      </EventsTableContext.Provider>
    );
  },
);

export default Table;

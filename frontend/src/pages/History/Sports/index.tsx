import { FunctionComponent, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import {
  ActionIcon,
  Anchor,
  Badge,
  Button,
  Container,
  Group,
  Modal,
  Select,
  Stack,
  Switch,
  Text,
} from "@mantine/core";
import {
  faFileExcel,
  faInfoCircle,
  faRecycle,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { CellContext, ColumnDef } from "@tanstack/react-table";
import { useArrInstanceLabels } from "@/apis/hooks/arrInstances";
import {
  sportsActivityLink,
  SportsActivityRow,
  sportsRowOwner,
  useSportsAction,
  useSportsActivityScope,
  useSportsAvailability,
  useSportsHistoryPagination,
} from "@/apis/hooks/sports";
import sports from "@/apis/raw/sports";
import { HistoryIcon, SportsJobFeedback } from "@/components/bazarr";
import HistoryProvider from "@/components/bazarr/HistoryProvider";
import Language from "@/components/bazarr/Language";
import SourceBadge from "@/components/bazarr/SourceBadge";
import PlayOnMenu from "@/components/PlayOnMenu";
import StateIcon from "@/components/StateIcon";
import TextPopover from "@/components/TextPopover";
import {
  HistoryOriginFilter,
  matchesHistoryOriginAndProvider,
} from "@/pages/History/HistoryOriginFilter";
import { sourceError, useSourceWrite } from "@/pages/SourceDetail/api";
import HistoryView from "@/pages/views/HistoryView";
import SportsActivityFilters from "@/pages/views/SportsActivityFilters";

// The actions a sports history row can carry. Kept here rather than shared with
// HistoryIcon: that component covers every action Bazarr records, while this
// list is what the Action filter offers, which is only what sports produce.
export const SPORTS_HISTORY_ACTIONS: [string, string][] = [
  ["0", "Deleted"],
  ["1", "Downloaded"],
  ["2", "Manual download"],
  ["3", "Upgraded"],
  ["4", "Uploaded"],
  ["5", "Synced"],
  ["6", "Translated"],
  ["8", "Extracted"],
  ["9", "Manual score"],
];

// An exclusion deletes a file, so it asks first. Same wording the old combined
// page used, which was the one thing worth keeping from it.
const EXCLUDE_PROMPT =
  "Exclude this provider release for this instance and search for a replacement? " +
  "The saved subtitle is deleted only when it still matches this download. " +
  "An unproven or newer file is preserved.";

// Defined once, so the columns being rebuilt never remount an open menu.
const SportsPlayCell = ({
  row: { original },
}: CellContext<SportsActivityRow, unknown>) =>
  original.origin === "source" ? null : (
    <PlayOnMenu
      mediaType="sports"
      id={original.event_id}
      itemLabel={original.title}
      variant="action"
    />
  );

const SportsHistoryView: FunctionComponent = () => {
  const { activity, arrEnabled, sourceActivity, isLoading } =
    useSportsAvailability();
  const [params] = useSearchParams();
  const { owner, includeSources, sourceKeys, labels } =
    useSportsActivityScope(true);
  const eventId = params.get("event_id")
    ? Number(params.get("event_id"))
    : undefined;
  // The league toolbox opens History scoped to its own league, so the page
  // carries the filter through to the backend the same way it does the owner.
  const leagueId = params.get("league")
    ? Number(params.get("league"))
    : undefined;

  const [language, setLanguage] = useState("");
  const [provider, setProvider] = useState("");
  const [originFilter, setOriginFilter] = useState<string | null>(null);
  const [action, setAction] = useState<string | null>(null);
  const [pending, setPending] = useState<SportsActivityRow | null>(null);
  // Embedded Source rows (track state, not events) are hidden by default; the
  // switch asks the API to include them, exactly like the other two pages.
  const [includeEmbedded, setIncludeEmbedded] = useState(false);

  const query = useSportsHistoryPagination({
    owner,
    includeSources,
    sourceKeys,
    eventId,
    leagueId,
    language,
    provider,
    action: action ?? undefined,
    includeEmbedded,
  });
  const filteredQuery = useMemo(() => {
    if (!originFilter || !query.data) {
      return query;
    }
    const filtered = query.data.data.filter((row) =>
      matchesHistoryOriginAndProvider(row, null, originFilter),
    );
    return {
      ...query,
      data: { ...query.data, data: filtered, total: filtered.length },
    };
  }, [originFilter, query]);
  const run = useSportsAction();
  const excludeSource = useSourceWrite();
  const {
    multiInstance,
    nameById: instanceNameById,
    defaultId: instanceDefaultId,
  } = useArrInstanceLabels("sportarr");

  const columns = useMemo<ColumnDef<SportsActivityRow>[]>(
    () => [
      {
        id: "action",
        cell: ({ row }) => <HistoryIcon action={row.original.action ?? -1} />,
      },
      {
        header: "Name",
        accessorKey: "title",
        cell: ({ row: { original } }) => {
          const link = sportsActivityLink(original);
          if (!link) return <Text size="sm">{original.title}</Text>;
          return (
            <Anchor className="table-primary" component={Link} to={link}>
              {original.title}
            </Anchor>
          );
        },
      },
      { id: "play", cell: SportsPlayCell },
      ...(multiInstance || sourceActivity
        ? [
            {
              id: "instance",
              header: sourceActivity ? "Source" : "Instance",
              cell: ({ row: { original } }) => (
                <SourceBadge
                  row={sportsRowOwner(original)}
                  labels={labels}
                  defaultArr={instanceDefaultId}
                  arrNames={instanceNameById}
                />
              ),
            } as ColumnDef<SportsActivityRow>,
          ]
        : []),
      {
        header: "Language",
        accessorKey: "language",
        cell: ({ row: { original } }) =>
          original.language ? (
            <Badge>
              <Language.Text value={original.language} long></Language.Text>
            </Badge>
          ) : null,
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
        cell: ({ row: { original } }) => {
          const { matches, dont_matches: dont } = original;
          if (matches.length || dont.length) {
            return <StateIcon matches={matches} dont={dont} isHistory={true} />;
          }
          return null;
        },
      },
      {
        header: "Date",
        accessorKey: "timestamp",
        cell: ({ row: { original } }) =>
          original.timestamp ? (
            <TextPopover text={original.parsed_timestamp}>
              <Text>{original.timestamp}</Text>
            </TextPopover>
          ) : null,
      },
      {
        header: "Info",
        accessorKey: "description",
        cell: ({ row: { original } }) => {
          const {
            action,
            description,
            subtitles_path: subtitlesPath,
          } = original;
          const text =
            action === 9 && subtitlesPath
              ? [description, subtitlesPath].filter(Boolean).join(" ")
              : description;
          return text ? (
            <TextPopover text={text}>
              <FontAwesomeIcon size="sm" icon={faInfoCircle} />
            </TextPopover>
          ) : null;
        },
      },
      {
        header: "Upgradable",
        accessorKey: "upgradable",
        cell: ({ row: { original } }) =>
          original.upgradable ? (
            <TextPopover text="This Subtitle File Is Eligible For An Upgrade.">
              <FontAwesomeIcon size="sm" icon={faRecycle} />
            </TextPopover>
          ) : null,
      },
      {
        header: "Excluded",
        id: "exclude",
        cell: ({ row: { original } }) => {
          // Only a provider download can be excluded: an exclusion names the
          // release, and a deletion, upload or sync has none to name.
          if (
            ![1, 2, 3].includes(original.action ?? -1) ||
            !original.provider ||
            !original.subs_id ||
            (original.origin === "source" &&
              (!original.source_id ||
                !original.source_item_id ||
                !original.language_key))
          ) {
            return null;
          }
          // A row that already names an exclusion cannot be excluded again:
          // the repeat queues a second job and a replacement search for a
          // release the instance has been told to skip.
          return (
            <ActionIcon
              aria-label="Exclude"
              variant="subtle"
              color="red"
              disabled={original.blacklisted}
              onClick={() => setPending(original)}
            >
              <FontAwesomeIcon size="sm" icon={faFileExcel} />
            </ActionIcon>
          );
        },
      },
    ],
    [
      multiInstance,
      sourceActivity,
      labels,
      instanceNameById,
      instanceDefaultId,
    ],
  );

  if (isLoading) return null;
  if (!activity) {
    return (
      <Container px={0} fluid>
        <Text p="md">
          Enable a Sportarr instance in Connections to view sports.
        </Text>
      </Container>
    );
  }

  return (
    <>
      <HistoryView
        name="Sports"
        query={filteredQuery}
        columns={columns}
        getRowId={(row) => `${row.origin ?? "arr"}:${row.id}`}
        toolbar={
          <Stack gap="xs" mb="xs">
            <SportsActivityFilters
              language={language}
              onLanguageChange={setLanguage}
              provider={provider}
              onProviderChange={setProvider}
              extra={
                <Select
                  label="Action"
                  clearable
                  value={action}
                  onChange={setAction}
                  data={SPORTS_HISTORY_ACTIONS.map(([value, label]) => ({
                    value,
                    label,
                  }))}
                />
              }
              actionLabel={arrEnabled ? "Search upgrades" : undefined}
              actionLoading={run.isPending}
              onAction={(selected) =>
                run.mutate({ path: "/upgrade", owner: selected })
              }
            />
            <SportsJobFeedback queued={run.data} owner={run.variables?.owner} />
            <Group justify="space-between" wrap="wrap">
              <HistoryOriginFilter
                mediaType="sports"
                providers={[]}
                providerFilter={provider || null}
                onProviderChange={(v) => setProvider(v ?? "")}
                originFilter={originFilter}
                onOriginChange={setOriginFilter}
                showProviderSelect={false}
              />
              <Switch
                label="Show Embedded Source records"
                checked={includeEmbedded}
                onChange={(event) =>
                  setIncludeEmbedded(event.currentTarget.checked)
                }
              ></Switch>
            </Group>
          </Stack>
        }
      ></HistoryView>
      <Modal
        opened={pending !== null}
        onClose={() => setPending(null)}
        title="Exclude sports release"
        centered
      >
        <Stack>
          <Text>
            {pending?.origin === "source"
              ? "Exclude this provider release for source sports events? The current subtitle file will stay on disk."
              : EXCLUDE_PROMPT}
          </Text>
          {excludeSource.isError && (
            <Text c="red">{sourceError(excludeSource.error)}</Text>
          )}
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setPending(null)}>
              Cancel
            </Button>
            <Button
              color="red"
              loading={run.isPending || excludeSource.isPending}
              onClick={() => {
                if (!pending) return;
                if (pending.origin === "source") {
                  const {
                    source_item_id: itemId,
                    source_id: sourceId,
                    language_key: language,
                    provider,
                    subs_id: releaseId,
                  } = pending;
                  if (itemId && sourceId && language && provider && releaseId) {
                    excludeSource.mutate(
                      () =>
                        sports.excludeSourceHistory(pending.id, {
                          source_id: sourceId,
                          source_item_id: itemId,
                          language,
                          provider,
                          subs_id: releaseId,
                        }),
                      {
                        onSuccess: () => setPending(null),
                      },
                    );
                  }
                  return;
                }
                run.mutate(
                  {
                    path: `/history/${pending.id}/blacklist`,
                    owner: pending.arr_instance_id,
                  },
                  { onSuccess: () => setPending(null) },
                );
              }}
            >
              Exclude release
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
};

export default SportsHistoryView;

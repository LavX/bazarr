import { FunctionComponent, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import {
  Anchor,
  Badge,
  Button,
  Container,
  Group,
  Modal,
  Stack,
  Text,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { faTrash } from "@fortawesome/free-solid-svg-icons";
import { ColumnDef } from "@tanstack/react-table";
import { usePermissions } from "@/apis/hooks";
import { useArrInstanceLabels } from "@/apis/hooks/arrInstances";
import { useInstanceName } from "@/apis/hooks/site";
import {
  sportsActivityLink,
  SportsActivityRow,
  sportsRowOwner,
  useRemoveSportsExclusion,
  useSportsActivityScope,
  useSportsAvailability,
  useSportsBlacklistPagination,
} from "@/apis/hooks/sports";
import { QueryPageTable } from "@/components";
import MutateAction from "@/components/async/MutateAction";
import Language from "@/components/bazarr/Language";
import SourceBadge from "@/components/bazarr/SourceBadge";
import TextPopover from "@/components/TextPopover";
import SportsActivityFilters from "@/pages/views/SportsActivityFilters";

// Built as its own page on the shared paginated table, like the Series and
// Movies exclusion pages. It used to be one branch of a component shared with
// Wanted and History, so it inherited their columns and none of the paging or
// styling the other two exclusion pages have.
const BlacklistSportsView: FunctionComponent = () => {
  const { can } = usePermissions();
  const canManage = can("library.manage");
  const { activity, sourceActivity, isLoading } = useSportsAvailability();
  const [params] = useSearchParams();
  const { owner, includeSources, sourceKeys, labels } =
    useSportsActivityScope(true);
  const eventId = params.get("event_id")
    ? Number(params.get("event_id"))
    : undefined;

  const [language, setLanguage] = useState("");
  const [provider, setProvider] = useState("");
  const [confirmClear, setConfirmClear] = useState<
    number | MediaSourceKey | "all" | null
  >(null);
  // The bulk clear needs its own pending flag. `remove` is one shared mutation
  // object, so keying the Remove All button off remove.isPending made it spin
  // whenever any single row was removed.
  const [clearing, setClearing] = useState(false);
  // Likewise the confirmation line: remove.isSuccess stays true forever once
  // the first removal succeeds, so the notice never went away. This clears
  // when another removal starts.
  const [removedNotice, setRemovedNotice] = useState(false);

  const query = useSportsBlacklistPagination({
    owner,
    includeSources,
    sourceKeys,
    eventId,
    language,
    provider,
  });
  const remove = useRemoveSportsExclusion();
  const {
    multiInstance,
    nameById: instanceNameById,
    defaultId: instanceDefaultId,
  } = useArrInstanceLabels("sportarr");

  const columns = useMemo<ColumnDef<SportsActivityRow>[]>(
    () => [
      {
        header: "Name",
        accessorKey: "title",
        cell: ({ row: { original } }) => {
          const part =
            original.partName ||
            (original.partNumber && original.partNumber > 0
              ? `Part ${original.partNumber}`
              : null);
          // Built as one string, not two adjacent JSX children: React would
          // otherwise emit separate text nodes and the title would no longer
          // be matchable (or selectable) as a single label. Same rule the
          // events table applies, so two parts of one event read apart here
          // the way they do in the library.
          const label = part ? `${original.title} (${part})` : original.title;
          const link = sportsActivityLink(original);
          if (!link) return <Text size="sm">{label}</Text>;
          return (
            <Anchor className="table-primary" component={Link} to={link}>
              {label}
            </Anchor>
          );
        },
      },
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
      ...(canManage
        ? [
            {
              id: "remove",
              // MutateAction, not a bare ActionIcon driven by remove.isPending: the
              // mutation object is shared by every row, so one click spun every
              // trash icon in the table and the Remove All button with it. This is
              // what the movies exclusion table already uses, and it keeps the
              // spinner on the button that was actually clicked.
              cell: ({ row: { original } }) => (
                <MutateAction
                  label="Remove exclusion"
                  icon={faTrash}
                  mutation={remove}
                  disabled={
                    original.origin === "source" && !original.removal_key
                  }
                  args={() => {
                    setRemovedNotice(false);
                    if (original.origin === "source") {
                      return original.removal_key
                        ? {
                            origin: "source" as const,
                            id: original.id,
                            removalKey: original.removal_key,
                          }
                        : null;
                    }
                    return { owner: original.arr_instance_id, id: original.id };
                  }}
                  onSuccess={() => setRemovedNotice(true)}
                ></MutateAction>
              ),
            } as ColumnDef<SportsActivityRow>,
          ]
        : []),
    ],
    [
      canManage,
      multiInstance,
      sourceActivity,
      labels,
      instanceNameById,
      instanceDefaultId,
      remove,
    ],
  );

  useDocumentTitle(`Sports Excluded - ${useInstanceName()}`);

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
    <Container fluid px={0}>
      <Stack gap="xs">
        <SportsActivityFilters
          language={language}
          onLanguageChange={setLanguage}
          provider={provider}
          onProviderChange={setProvider}
          actionLabel={canManage ? "Remove All" : undefined}
          actionColor="red"
          actionDisabled={query.paginationStatus.totalCount === 0}
          actionLoading={clearing}
          onAction={canManage ? setConfirmClear : undefined}
          onSourceAction={canManage ? setConfirmClear : undefined}
          onAllSourcesAction={
            canManage ? () => setConfirmClear("all") : undefined
          }
        />
        {removedNotice && (
          <Text size="sm">
            Exclusion removed. The release is eligible for future searches.
          </Text>
        )}
        <QueryPageTable
          tableStyles={{ emptyText: "Nothing Excluded for Sports" }}
          columns={columns}
          query={query}
          getRowId={(row) => `${row.origin ?? "arr"}:${row.id}`}
        ></QueryPageTable>
      </Stack>
      <Modal
        opened={confirmClear !== null}
        onClose={() => setConfirmClear(null)}
        title="Clear sports exclusions"
        centered
      >
        <Stack>
          <Text>
            {confirmClear === "all"
              ? "Allow every excluded release across all sports libraries again? "
              : `Allow every excluded release for this ${typeof confirmClear === "string" ? "source" : "instance"} again? `}
            Removing an exclusion does not bring the subtitle back; it makes
            that release eligible for a future search.
          </Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirmClear(null)}>
              Cancel
            </Button>
            <Button
              color="red"
              loading={clearing}
              onClick={() => {
                if (confirmClear === null) return;
                setClearing(true);
                setRemovedNotice(false);
                remove.mutate(
                  confirmClear === "all"
                    ? { origin: "source", all: true }
                    : typeof confirmClear === "string"
                      ? { origin: "source", sourceKey: confirmClear }
                      : { owner: confirmClear },
                  {
                    onSuccess: () => {
                      setConfirmClear(null);
                      setRemovedNotice(true);
                    },
                    onSettled: () => setClearing(false),
                  },
                );
              }}
            >
              Clear exclusions
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Container>
  );
};

export default BlacklistSportsView;

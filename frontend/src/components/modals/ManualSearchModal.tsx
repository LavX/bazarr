import React, { useCallback, useMemo, useState } from "react";

/**
 * The sentence a failed request came back with.
 *
 * The request layer reads the backend's own `message` off a failed response and
 * puts it on the error (`apis/raw/client.ts`), and it deliberately does not
 * raise a notification for 409 and 412 so the caller can say something more
 * useful than "Error 409". Before this, the caller threw the error away and
 * showed a fixed sentence, so a failure that knew exactly why it failed arrived
 * as a shrug.
 */
function failureText(error: unknown): string {
  return error instanceof Error && error.message
    ? error.message
    : "The request failed and said nothing further.";
}

import {
  Alert,
  Anchor,
  Badge,
  Button,
  Code,
  Collapse,
  Divider,
  Group,
  Stack,
  Text,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import {
  faCaretDown,
  faCloudDownloadAlt,
  faDownload,
  faInfoCircle,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { UseQueryResult } from "@tanstack/react-query";
import { ColumnDef } from "@tanstack/react-table";
import { isString } from "lodash";
import { Action } from "@/components";
import { isUserOwnedSubtitleProvider } from "@/components/bazarr/HistoryProvider";
import Language from "@/components/bazarr/Language";
import type { SportsSearchTarget } from "@/components/modals/SportsSearchModal";
import StateIcon from "@/components/StateIcon";
import PageTable from "@/components/tables/PageTable";
import { withModal } from "@/modules/modals";
import { GetItemId } from "@/utilities";
import { safeHttpUrl } from "@/utilities/url";

// A sports caller may hold only the ids and the profile, not a whole event:
// the wanted page opens this from a row. It reads sceneName optionally and
// keys on league_id, both of which survive the narrower shape.
export type SourceSearchTarget = {
  origin: "source";
  id: number;
  path: string;
  sceneName?: string;
};
type SupportType =
  | Item.Movie
  | Item.Episode
  | SportsSearchTarget
  | SourceSearchTarget;

type ManualSearchQueryResult = Pick<
  UseQueryResult<SearchResultType[] | undefined>,
  "data" | "isFetching" | "isError" | "error"
> & {
  refetch: () => Promise<unknown>;
  providers?: Array<
    Omit<System.ProviderSearchOutcome, "status"> & { status: string }
  >;
};

interface Props<T extends SupportType> {
  download: (item: T, result: SearchResultType) => Promise<void>;
  query: (id?: number) => ManualSearchQueryResult;
  item: T;
  searchDisabled?: boolean;
  preventRepeatDownload?: boolean;
}

function providerOutcomeLabel(status: string): string {
  switch (status) {
    case "found":
      return "Results found";
    case "empty":
      return "No results";
    case "failed":
      return "Failed";
    case "throttled":
      return "Throttled";
    case "busy":
      return "Busy";
    case "excluded":
      return "Excluded";
    default:
      return "Unknown";
  }
}

// Stable identity for a search result. SearchResultType has no id field, so we
// derive one from provider + url + release name. Keying downloaded state on this
// (instead of the row index) keeps the "already downloaded" highlight attached to
// the correct subtitle after "Search Again" reorders or replaces results.
function getResultKey(result: SearchResultType): string {
  return [result.provider, result.url ?? "", result.release_info[0] ?? ""].join(
    "|",
  );
}

// Declared at module scope so its component type is stable across renders.
// If declared inside ManualSearchView, React would unmount/remount every cell
// (losing the expanded "open" state) whenever the parent re-renders.
const ReleaseInfoCell = React.memo(
  ({ releaseInfo }: { releaseInfo: string[] }) => {
    const [open, setOpen] = useState(false);

    const items = useMemo(
      () => releaseInfo.slice(1).map((v, idx) => <Text key={idx}>{v}</Text>),
      [releaseInfo],
    );

    if (releaseInfo.length === 0) {
      return <Text c="var(--bz-text-tertiary)">Cannot get release info</Text>;
    }

    if (releaseInfo.length === 1) {
      return (
        <Text className="table-primary" span>
          {releaseInfo[0]}
        </Text>
      );
    }

    return (
      <Stack gap={0}>
        <UnstyledButton
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((o) => !o)}
          style={{ textAlign: "left" }}
        >
          <Text className="table-primary" span>
            {releaseInfo[0]}{" "}
            <FontAwesomeIcon
              icon={faCaretDown}
              rotation={open ? 180 : undefined}
            />
          </Text>
        </UnstyledButton>
        <Collapse expanded={open}>
          <>{items}</>
        </Collapse>
      </Stack>
    );
  },
);
ReleaseInfoCell.displayName = "ReleaseInfoCell";

export function ManualSearchView<T extends SupportType>(props: Props<T>) {
  const { download, query: useSearch, item } = props;

  const [searchStarted, setSearchStarted] = useState(false);

  const itemId = useMemo(
    () =>
      "origin" in item && item.origin === "source"
        ? item.id
        : "league_id" in item
          ? item.id
          : GetItemId(item),
    [item],
  );

  const results = useSearch(searchStarted ? itemId : undefined);

  const haveResult = results.data !== undefined;

  const search = useCallback(() => {
    setSearchStarted(true);

    void results.refetch();
  }, [results]);

  // The key of the row whose download is running, so the spinner sits on the
  // row that was clicked while every Get button is held off. A boolean would
  // put no spinner anywhere, and the row is the only thing that says which
  // result is being fetched.
  const [downloadingKey, setDownloadingKey] = useState<string | null>(null);
  const downloading = downloadingKey !== null;
  const [downloadedKey, setDownloadedKey] = useState<string | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);

  const columns = useMemo<ColumnDef<SearchResultType>[]>(
    () => [
      {
        header: "Score",
        accessorKey: "score",
        cell: ({
          row: {
            original: { score },
          },
        }) => {
          return <Text className="table-no-wrap">{score}%</Text>;
        },
      },
      {
        header: "Language",
        accessorKey: "language",
        cell: ({
          row: {
            original: { language, hearing_impaired: hi, forced },
          },
        }) => {
          const lang: Language.Info = {
            code2: language,
            hi: hi === "True",
            forced: forced === "True",
            name: "",
          };
          return (
            <Badge>
              <Language.Text value={lang}></Language.Text>
            </Badge>
          );
        },
      },
      {
        header: "Provider",
        accessorKey: "provider",
        cell: ({
          row: {
            original: {
              provider,
              url,
              ai_translated: aiTranslated,
              machine_translated: machineTranslated,
            },
          },
        }) => {
          const value = provider;
          const safeUrl = safeHttpUrl(url);
          const userOwned = isUserOwnedSubtitleProvider(provider);
          const showMt = !userOwned && machineTranslated === true;
          const showAi = !userOwned && !showMt && aiTranslated === true;

          const nameNode = safeUrl ? (
            <Anchor
              className="table-no-wrap"
              href={safeUrl}
              target="_blank"
              rel="noopener noreferrer"
            >
              {value}
            </Anchor>
          ) : (
            <Text>{value}</Text>
          );

          return (
            <Group gap={5} wrap="nowrap">
              {nameNode}
              {showMt && (
                <Tooltip label="Machine-translated by provider">
                  <Badge
                    size="xs"
                    variant="light"
                    color="orange"
                    aria-label="Machine-translated by provider"
                  >
                    MT
                  </Badge>
                </Tooltip>
              )}
              {showAi && (
                <Tooltip label="AI-translated by provider">
                  <Badge
                    size="xs"
                    variant="light"
                    color="violet"
                    aria-label="AI-translated by provider"
                  >
                    AI
                  </Badge>
                </Tooltip>
              )}
            </Group>
          );
        },
      },
      {
        header: "Release",
        accessorKey: "release_info",
        cell: ({
          row: {
            original: { release_info: releaseInfo },
          },
        }) => {
          return <ReleaseInfoCell releaseInfo={releaseInfo} />;
        },
      },
      {
        header: "Uploader",
        accessorKey: "uploader",
        cell: ({
          row: {
            original: { uploader },
          },
        }) => {
          return <Text className="table-no-wrap">{uploader ?? "-"}</Text>;
        },
      },
      {
        header: "Match",
        accessorKey: "matches",
        cell: (row) => {
          const { matches, dont_matches: dont } = row.row.original;
          return (
            <StateIcon
              matches={matches}
              dont={dont}
              isHistory={false}
            ></StateIcon>
          );
        },
      },
      {
        header: "Get",
        accessorKey: "subtitle",
        cell: ({ row }) => {
          const result = row.original;
          const resultKey = getResultKey(result);
          const isDownloaded = downloadedKey === resultKey;
          return (
            <Action
              label="Download"
              icon={isDownloaded ? faCloudDownloadAlt : faDownload}
              color={isDownloaded ? "brand" : "gray"}
              isLoading={downloadingKey === resultKey}
              disabled={
                item === null ||
                downloading ||
                (props.preventRepeatDownload && isDownloaded)
              }
              onClick={async () => {
                if (!item) return;

                setDownloadingKey(resultKey);
                setDownloadError(null);
                try {
                  await download(item, result);
                  setDownloadedKey(resultKey);
                } catch (error) {
                  setDownloadError(failureText(error));
                } finally {
                  setDownloadingKey(null);
                }
              }}
            ></Action>
          );
        },
      },
    ],
    [
      download,
      item,
      downloadedKey,
      downloading,
      downloadingKey,
      props.preventRepeatDownload,
    ],
  );

  const bSceneNameAvailable =
    isString(item.sceneName) && item.sceneName.length !== 0;

  const searchButtonText = useMemo(() => {
    if (results.isFetching) {
      return "Searching";
    }

    return searchStarted ? "Search Again" : "Search";
  }, [results.isFetching, searchStarted]);

  return (
    <Stack>
      <Alert
        title="Resource"
        color="gray"
        icon={<FontAwesomeIcon icon={faInfoCircle}></FontAwesomeIcon>}
      >
        <Text size="sm">{item?.path}</Text>
        <Divider hidden={!bSceneNameAvailable} my="xs"></Divider>
        <Code hidden={!bSceneNameAvailable}>{item?.sceneName}</Code>
      </Alert>
      <Collapse expanded={haveResult && !results.isFetching}>
        {results.providers && results.providers.length > 0 && (
          <Stack gap="xs" mb="md" aria-label="Provider outcomes">
            {results.providers.map((provider) => (
              <Group
                key={provider.name}
                justify="space-between"
                gap="sm"
                data-testid="provider-outcome"
                data-status={provider.status}
                style={
                  provider.status === "failed"
                    ? {
                        backgroundColor: "rgba(250, 82, 82, 0.08)",
                        borderRadius: "var(--mantine-radius-sm)",
                        padding: "0.25rem 0.5rem",
                      }
                    : undefined
                }
              >
                <Text c={provider.status === "empty" ? "dimmed" : undefined}>
                  {provider.name}
                </Text>
                <Text
                  size="sm"
                  c={provider.status === "failed" ? "#fa5252" : "dimmed"}
                >
                  {providerOutcomeLabel(provider.status)}
                </Text>
              </Group>
            ))}
          </Stack>
        )}
        <PageTable
          autoScroll={false}
          tableStyles={{ emptyText: "No result", placeholder: 10 }}
          columns={columns}
          data={results.data ?? []}
        ></PageTable>
      </Collapse>
      {downloadError && <Alert color="red">{downloadError}</Alert>}
      {results.isError && (
        <Alert color="red">{failureText(results.error)}</Alert>
      )}
      <Divider></Divider>
      <Button
        disabled={props.searchDisabled}
        loading={results.isFetching}
        fullWidth
        onClick={search}
      >
        {searchButtonText}
      </Button>
    </Stack>
  );
}

export const MovieSearchModal = withModal<Props<Item.Movie>>(
  ManualSearchView,
  "movie-manual-search",
  { title: "Search Subtitles", size: "calc(100dvw - 4rem)" },
);
export const EpisodeSearchModal = withModal<Props<Item.Episode>>(
  ManualSearchView,
  "episode-manual-search",
  { title: "Search Subtitles", size: "calc(100dvw - 4rem)" },
);

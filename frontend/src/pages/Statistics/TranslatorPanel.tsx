/* eslint-disable camelcase -- transport names. */
import { FunctionComponent, useState } from "react";
import {
  Alert,
  Group,
  SegmentedControl,
  SimpleGrid,
  Skeleton,
  Stack,
  Table,
  Text,
  ThemeIcon,
} from "@mantine/core";
import { faPlugCircleXmark } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  useTranslationRouteStatus,
  useTranslationStats,
} from "@/apis/hooks/translation";
import { money } from "@/pages/Translation/model";
import type { TranslationStatsTimeFrame } from "@/types/translation";
import PanelCard from "./components/PanelCard";
import StatTile from "./components/StatTile";
import { formatDurationMs } from "./utils";

const TIME_FRAME_OPTIONS: {
  value: TranslationStatsTimeFrame;
  label: string;
}[] = [
  { value: "week", label: "7 days" },
  { value: "month", label: "30 days" },
  { value: "trimester", label: "90 days" },
  { value: "year", label: "1 year" },
  { value: "all", label: "All time" },
];

const BACKEND_LABELS: Record<string, string> = {
  openrouter: "OpenRouter",
  claude_code: "Claude Code",
  codex_cli: "Codex CLI",
  opencode: "OpenCode",
  openai_compatible: "OpenAI-compatible",
  openai: "OpenAI",
  anthropic: "Anthropic",
  gemini: "Gemini",
  deepl: "DeepL",
  lingarr: "Lingarr",
  google_translate: "Google Translate",
};

function formatBackendLabel(backendType: string): string {
  if (!backendType) return "Unknown";
  return BACKEND_LABELS[backendType] ?? backendType.replace(/_/g, " ");
}

let languageNames: Intl.DisplayNames | null = null;

function formatLanguageName(code: string | null): string {
  if (!code) return "Unknown";
  try {
    languageNames ??= new Intl.DisplayNames(["en"], { type: "language" });
    return languageNames.of(code) ?? code;
  } catch {
    return code;
  }
}

const RuntimeTranslatorPanel: FunctionComponent = () => {
  const [timeFrame, setTimeFrame] =
    useState<TranslationStatsTimeFrame>("month");
  const stats = useTranslationStats(timeFrame, true);

  if (stats.isError) {
    return (
      <Alert color="red" title="Translator statistics could not be loaded">
        Reload this page to retry.
      </Alert>
    );
  }

  if (stats.isPending || !stats.data) {
    return (
      <Stack gap="lg">
        <Group justify="flex-end">
          <Skeleton height={32} width={320} />
        </Group>
        <SimpleGrid cols={{ base: 1, xs: 2, lg: 4 }}>
          <Skeleton height={92} radius="md" />
          <Skeleton height={92} radius="md" />
          <Skeleton height={92} radius="md" />
          <Skeleton height={92} radius="md" />
        </SimpleGrid>
        <Skeleton height={280} radius="md" />
      </Stack>
    );
  }

  const { totals, month, queue, daily, by_model, by_language_pair } =
    stats.data;

  return (
    <Stack gap="lg">
      <Group justify="space-between" align="center" wrap="wrap" gap="sm">
        <Text size="xs" c="dimmed">
          Recorded by the Bazarr+ translation runtime across configured engines
          and back ends.
        </Text>
        <SegmentedControl
          size="xs"
          value={timeFrame}
          onChange={(value) => setTimeFrame(value as TranslationStatsTimeFrame)}
          data={TIME_FRAME_OPTIONS}
          aria-label="Translator statistics time frame"
        />
      </Group>

      <SimpleGrid cols={{ base: 1, xs: 2, lg: 4 }}>
        <StatTile
          label="Cost"
          value={money(totals.cost)}
          hint={`${totals.total_tokens.toLocaleString()} tokens`}
        />
        <StatTile
          label="Month spend"
          value={money(month.spent)}
          hint={
            month.cap !== null
              ? `of ${money(month.cap)} cap (${month.key})`
              : month.key
          }
        />
        <StatTile
          label="Running"
          value={queue.running}
          color={queue.running > 0 ? "blue" : undefined}
          hint={
            queue.limit !== null
              ? `limit ${queue.limit} concurrent`
              : "active translations"
          }
        />
        <StatTile
          label="Queued"
          value={queue.pending}
          hint="waiting or awaiting retry"
        />
      </SimpleGrid>

      <SimpleGrid cols={{ base: 1, xs: 2, lg: 4 }}>
        <StatTile
          label="Completed"
          value={totals.completed}
          color="green"
          hint={
            totals.avg_duration_seconds !== null
              ? `avg ${formatDurationMs(totals.avg_duration_seconds * 1000)}`
              : undefined
          }
        />
        <StatTile
          label="Partial"
          value={totals.partial}
          color={totals.partial > 0 ? "yellow" : undefined}
        />
        <StatTile
          label="Failed"
          value={totals.failed}
          color={totals.failed > 0 ? "red" : undefined}
        />
        <StatTile
          label="Failovers"
          value={totals.failovers}
          color={totals.failovers > 0 ? "orange" : undefined}
          hint={`${totals.batches.toLocaleString()} batches processed`}
        />
      </SimpleGrid>

      <PanelCard
        title="Translations per day"
        caveat="Completed, partial, and failed translation jobs bucketed by day."
      >
        {daily.length === 0 ? (
          <Text size="sm" c="dimmed">
            No translation jobs in this period.
          </Text>
        ) : (
          <div style={{ width: "100%", height: 240 }}>
            <ResponsiveContainer>
              <BarChart data={daily}>
                <CartesianGrid strokeDasharray="3 3" opacity={0.2} />
                <XAxis dataKey="date" tick={{ fontSize: 11 }} minTickGap={24} />
                <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
                <Tooltip />
                <Legend verticalAlign="top" />
                <Bar
                  dataKey="completed"
                  stackId="jobs"
                  name="Completed"
                  fill="#40c057"
                />
                <Bar
                  dataKey="partial"
                  stackId="jobs"
                  name="Partial"
                  fill="#fab005"
                />
                <Bar
                  dataKey="failed"
                  stackId="jobs"
                  name="Failed"
                  fill="#fa5252"
                />
              </BarChart>
            </ResponsiveContainer>
          </div>
        )}
      </PanelCard>

      <PanelCard
        title="Usage by model"
        caveat="Tokens, batches, and recorded cost across every back end and model used in this period."
      >
        {by_model.length === 0 ? (
          <Text size="sm" c="dimmed">
            No translation jobs recorded in this period.
          </Text>
        ) : (
          <Table.ScrollContainer
            minWidth={560}
            role="region"
            aria-label="Usage by model"
            tabIndex={0}
          >
            <Table>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th scope="col">Backend</Table.Th>
                  <Table.Th scope="col">Model</Table.Th>
                  <Table.Th scope="col">Jobs</Table.Th>
                  <Table.Th scope="col">Batches</Table.Th>
                  <Table.Th scope="col">Tokens</Table.Th>
                  <Table.Th scope="col">Cost</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {by_model.map((row) => (
                  <Table.Tr key={`${row.backend_type}:${row.model}`}>
                    <Table.Td>
                      <Text size="sm">
                        {formatBackendLabel(row.backend_type)}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm">{row.model}</Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm" c="dimmed">
                        {row.jobs.toLocaleString()}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm" c="dimmed">
                        {row.batches.toLocaleString()}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm" c="dimmed">
                        {row.tokens.toLocaleString()}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm">{money(row.cost)}</Text>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}
      </PanelCard>

      {by_language_pair.length > 0 && (
        <PanelCard
          title="Language pairs"
          caveat="Translation volume grouped by source and target language."
        >
          <Table.ScrollContainer
            minWidth={520}
            role="region"
            aria-label="Language pairs"
            tabIndex={0}
          >
            <Table>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th scope="col">Language pair</Table.Th>
                  <Table.Th scope="col">Jobs</Table.Th>
                  <Table.Th scope="col">Completed</Table.Th>
                  <Table.Th scope="col">Tokens</Table.Th>
                  <Table.Th scope="col">Cost</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {by_language_pair.map((row) => (
                  <Table.Tr
                    key={`${row.source_language ?? "unknown"}:${row.target_language}`}
                  >
                    <Table.Td>
                      <Text size="sm">
                        {`${formatLanguageName(row.source_language)} to ${formatLanguageName(row.target_language)}`}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm" c="dimmed">
                        {row.jobs.toLocaleString()}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm" c="dimmed">
                        {row.completed.toLocaleString()}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm" c="dimmed">
                        {row.tokens.toLocaleString()}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm">{money(row.cost)}</Text>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </PanelCard>
      )}
    </Stack>
  );
};

const TranslatorPanel: FunctionComponent = () => {
  const { runtime, isError } = useTranslationRouteStatus();

  if (runtime === "ready") {
    return <RuntimeTranslatorPanel />;
  }

  if (runtime === "unavailable") {
    return (
      <Alert
        color="gray"
        icon={
          <ThemeIcon variant="transparent" color="gray">
            <FontAwesomeIcon icon={faPlugCircleXmark} />
          </ThemeIcon>
        }
        title="Translation runtime unavailable"
      >
        The translation runtime could not start. Check the Translation page or
        system logs to see why.
      </Alert>
    );
  }

  if (isError) {
    return (
      <Alert color="red" title="Translator status could not be loaded">
        Reload this page to retry.
      </Alert>
    );
  }

  if (runtime === undefined) {
    return (
      <Stack gap="lg">
        <SimpleGrid cols={{ base: 1, xs: 2, lg: 4 }}>
          <Skeleton height={92} radius="md" />
          <Skeleton height={92} radius="md" />
          <Skeleton height={92} radius="md" />
          <Skeleton height={92} radius="md" />
        </SimpleGrid>
        <Skeleton height={240} radius="md" />
      </Stack>
    );
  }

  return <RuntimeTranslatorPanel />;
};

export default TranslatorPanel;

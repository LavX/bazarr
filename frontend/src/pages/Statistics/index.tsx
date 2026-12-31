import { FunctionComponent, useState } from "react";
import { Container, Stack, Tabs } from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import {
  faChartColumn,
  faLanguage,
  faPlug,
  faStar,
  faTowerBroadcast,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useDistSettings } from "@/apis/hooks";
import { useAppTitle } from "@/apis/hooks/site";
import DistributionHubOverview from "@/pages/DistributionHub/OverviewPanel";
import MetricsFilters from "./components/MetricsFilters";
import ActivityPanel from "./ActivityPanel";
import { defaultStatisticsFilters, StatisticsFilters } from "./filters";
import ProvidersPanel from "./ProvidersPanel";
import QualityPanel from "./QualityPanel";
import TranslatorPanel from "./TranslatorPanel";

type TabKey =
  | "activity"
  | "providers"
  | "quality"
  | "distribution"
  | "translator";

/** Tabs driven by the history filters. Distribution and Translator are not. */
const FILTERED_TABS: TabKey[] = ["activity", "providers", "quality"];

const StatisticsView: FunctionComponent = () => {
  const [tab, setTab] = useState<TabKey>("activity");
  const [filters, setFilters] = useState<StatisticsFilters>(
    defaultStatisticsFilters,
  );
  const { data: distSettings } = useDistSettings();

  useDocumentTitle(`Statistics - ${useAppTitle()} (System)`);

  const [visitedTabs, setVisitedTabs] = useState<Set<TabKey>>(
    () => new Set([tab]),
  );

  // Hide the distribution tab while the endpoint is off: compat_usage is only
  // written when it is serving, so the chart would be a flat zero line that
  // reads as "usage stopped" rather than "never started".
  const showDistribution = distSettings?.enabled ?? false;

  return (
    <Container fluid px="md">
      <Stack gap="md">
        <Tabs
          value={tab}
          onChange={(v) => {
            if (!v) return;
            const next = v as TabKey;
            setTab(next);
            setVisitedTabs((prev) =>
              prev.has(next) ? prev : new Set(prev).add(next),
            );
          }}
        >
          <Tabs.List>
            <Tabs.Tab
              value="activity"
              leftSection={<FontAwesomeIcon icon={faChartColumn} />}
            >
              Activity
            </Tabs.Tab>
            <Tabs.Tab
              value="providers"
              leftSection={<FontAwesomeIcon icon={faPlug} />}
            >
              Providers
            </Tabs.Tab>
            <Tabs.Tab
              value="quality"
              leftSection={<FontAwesomeIcon icon={faStar} />}
            >
              Quality
            </Tabs.Tab>
            {showDistribution && (
              <Tabs.Tab
                value="distribution"
                leftSection={<FontAwesomeIcon icon={faTowerBroadcast} />}
              >
                Distribution
              </Tabs.Tab>
            )}
            <Tabs.Tab
              value="translator"
              leftSection={<FontAwesomeIcon icon={faLanguage} />}
            >
              Translator
            </Tabs.Tab>
          </Tabs.List>

          {/* One filter row for every history-driven tab, so narrowing to a
              provider and then switching tabs keeps that provider selected. */}
          {FILTERED_TABS.includes(tab) && (
            <Container fluid px={0} pt="md">
              <MetricsFilters value={filters} onChange={setFilters} />
            </Container>
          )}

          <Tabs.Panel value="activity" pt="md">
            {(visitedTabs.has("activity") || tab === "activity") && (
              <ActivityPanel filters={filters} />
            )}
          </Tabs.Panel>
          <Tabs.Panel value="providers" pt="md">
            {(visitedTabs.has("providers") || tab === "providers") && (
              <ProvidersPanel filters={filters} />
            )}
          </Tabs.Panel>
          <Tabs.Panel value="quality" pt="md">
            {(visitedTabs.has("quality") || tab === "quality") && (
              <QualityPanel filters={filters} />
            )}
          </Tabs.Panel>
          {showDistribution && (
            <Tabs.Panel value="distribution" pt="md">
              {(visitedTabs.has("distribution") || tab === "distribution") && (
                <DistributionHubOverview />
              )}
            </Tabs.Panel>
          )}
          <Tabs.Panel value="translator" pt="md">
            {(visitedTabs.has("translator") || tab === "translator") && (
              <TranslatorPanel />
            )}
          </Tabs.Panel>
        </Tabs>
      </Stack>
    </Container>
  );
};

export default StatisticsView;

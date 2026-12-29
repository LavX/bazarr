import { FunctionComponent, ReactNode } from "react";
import { Divider, Stack } from "@mantine/core";
import styles from "@/components/hub/hub.module.scss";

interface MyProvidersPanelProps {
  enabledProviders: ReactNode;
  searchBehavior: ReactNode;
  challengeSolvers: ReactNode;
  metadataIntegrations: ReactNode;
}

interface SectionHeaderProps {
  title: string;
  description?: string;
}

const SectionHeader: FunctionComponent<SectionHeaderProps> = ({
  title,
  description,
}) => (
  <div>
    <h3 className={styles.panelTitle} style={{ fontSize: 18 }}>
      {title}
    </h3>
    {description && <p className={styles.panelDescription}>{description}</p>}
  </div>
);

export const MyProvidersPanel: FunctionComponent<MyProvidersPanelProps> = ({
  enabledProviders,
  searchBehavior,
  challengeSolvers,
  metadataIntegrations,
}) => {
  return (
    <Stack gap="xl">
      <Stack gap="md">
        <SectionHeader
          title="Enabled search providers"
          description="Add active subtitle providers from the plus button. Installed plugins do not search until you add them here and save settings."
        />
        {enabledProviders}
      </Stack>

      <Divider color="var(--bz-border-card)" />

      <Stack gap="md" maw={720}>
        <SectionHeader
          title="Search behavior"
          description="Control how enabled providers are queried and how AI-translated subtitles are scored."
        />
        {searchBehavior}
      </Stack>

      <Divider color="var(--bz-border-card)" />

      <Stack gap="md" maw={720}>
        <SectionHeader
          title="Challenge solvers"
          description="Optional helpers for subtitle sites protected by Cloudflare or captcha challenges."
        />
        {challengeSolvers}
      </Stack>

      <Divider color="var(--bz-border-card)" />

      <Stack id="metadata" gap="md" style={{ scrollMarginTop: 100 }}>
        <SectionHeader
          title="Metadata integrations"
          description="Optional metadata providers for Discover browsing and out-of-library title matching."
        />
        {metadataIntegrations}
      </Stack>
    </Stack>
  );
};

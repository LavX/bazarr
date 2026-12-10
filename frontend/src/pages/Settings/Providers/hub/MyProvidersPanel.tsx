import { FunctionComponent, ReactNode } from "react";
import { Stack } from "@mantine/core";
import styles from "@/components/hub/hub.module.scss";

interface MyProvidersPanelProps {
  enabledProviders: ReactNode;
  antiCaptcha: ReactNode;
  integrations: ReactNode;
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
  antiCaptcha,
  integrations,
}) => {
  return (
    <Stack gap="xl">
      <Stack gap="md">
        <SectionHeader
          title="Enabled search providers"
          description="Add shipped providers or active Provider Hub plugins from the same plus button. Installed plugins do not search until you add them here and save settings."
        />
        {enabledProviders}
      </Stack>

      <Stack gap="md">
        <SectionHeader
          title="Anti-captcha"
          description="Required for web-scraper providers (OpenSubtitles.org, Addic7ed, etc.) that gate downloads behind a captcha challenge."
        />
        {antiCaptcha}
      </Stack>

      <Stack gap="md">
        <SectionHeader
          title="Embedded subtitles and metadata"
          description="Special-purpose providers that extract subtitles from media files or supplement metadata. Configure like any other provider."
        />
        {integrations}
      </Stack>
    </Stack>
  );
};

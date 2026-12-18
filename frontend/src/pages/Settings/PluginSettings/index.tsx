import { FunctionComponent } from "react";
import { Link, useParams } from "react-router";
import {
  Alert,
  Button,
  Container,
  Group,
  LoadingOverlay,
  Stack,
  Text,
  Title,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { faPlug } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { usePluginInstallation } from "@/apis/hooks/plugins";
import { usePluginSettings } from "@/apis/hooks/pluginSettings";
import { useAppTitle } from "@/apis/hooks/site";
import { SUBTITLE_PROVIDER_KIND } from "@/apis/raw/plugins";
import { PluginSettingsForm } from "./PluginSettingsForm";
import { PluginSettingsPanel } from "./PluginSettingsPanel";
import { errorStatus, extractErrorMessage } from "./schema";

interface PluginSettingsViewProps {
  /** Overrides the `:pluginId` route parameter. */
  pluginId?: string;
}

const PluginHubButton: FunctionComponent<{ to: string; label: string }> = ({
  to,
  label,
}) => (
  <Group>
    <Button
      component={Link}
      to={to}
      leftSection={<FontAwesomeIcon icon={faPlug} />}
    >
      {label}
    </Button>
  </Group>
);

function pluginHubLink(kind: string | undefined, installed: boolean) {
  if (kind === SUBTITLE_PROVIDER_KIND) {
    return { to: "/subtitle-hub", label: "Open Subtitle Hub" };
  }
  if (kind) {
    const query = installed
      ? `tab=installed&type=${encodeURIComponent(kind)}`
      : `type=${encodeURIComponent(kind)}`;
    return { to: `/plugin-hub?${query}`, label: "Open Plugin Hub" };
  }
  return {
    to: installed ? "/plugin-hub?tab=installed" : "/plugin-hub",
    label: "Open Plugin Hub",
  };
}

/** Renders the settings page any installed plugin declares in its manifest. */
const PluginSettingsView: FunctionComponent<PluginSettingsViewProps> = ({
  pluginId: pluginIdProp,
}) => {
  const params = useParams();
  const pluginId = pluginIdProp ?? params.pluginId ?? "";
  const { data, isLoading, isError, error, refetch } =
    usePluginSettings(pluginId);

  const settingsNotFound = isError && errorStatus(error) === 404;
  // GET /api/plugins/:id/settings returns 404 both when absent and when installed
  // without a settings page; look up the installation record only on 404.
  const installationQuery = usePluginInstallation(
    settingsNotFound && pluginId ? pluginId : null,
  );
  const checkingInstallation =
    settingsNotFound && Boolean(pluginId) && installationQuery.isLoading;
  const installedRecord = settingsNotFound ? installationQuery.data : undefined;
  const hasNoSettingsPageMessage =
    settingsNotFound &&
    /no settings page/i.test(extractErrorMessage(error, ""));

  const resolvedKind = data?.kind ?? installedRecord?.kind;
  const title =
    data?.settings_page?.title ||
    data?.name ||
    installedRecord?.name ||
    pluginId;
  const appTitle = useAppTitle();
  useDocumentTitle(`${title} - ${appTitle}`);

  const noSettingsPage =
    (data !== undefined && !data.settings_page && !data.ui_settings_panel) ||
    (settingsNotFound &&
      !checkingInstallation &&
      (Boolean(installedRecord) || hasNoSettingsPageMessage));
  const notInstalled =
    (data !== undefined && !data.installed) ||
    (settingsNotFound && !checkingInstallation && !noSettingsPage);

  let body;
  if (notInstalled) {
    const hub = pluginHubLink(resolvedKind, false);
    const hubName =
      resolvedKind === SUBTITLE_PROVIDER_KIND ? "Subtitle Hub" : "Plugin Hub";
    body = (
      <Stack gap="md">
        <Title order={2}>{title}</Title>
        <Alert color="blue" title="Plugin Not Installed">
          <Stack gap="xs">
            <Text size="sm">
              {`Install the ${title} plugin from ${hubName} to configure it here.`}
            </Text>
            <PluginHubButton to={hub.to} label={hub.label} />
          </Stack>
        </Alert>
      </Stack>
    );
  } else if (noSettingsPage) {
    const isSubtitleProvider = resolvedKind === SUBTITLE_PROVIDER_KIND;
    const hub = pluginHubLink(resolvedKind, true);
    const description = isSubtitleProvider
      ? `${title} is installed as a subtitle provider and does not have a dedicated plugin settings page. Manage it from Subtitle Hub.`
      : `${title} does not declare any settings. Manage it from Plugin Hub.`;
    body = (
      <Stack gap="md">
        <Title order={2}>{title}</Title>
        <Alert color="blue" title="No Settings Page">
          <Stack gap="xs">
            <Text size="sm">{description}</Text>
            <PluginHubButton to={hub.to} label={hub.label} />
          </Stack>
        </Alert>
      </Stack>
    );
  } else if (isError && !checkingInstallation) {
    body = (
      <Alert color="red" title="Could Not Load Plugin Settings">
        <Group justify="space-between">
          <Text size="sm">{`Failed to load settings for ${title}.`}</Text>
          <Button size="xs" variant="light" onClick={() => void refetch()}>
            Retry
          </Button>
        </Group>
      </Alert>
    );
  } else if (data?.ui_settings_panel) {
    body = (
      <PluginSettingsPanel
        key={pluginId}
        pluginId={pluginId}
        data={data}
        panel={data.ui_settings_panel}
      />
    );
  } else if (data?.settings_page) {
    body = (
      <PluginSettingsForm
        key={pluginId}
        pluginId={pluginId}
        data={data}
        schema={data.settings_page}
      />
    );
  }

  const loading = isLoading || checkingInstallation;

  if (data?.ui_settings_panel?.full_bleed) {
    return (
      <div style={{ position: "relative", width: "100%" }}>
        <LoadingOverlay visible={loading} />
        {body}
      </div>
    );
  }

  return (
    <Container fluid px="lg" py="md" pos="relative">
      <LoadingOverlay visible={loading} />
      {body}
    </Container>
  );
};

export default PluginSettingsView;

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
import {
  extractPluginErrorCode,
  resolvePluginUiUrl,
} from "@/components/PluginIframePanel";
import { PluginSettingsForm } from "./PluginSettingsForm";
import { PluginSettingsPanel } from "./PluginSettingsPanel";
import { errorStatus } from "./schema";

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
  const settingsErrorCode = settingsNotFound
    ? extractPluginErrorCode(error)
    : undefined;
  const reportedNoSettingsPage =
    settingsNotFound && settingsErrorCode === "no_settings_page";

  // GET /api/plugins/:id/settings returns 404 both when absent and when installed
  // without a settings page. Fetch a fresh installation record on 404 (ignoring
  // stale or placeholder entries) for the display name, hub link, and removed check.
  const installationQuery = usePluginInstallation(
    settingsNotFound && pluginId ? pluginId : null,
    { staleTime: 0, refetchOnMount: "always" },
  );
  const installationBusy =
    settingsNotFound &&
    Boolean(pluginId) &&
    (installationQuery.isPending || installationQuery.isFetching);
  const installationError =
    settingsNotFound &&
    Boolean(pluginId) &&
    !installationBusy &&
    (installationQuery.isError || installationQuery.isRefetchError);
  const installationNotFound =
    installationError && errorStatus(installationQuery.error) === 404;
  const installationLookupFailed = installationError && !installationNotFound;
  const freshInstallation =
    settingsNotFound &&
    !installationBusy &&
    !installationError &&
    !installationQuery.isPlaceholderData
      ? installationQuery.data
      : undefined;
  const isRemovedRecord = freshInstallation?.state === "removed";
  const installedRecord =
    freshInstallation && !isRemovedRecord ? freshInstallation : undefined;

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
    (reportedNoSettingsPage && !isRemovedRecord && !installationNotFound) ||
    (settingsNotFound && !installationBusy && Boolean(installedRecord));
  const notInstalled =
    (data !== undefined && !data.installed) ||
    (settingsNotFound &&
      !installationBusy &&
      !noSettingsPage &&
      !installationLookupFailed &&
      (!pluginId || installationNotFound || isRemovedRecord));
  const checkingInstallation =
    installationBusy && !reportedNoSettingsPage && !notInstalled;
  const showError =
    (isError && !settingsNotFound) ||
    (installationLookupFailed && !reportedNoSettingsPage);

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
  } else if (showError) {
    const errorMessage = installationLookupFailed
      ? `Could not verify whether ${title} is installed. Try again.`
      : `Failed to load settings for ${title}.`;
    body = (
      <Alert color="red" title="Could Not Load Plugin Settings">
        <Group justify="space-between">
          <Text size="sm">{errorMessage}</Text>
          <Button
            size="xs"
            variant="light"
            onClick={() => {
              void refetch();
              if (settingsNotFound && pluginId) {
                void installationQuery.refetch();
              }
            }}
          >
            Retry
          </Button>
        </Group>
      </Alert>
    );
  } else if (data?.ui_settings_panel) {
    const panelSrc = resolvePluginUiUrl(
      data.ui_settings_panel.url,
      data.version,
      pluginId,
    );
    body = (
      <PluginSettingsPanel
        key={`${pluginId}:${panelSrc}`}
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

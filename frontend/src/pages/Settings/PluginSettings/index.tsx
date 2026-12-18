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
import { usePluginSettings } from "@/apis/hooks/pluginSettings";
import { useAppTitle } from "@/apis/hooks/site";
import { PluginSettingsForm } from "./PluginSettingsForm";
import { PluginSettingsPanel } from "./PluginSettingsPanel";
import { errorStatus } from "./schema";

interface PluginSettingsViewProps {
  /** Overrides the `:pluginId` route parameter. */
  pluginId?: string;
}

const PluginHubButton: FunctionComponent<{ to: string }> = ({ to }) => (
  <Group>
    <Button
      component={Link}
      to={to}
      leftSection={<FontAwesomeIcon icon={faPlug} />}
    >
      Open Plugin Hub
    </Button>
  </Group>
);

/** Renders the settings page any installed plugin declares in its manifest. */
const PluginSettingsView: FunctionComponent<PluginSettingsViewProps> = ({
  pluginId: pluginIdProp,
}) => {
  const params = useParams();
  const pluginId = pluginIdProp ?? params.pluginId ?? "";
  const { data, isLoading, isError, error, refetch } =
    usePluginSettings(pluginId);

  const title = data?.settings_page?.title || data?.name || pluginId;
  const appTitle = useAppTitle();
  useDocumentTitle(`${title} - ${appTitle}`);

  const notInstalled =
    (isError && errorStatus(error) === 404) ||
    (data !== undefined && !data.installed);

  let body;
  if (notInstalled) {
    body = (
      <Stack gap="md">
        <Title order={2}>{title}</Title>
        <Alert color="blue" title="Plugin Not Installed">
          <Stack gap="xs">
            <Text size="sm">
              {`Install the ${title} plugin from Plugin Hub to configure it here.`}
            </Text>
            <PluginHubButton
              to={
                data?.kind
                  ? `/plugin-hub?type=${encodeURIComponent(data.kind)}`
                  : "/plugin-hub"
              }
            />
          </Stack>
        </Alert>
      </Stack>
    );
  } else if (isError) {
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
  } else if (data && !data.settings_page) {
    body = (
      <Stack gap="md">
        <Title order={2}>{title}</Title>
        <Alert color="blue" title="No Settings Page">
          <Stack gap="xs">
            <Text size="sm">
              {`${title} does not declare any settings. Manage it from Plugin Hub.`}
            </Text>
            <PluginHubButton
              to={`/plugin-hub?tab=installed&type=${encodeURIComponent(data.kind)}`}
            />
          </Stack>
        </Alert>
      </Stack>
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

  if (data?.ui_settings_panel?.full_bleed) {
    return (
      <div style={{ position: "relative", width: "100%" }}>
        <LoadingOverlay visible={isLoading} />
        {body}
      </div>
    );
  }

  return (
    <Container fluid px="lg" py="md" pos="relative">
      <LoadingOverlay visible={isLoading} />
      {body}
    </Container>
  );
};

export default PluginSettingsView;

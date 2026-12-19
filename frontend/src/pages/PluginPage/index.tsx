import { FunctionComponent, useCallback, useMemo } from "react";
import { Link, useParams } from "react-router";
import {
  Alert,
  Box,
  Button,
  Center,
  Container,
  Group,
  Loader,
  Stack,
  Text,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { usePluginUiSlots } from "@/apis/hooks/plugins";
import { useAppTitle } from "@/apis/hooks/site";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import type { PluginPageSlot } from "@/apis/raw/plugins";
import {
  extractPluginErrorCode,
  extractPluginErrorMessage,
  parsePanelActionMessage,
  type PluginIframeMessageContext,
  PluginIframePanel,
  resolvePluginUiUrl,
} from "@/components/PluginIframePanel";

interface PluginPageFrameProps {
  slot: PluginPageSlot;
}

const PluginPageFrame: FunctionComponent<PluginPageFrameProps> = ({ slot }) => {
  const handleMessage = useCallback(
    (context: PluginIframeMessageContext) => {
      const parsed = parsePanelActionMessage(context);
      if (!parsed) {
        return;
      }
      const { id, reply } = context;
      /* eslint-disable camelcase -- backend API contract */
      void withInlineErrors(() =>
        api.plugins.runPanelAction(slot.plugin_id, {
          panel_kind: "page",
          panel_id: slot.id,
          action: parsed.action,
          ...(parsed.params !== undefined ? { params: parsed.params } : {}),
        }),
      )
        /* eslint-enable camelcase */
        .then((result) => reply(id, true, result ?? null, null))
        .catch((error: unknown) => {
          reply(
            id,
            false,
            null,
            extractPluginErrorMessage(error, "Plugin action failed."),
            extractPluginErrorCode(error),
          );
        });
    },
    [slot.id, slot.plugin_id],
  );

  const label = slot.label || slot.plugin_name || slot.plugin_id;
  const initData = useMemo(
    () => ({ label, panelId: slot.id }),
    [label, slot.id],
  );
  const resolvedUrl = resolvePluginUiUrl(
    slot.url,
    slot.version,
    slot.plugin_id,
  );
  const fullBleed = slot.full_bleed === true;

  const containerStyle = useMemo(
    () => ({
      width: "100%",
      height: fullBleed
        ? "calc(100dvh - var(--app-shell-header-offset, 82px) - 1px)"
        : "calc(100dvh - var(--app-shell-header-offset, 82px) - 32px)",
      minHeight: "520px",
      overflow: "hidden",
      ...(fullBleed
        ? {}
        : {
            borderRadius: "var(--bz-radius-md)",
            background: "var(--bz-surface-raised)",
          }),
    }),
    [fullBleed],
  );

  const panel = (
    <PluginIframePanel
      key={`${slot.plugin_id}:${slot.id}:${resolvedUrl}`}
      pluginId={slot.plugin_id}
      panelKind="page"
      panelId={slot.id}
      title={label}
      url={slot.url}
      version={slot.version}
      initData={initData}
      allowDirty={false}
      fillsViewport={fullBleed}
      testId="plugin-page-panel"
      style={containerStyle}
      onMessage={handleMessage}
    />
  );

  if (fullBleed) {
    return <Box>{panel}</Box>;
  }

  return (
    <Container fluid p="md">
      {panel}
    </Container>
  );
};

/** Generic host page for top-level sandboxed plugin sidebar pages at /plugins/:pluginId/:panelId. */
const PluginPageView: FunctionComponent = () => {
  const { pluginId, panelId } = useParams<{
    pluginId: string;
    panelId: string;
  }>();
  const { data, isLoading, isError, refetch } = usePluginUiSlots();
  const appTitle = useAppTitle();

  const slot = useMemo(
    () =>
      pluginId && panelId
        ? data?.pages.find(
            (page) => page.plugin_id === pluginId && page.id === panelId,
          )
        : undefined,
    [data?.pages, panelId, pluginId],
  );

  const pageTitle = slot?.label || "Plugin Page";
  useDocumentTitle(`${pageTitle} - ${appTitle}`);

  if (isLoading && !slot) {
    return (
      <Center mih={240} p="md">
        <Loader aria-label="Loading plugin page" />
      </Center>
    );
  }

  if (isError && !slot) {
    return (
      <Container fluid p="md">
        <Alert color="red" title="Could not load plugin page">
          <Group justify="space-between" wrap="wrap" gap="sm">
            <Text size="sm">
              Could not load the declared plugin pages. Try again or manage
              plugins in Plugin Hub.
            </Text>
            <Group gap="xs">
              <Button size="xs" variant="light" onClick={() => void refetch()}>
                Retry
              </Button>
              <Button
                component={Link}
                to="/plugin-hub"
                size="xs"
                variant="subtle"
              >
                Open Plugin Hub
              </Button>
            </Group>
          </Group>
        </Alert>
      </Container>
    );
  }

  if (!slot) {
    return (
      <Container fluid p="md">
        <Alert color="blue" title="Plugin page not found">
          <Stack gap="xs" align="flex-start">
            <Text size="sm">
              This plugin page is unavailable. The plugin may be disabled,
              removed, or no longer declare this page.
            </Text>
            <Button component={Link} to="/plugin-hub" size="xs" variant="light">
              Open Plugin Hub
            </Button>
          </Stack>
        </Alert>
      </Container>
    );
  }

  return <PluginPageFrame key={`${slot.plugin_id}:${slot.id}`} slot={slot} />;
};

export default PluginPageView;

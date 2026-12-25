import { FunctionComponent, useEffect, useState } from "react";
import {
  ActionIcon,
  Anchor,
  Badge,
  Button,
  Drawer,
  Group,
  Menu,
  Stack,
  Switch,
  Text,
  TextInput,
} from "@mantine/core";
import {
  faEllipsis,
  faPlus,
  faShieldHalved,
  faTrash,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  useProviderHubAddCatalogSource,
  useProviderHubPatchCatalogSource,
  useProviderHubRefreshCatalog,
  useProviderHubRemoveCatalogSource,
} from "@/apis/hooks";
import {
  usePluginAddCatalogSource,
  usePluginPatchCatalogSource,
  usePluginRefreshCatalog,
  usePluginRemoveCatalogSource,
} from "@/apis/hooks/plugins";
import type { ProviderHubCatalogSource } from "@/apis/raw/providerHub";
import { EmptyState } from "@/components/hub/EmptyState";
import { TrustBadge } from "@/components/hub/TrustBadge";
import {
  describeCatalogOrigin,
  formatRelativeTime,
  parseGitHubRef,
  parseGitHubUrl,
} from "@/components/hub/utils";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import { safeHttpUrl } from "@/utilities/url";
import styles from "@/components/hub/hub.module.scss";

// The official source stays trusted only on these branches.
const TRUSTED_OFFICIAL_REFS = ["main", "beta"];

export type CatalogSourceScope = "providers" | "plugins";

interface SourcesDrawerProps {
  opened: boolean;
  onClose: () => void;
  sources: ProviderHubCatalogSource[];
  installedSourceUsage: Record<string, number>;
  scope?: CatalogSourceScope;
}

interface SourceRowProps {
  source: ProviderHubCatalogSource;
  usage: number;
  scope: CatalogSourceScope;
  onRemove: (source: ProviderHubCatalogSource) => void;
}

const SourceRow: FunctionComponent<SourceRowProps> = ({
  source,
  usage,
  scope,
  onRemove,
}) => {
  const patchProviderHub = useProviderHubPatchCatalogSource();
  const patchPlugins = usePluginPatchCatalogSource();
  const refreshProviderHub = useProviderHubRefreshCatalog();
  const refreshPlugins = usePluginRefreshCatalog();
  const patch = scope === "plugins" ? patchPlugins : patchProviderHub;
  const refresh = scope === "plugins" ? refreshPlugins : refreshProviderHub;
  const runGated = useGatedAction();

  const stableRef = parseGitHubRef(source.url) ?? "main";
  const [devMode, setDevMode] = useState(Boolean(source.dev_ref));
  const [branch, setBranch] = useState(source.dev_ref ?? stableRef);

  useEffect(() => {
    setDevMode(Boolean(source.dev_ref));
    setBranch(source.dev_ref ?? stableRef);
  }, [source.dev_ref, stableRef]);

  const trimmedBranch = branch.trim();
  const wouldSet = devMode ? trimmedBranch || null : null;
  const leavesTrust =
    Boolean(source.official) &&
    wouldSet !== null &&
    !TRUSTED_OFFICIAL_REFS.includes(wouldSet);
  const originNote = describeCatalogOrigin(source);
  const dirty = (source.dev_ref ?? null) !== wouldSet;
  const canApply =
    dirty && (!devMode || trimmedBranch.length > 0) && !patch.isPending;

  const handleApply = () => {
    void runGated(
      () => patch.mutate({ name: source.id ?? source.name, dev_ref: wouldSet }),
      "change the catalog source ref",
    );
  };

  const safeSourceUrl = safeHttpUrl(source.url);

  return (
    <div className={styles.sourceCard}>
      <div className={styles.sourceCardHeader}>
        <div style={{ minWidth: 0 }}>
          <div className={styles.sourceCardName}>{source.name}</div>
          {safeSourceUrl ? (
            <Anchor
              href={safeSourceUrl}
              target="_blank"
              rel="noopener noreferrer"
              className={styles.sourceCardMeta}
            >
              {source.url}
            </Anchor>
          ) : (
            <Text className={styles.sourceCardMeta}>{source.url}</Text>
          )}
        </div>
        {!source.official && (
          <Menu position="bottom-end" withinPortal>
            <Menu.Target>
              <ActionIcon
                variant="subtle"
                color="gray"
                aria-label={`Actions for ${source.name}`}
              >
                <FontAwesomeIcon icon={faEllipsis} />
              </ActionIcon>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Item
                color="red"
                leftSection={<FontAwesomeIcon icon={faTrash} />}
                onClick={() => onRemove(source)}
              >
                Remove source
              </Menu.Item>
            </Menu.Dropdown>
          </Menu>
        )}
      </div>
      <Group justify="space-between" align="center">
        <Group gap={6}>
          <TrustBadge trusted={source.trusted} />
          {source.official && !source.trusted && source.trust_reason && (
            <Text size="xs" c="dimmed">
              Not trusted: {source.trust_reason}
            </Text>
          )}
          {source.dev_ref && (
            <Badge
              size="xs"
              variant="light"
              color="yellow"
              className={styles.sourceCardDevBadge}
            >
              Dev: {source.dev_ref}
            </Badge>
          )}
          {originNote && (
            <Badge size="xs" variant="light" color="blue">
              Mirror
            </Badge>
          )}
        </Group>
        <Group gap={12}>
          {usage > 0 && (
            <Text size="xs" c="dimmed">
              {usage} installed
            </Text>
          )}
          {source.last_checked_at && (
            <Text size="xs" c="dimmed">
              Checked {formatRelativeTime(source.last_checked_at)}
            </Text>
          )}
        </Group>
      </Group>
      {originNote && (
        <Text size="xs" c="dimmed" role="status">
          {originNote}
        </Text>
      )}
      {source.catalog_status === "bundled" && (
        <Text size="xs" c="dimmed" role="status">
          Showing the catalog bundled with this release. It has not been
          refreshed yet.
        </Text>
      )}
      {source.last_error && (
        <Stack gap="xs">
          <Text size="xs" c="dimmed" role="status">
            {source.last_error}
          </Text>
          <Button
            size="compact-xs"
            variant="light"
            onClick={() => refresh.mutate()}
            loading={refresh.isPending}
          >
            Retry catalog refresh
          </Button>
        </Stack>
      )}
      <div className={styles.sourceCardDevSection}>
        <Switch
          size="xs"
          label="Dev mode"
          checked={devMode}
          onChange={(event) => setDevMode(event.currentTarget.checked)}
        />
        {devMode && (
          <Group gap="xs" mt="xs" align="flex-end">
            <TextInput
              size="xs"
              label="Branch"
              placeholder="feat/your-branch"
              value={branch}
              onChange={(event) => setBranch(event.currentTarget.value)}
              style={{ flex: 1 }}
            />
            <Button
              size="xs"
              variant="light"
              disabled={!canApply}
              loading={patch.isPending}
              onClick={handleApply}
            >
              Apply
            </Button>
          </Group>
        )}
        {devMode && leavesTrust && (
          <Text size="xs" c="yellow" mt="xs" role="alert">
            {scope === "plugins"
              ? "Only main and beta are trusted. Any other branch, tag or commit is treated as a community source: its plugins cannot install as official plugins."
              : "Only main and beta are trusted. Any other branch, tag or commit is treated as a community source: its plugins cannot replace built-in providers."}
          </Text>
        )}
        {!devMode && source.dev_ref && (
          <Group gap="xs" mt="xs">
            <Text size="xs" c="dimmed">
              Stable mode pending. Click Apply to switch back.
            </Text>
            <Button
              size="xs"
              variant="light"
              disabled={!canApply}
              loading={patch.isPending}
              onClick={handleApply}
            >
              Apply
            </Button>
          </Group>
        )}
      </div>
    </div>
  );
};

export const SourcesDrawer: FunctionComponent<SourcesDrawerProps> = ({
  opened,
  onClose,
  sources,
  installedSourceUsage,
  scope = "providers",
}) => {
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [nameTouched, setNameTouched] = useState(false);

  const addProviderHubSource = useProviderHubAddCatalogSource();
  const addPluginSource = usePluginAddCatalogSource();
  const removeProviderHubSource = useProviderHubRemoveCatalogSource();
  const removePluginSource = usePluginRemoveCatalogSource();
  const refreshProviderHub = useProviderHubRefreshCatalog();
  const refreshPlugins = usePluginRefreshCatalog();
  const addSource =
    scope === "plugins" ? addPluginSource : addProviderHubSource;
  const removeSource =
    scope === "plugins" ? removePluginSource : removeProviderHubSource;
  const refresh = scope === "plugins" ? refreshPlugins : refreshProviderHub;
  const runGated = useGatedAction();

  useEffect(() => {
    if (!nameTouched) {
      const parsed = parseGitHubUrl(url);
      if (parsed) setName(parsed.suggestedName);
      else if (!url) setName("");
    }
  }, [url, nameTouched]);

  const canAdd = name.trim().length > 0 && url.trim().length > 0;

  const handleAdd = () => {
    if (!canAdd) return;
    void runGated(
      () =>
        addSource.mutate(
          { name: name.trim(), url: url.trim() },
          {
            onSuccess: () => {
              setName("");
              setUrl("");
              setNameTouched(false);
            },
          },
        ),
      "add this catalog source",
    );
  };

  const handleRemove = (source: ProviderHubCatalogSource) => {
    const count = installedSourceUsage[source.id ?? source.name] ?? 0;
    const noun = scope === "plugins" ? "plugin" : "provider";
    const msg =
      count > 0
        ? `Remove "${source.name}"? ${count} installed ${noun}${count === 1 ? " stays" : "s stay"} but will no longer receive updates from this source.`
        : `Remove "${source.name}"?`;
    if (typeof window !== "undefined" && window.confirm(msg)) {
      removeSource.mutate(source.name);
    }
  };

  return (
    <Drawer
      opened={opened}
      onClose={onClose}
      position="right"
      size="md"
      title={
        <Text size="lg" fw={600}>
          Catalog sources
        </Text>
      }
      padding="md"
    >
      <Stack gap="lg">
        <Stack gap="xs">
          <Text size="sm" c="dimmed">
            {scope === "plugins"
              ? "Add a GitHub-hosted catalog JSON to discover community-maintained plugins. We auto-fill the Name from the repo when possible."
              : "Add a GitHub-hosted catalog JSON to discover community-maintained providers. We auto-fill the Name from the repo when possible."}
          </Text>
          <TextInput
            label="GitHub catalog URL"
            placeholder="https://github.com/owner/repo/blob/main/catalog.json"
            value={url}
            onChange={(e) => setUrl(e.currentTarget.value)}
          />
          <TextInput
            label="Name"
            value={name}
            onChange={(e) => {
              setNameTouched(true);
              setName(e.currentTarget.value);
            }}
          />
          <Button
            onClick={handleAdd}
            disabled={!canAdd}
            loading={addSource.isPending}
            leftSection={<FontAwesomeIcon icon={faPlus} />}
            variant="light"
            mt="xs"
          >
            Add source
          </Button>
        </Stack>

        <Stack gap="xs">
          <Group justify="space-between">
            <Text size="sm" fw={600}>
              Configured sources
            </Text>
            <Button
              size="xs"
              variant="subtle"
              onClick={() => refresh.mutate()}
              loading={refresh.isPending}
            >
              Refresh all
            </Button>
          </Group>
          {sources.length === 0 ? (
            <EmptyState
              icon={faShieldHalved}
              title="No catalog sources yet"
              body={
                scope === "plugins"
                  ? "Add your first GitHub catalog above to start browsing community plugins."
                  : "Add your first GitHub catalog above to start browsing community providers."
              }
            />
          ) : (
            <Stack gap="xs">
              {sources.map((source) => (
                <SourceRow
                  key={source.id ?? source.name}
                  source={source}
                  usage={installedSourceUsage[source.id ?? source.name] ?? 0}
                  scope={scope}
                  onRemove={handleRemove}
                />
              ))}
            </Stack>
          )}
        </Stack>

        <Stack gap="xs">
          <Text size="sm" fw={600}>
            About trust
          </Text>
          <Text size="xs" c="dimmed">
            A &quot;Trusted&quot; badge means the source is on your trusted
            list. It says nothing about plugin quality. Community sources are
            useful but you should review the manifest before installing.
          </Text>
        </Stack>
      </Stack>
    </Drawer>
  );
};

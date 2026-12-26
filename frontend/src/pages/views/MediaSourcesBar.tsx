import { useMemo, useState } from "react";
import { Link } from "react-router";
import {
  Alert,
  Button,
  Group,
  Menu,
  Modal,
  Stack,
  Text,
  Tooltip,
} from "@mantine/core";
import { showNotification } from "@mantine/notifications";
import {
  faFolderOpen,
  faPen,
  faPlus,
  faRotateRight,
  faServer,
  faSliders,
  faTrash,
  faTv,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useArrInstances } from "@/apis/hooks";
import { useMediaServerInstances } from "@/apis/hooks/mediaServers";
import {
  mediaSourceErrorMessage,
  useMediaSources,
  useRemoveMediaSource,
  useScanMediaSource,
} from "@/apis/hooks/mediaSources";
import type { ArrInstance, ArrKind } from "@/apis/raw/arrInstances";
import type { MediaServerInstance } from "@/apis/raw/mediaServers";
import {
  isServerSourceKind,
  type MediaSource,
  type ServerSourceKind,
  type SourceContentKind,
  type SourceLibrary,
} from "@/apis/raw/mediaSources";
import ResponsiveMenu from "@/components/ResponsiveMenu";
import InstanceFormModal from "@/pages/Settings/Connections/InstanceFormModal";
import { SCAN_STATUS } from "@/pages/Settings/Connections/LibraryRows";
import SourceFormModal, {
  type SourceEditor,
} from "@/pages/Settings/Connections/SourceFormModal";
import MediaServerInstanceFormModal from "@/pages/Settings/MediaServers/MediaServerInstanceFormModal";
import {
  type ServerSourceEditor,
  SourceLibraryEditor,
} from "@/pages/Settings/MediaServers/SourceLibraries";
import styles from "./MediaSourcesBar.module.scss";

const KIND_META: Record<
  SourceContentKind,
  { arrKind: ArrKind; arrLabel: string; mediaLabel: string }
> = {
  series: { arrKind: "sonarr", arrLabel: "Sonarr", mediaLabel: "Series" },
  movie: { arrKind: "radarr", arrLabel: "Radarr", mediaLabel: "Movies" },
  sports: { arrKind: "sportarr", arrLabel: "Sportarr", mediaLabel: "Sports" },
};

type RemovalTarget = { source: MediaSource; library?: SourceLibrary };

function pathBasename(path: string): string {
  let normalized = path.replaceAll("\\", "/");
  while (normalized.endsWith("/")) {
    normalized = normalized.slice(0, -1);
  }
  const idx = normalized.lastIndexOf("/");
  return idx >= 0 ? normalized.slice(idx + 1) : normalized;
}

function libraryTooltip(library: SourceLibrary, header: string): string {
  const statusKey = library.scanning
    ? "scanning"
    : (library.last_scan_status ?? "");
  const statusLabel = SCAN_STATUS[statusKey]?.label ?? library.last_scan_status;
  const details = [
    statusLabel && statusKey !== "ok" ? statusLabel : null,
    library.last_scan_message,
  ].filter(Boolean);
  return details.length > 0 ? `${header} (${details.join(": ")})` : header;
}

function libraryDotTone(
  source: MediaSource,
  library: SourceLibrary,
): "green" | "yellow" | "red" | "gray" {
  if (!source.enabled || !library.enabled) {
    return "gray";
  }
  if (library.last_scan_status === "error") {
    return "red";
  }
  if (
    library.last_scan_status === "partial" ||
    library.last_scan_status === "root_missing"
  ) {
    return "yellow";
  }
  return "green";
}

function RemoveLibraryModal({
  target: { source, library },
  onClose,
}: {
  target: RemovalTarget;
  onClose: () => void;
}) {
  const remove = useRemoveMediaSource();
  const title = library ? "Remove library" : "Remove source";
  const confirm = () => {
    remove.mutate({ source, library }, { onSuccess: onClose });
  };

  return (
    <Modal
      opened
      onClose={remove.isPending ? () => undefined : onClose}
      title={title}
      closeOnClickOutside={!remove.isPending}
      closeOnEscape={!remove.isPending}
      withCloseButton={!remove.isPending}
    >
      <Stack gap="md">
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {library
            ? `Remove ${library.locator} and its media items from Bazarr+?`
            : `Remove ${source.name}, its libraries and their media items from Bazarr+?`}
        </Text>
        <Text size="sm">
          Bazarr+ keeps the subtitle history, blacklist entries, and files on
          disk.
        </Text>
        {remove.isError && (
          <Alert role="alert" color="red" title="Could not remove">
            {mediaSourceErrorMessage(remove.error, "Try again.")}
          </Alert>
        )}
        <Group justify="flex-end">
          <Button
            variant="default"
            onClick={onClose}
            disabled={remove.isPending}
            data-autofocus
          >
            Cancel
          </Button>
          <Button color="red" onClick={confirm} loading={remove.isPending}>
            {title}
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}

export interface MediaSourcesBarProps {
  mediaKind: SourceContentKind;
}

export default function MediaSourcesBar({ mediaKind }: MediaSourcesBarProps) {
  const { arrKind, arrLabel, mediaLabel } = KIND_META[mediaKind];
  const arrQuery = useArrInstances();
  const sourcesQuery = useMediaSources();
  const jellyfinQuery = useMediaServerInstances("jellyfin");
  const embyQuery = useMediaServerInstances("emby");
  const scan = useScanMediaSource();

  const [editingInstance, setEditingInstance] = useState<{
    opened: boolean;
    instance: ArrInstance | null;
  } | null>(null);
  const [sourceEditor, setSourceEditor] = useState<SourceEditor | null>(null);
  const [serverLibraryEditor, setServerLibraryEditor] = useState<{
    instance: MediaServerInstance;
    kind: ServerSourceKind;
    editor: ServerSourceEditor;
  } | null>(null);
  const [serverInstanceModal, setServerInstanceModal] = useState<{
    kind: ServerSourceKind;
    instance: MediaServerInstance | null;
  } | null>(null);
  const [removal, setRemoval] = useState<RemovalTarget | null>(null);

  const arrInstances = (arrQuery.data ?? []).filter(
    (item) => item.kind === arrKind,
  );
  const allSources = sourcesQuery.data?.data ?? [];
  const folderSources = allSources.filter((item) => item.kind === "folder");

  const jellyfinInstances = useMemo(
    () => jellyfinQuery.data ?? [],
    [jellyfinQuery.data],
  );
  const embyInstances = useMemo(() => embyQuery.data ?? [], [embyQuery.data]);

  const serverInstancesById = useMemo(() => {
    const map = new Map<string, MediaServerInstance>();
    for (const item of [...jellyfinInstances, ...embyInstances]) {
      map.set(item.id, item);
    }
    return map;
  }, [jellyfinInstances, embyInstances]);

  const readyJellyfin = jellyfinInstances.filter(
    (item) => item.enabled && item.api_key_set,
  );
  const readyEmby = embyInstances.filter(
    (item) => item.enabled && item.api_key_set,
  );
  const readyServerInstances = [...readyJellyfin, ...readyEmby];

  const folderLibraries: { source: MediaSource; library: SourceLibrary }[] = [];
  const serverLibraries: {
    source: MediaSource & { kind: ServerSourceKind };
    library: SourceLibrary;
  }[] = [];
  for (const source of allSources) {
    for (const library of source.libraries) {
      if (library.content_kind !== mediaKind) continue;
      if (source.kind === "folder") {
        folderLibraries.push({ source, library });
      } else if (isServerSourceKind(source.kind)) {
        serverLibraries.push({
          source: source as MediaSource & { kind: ServerSourceKind },
          library,
        });
      }
    }
  }

  const folderLibCounts = new Map<number, number>();
  for (const { source } of folderLibraries) {
    folderLibCounts.set(source.id, (folderLibCounts.get(source.id) ?? 0) + 1);
  }

  const runScan = (source: MediaSource) => {
    scan.mutate(source, {
      onSuccess: (jobId) =>
        showNotification({
          color: jobId === null ? "yellow" : "green",
          message:
            jobId === null
              ? "No new folder scan was queued."
              : "Folder scan queued.",
        }),
      onError: (error) =>
        showNotification({
          color: "red",
          message: mediaSourceErrorMessage(
            error,
            "Could not queue the folder scan.",
          ),
        }),
    });
  };

  const openServerAdd = (instance: MediaServerInstance) => {
    if (!isServerSourceKind(instance.kind)) return;
    const kind = instance.kind;
    const existingSource = allSources.find(
      (row) =>
        row.kind === kind && row.media_server_instance_id === instance.id,
    );
    setServerLibraryEditor({
      instance,
      kind,
      editor: existingSource
        ? { mode: "add", source: existingSource, defaultContentKind: mediaKind }
        : { mode: "create", defaultContentKind: mediaKind },
    });
  };

  const loaded = !arrQuery.isLoading && !sourcesQuery.isLoading;
  const totalConfigured =
    arrInstances.length + folderLibraries.length + serverLibraries.length;

  return (
    <>
      <section className={styles.bar} aria-label={`${mediaLabel} sources`}>
        <span className={styles.label}>Sources</span>
        <div className={styles.chips}>
          {arrInstances.map((instance) => (
            <Tooltip
              key={`arr:${instance.id}`}
              label={`${instance.name} (${instance.enabled ? "Enabled" : "Disabled"}, click to configure)`}
            >
              <button
                type="button"
                className={styles.chip}
                data-disabled={!instance.enabled}
                onClick={() => setEditingInstance({ opened: true, instance })}
              >
                <span
                  className={styles.dot}
                  data-tone={instance.enabled ? "green" : "gray"}
                  aria-hidden="true"
                />
                <FontAwesomeIcon
                  icon={faServer}
                  size="xs"
                  className={styles.chipIcon}
                />
                <span className={styles.chipText}>{instance.name}</span>
              </button>
            </Tooltip>
          ))}

          {folderLibraries.map(({ source, library }) => {
            const multi = (folderLibCounts.get(source.id) ?? 0) > 1;
            const label = multi
              ? `${source.name}: ${pathBasename(library.locator) || library.locator}`
              : source.name;
            const tone = libraryDotTone(source, library);
            const canScan = source.enabled && library.enabled;
            return (
              <Menu
                key={`folder:${source.id}:${library.id}`}
                position="bottom-start"
                withArrow
              >
                <Menu.Target>
                  <Tooltip
                    multiline
                    maw={360}
                    styles={{ tooltip: { overflowWrap: "anywhere" } }}
                    label={libraryTooltip(
                      library,
                      `${source.name}: ${library.locator}`,
                    )}
                  >
                    <button
                      type="button"
                      className={styles.chip}
                      data-disabled={!canScan}
                    >
                      <span
                        className={styles.dot}
                        data-tone={tone}
                        aria-hidden="true"
                      />
                      <FontAwesomeIcon
                        icon={faFolderOpen}
                        size="xs"
                        className={styles.chipIcon}
                      />
                      <span className={styles.chipText}>{label}</span>
                    </button>
                  </Tooltip>
                </Menu.Target>
                <Menu.Dropdown>
                  <Menu.Item
                    leftSection={<FontAwesomeIcon icon={faPen} size="xs" />}
                    onClick={() =>
                      setSourceEditor({
                        mode: "edit-library",
                        source,
                        library,
                      })
                    }
                  >
                    Edit library
                  </Menu.Item>
                  <Menu.Item
                    leftSection={<FontAwesomeIcon icon={faSliders} size="xs" />}
                    onClick={() =>
                      setSourceEditor({ mode: "edit-source", source })
                    }
                  >
                    Edit folder source
                  </Menu.Item>
                  <Menu.Item
                    leftSection={
                      <FontAwesomeIcon icon={faRotateRight} size="xs" />
                    }
                    disabled={!canScan || scan.isPending}
                    onClick={() => runScan(source)}
                  >
                    Scan now
                  </Menu.Item>
                  <Menu.Divider />
                  <Menu.Item
                    color="red"
                    leftSection={<FontAwesomeIcon icon={faTrash} size="xs" />}
                    onClick={() => setRemoval({ source, library })}
                  >
                    Remove library
                  </Menu.Item>
                </Menu.Dropdown>
              </Menu>
            );
          })}

          {serverLibraries.map(({ source, library }) => {
            const label = `${source.name}: ${library.name || pathBasename(library.locator) || library.locator}`;
            const tone = libraryDotTone(source, library);
            const canScan = source.enabled && library.enabled;
            const serverInstance = source.media_server_instance_id
              ? serverInstancesById.get(source.media_server_instance_id)
              : undefined;
            return (
              <Menu
                key={`server:${source.id}:${library.id}`}
                position="bottom-start"
                withArrow
              >
                <Menu.Target>
                  <Tooltip
                    multiline
                    maw={360}
                    styles={{ tooltip: { overflowWrap: "anywhere" } }}
                    label={libraryTooltip(library, label)}
                  >
                    <button
                      type="button"
                      className={styles.chip}
                      data-disabled={!canScan}
                    >
                      <span
                        className={styles.dot}
                        data-tone={tone}
                        aria-hidden="true"
                      />
                      <FontAwesomeIcon
                        icon={faTv}
                        size="xs"
                        className={styles.chipIcon}
                      />
                      <span className={styles.chipText}>{label}</span>
                    </button>
                  </Tooltip>
                </Menu.Target>
                <Menu.Dropdown>
                  {serverInstance && (
                    <>
                      <Menu.Item
                        leftSection={<FontAwesomeIcon icon={faPen} size="xs" />}
                        onClick={() =>
                          setServerLibraryEditor({
                            instance: serverInstance,
                            kind: source.kind,
                            editor: { mode: "roots", source, library },
                          })
                        }
                      >
                        Edit library roots
                      </Menu.Item>
                      <Menu.Item
                        leftSection={
                          <FontAwesomeIcon icon={faSliders} size="xs" />
                        }
                        onClick={() =>
                          setServerInstanceModal({
                            kind: source.kind,
                            instance: serverInstance,
                          })
                        }
                      >
                        Edit server connection
                      </Menu.Item>
                    </>
                  )}
                  <Menu.Item
                    leftSection={
                      <FontAwesomeIcon icon={faRotateRight} size="xs" />
                    }
                    disabled={!canScan || scan.isPending}
                    onClick={() => runScan(source)}
                  >
                    Scan now
                  </Menu.Item>
                  <Menu.Item
                    component={Link}
                    to={`/settings/connections#${source.kind}`}
                    leftSection={<FontAwesomeIcon icon={faSliders} size="xs" />}
                  >
                    Configure in Connections
                  </Menu.Item>
                  <Menu.Divider />
                  <Menu.Item
                    color="red"
                    leftSection={<FontAwesomeIcon icon={faTrash} size="xs" />}
                    onClick={() => setRemoval({ source, library })}
                  >
                    Remove library
                  </Menu.Item>
                </Menu.Dropdown>
              </Menu>
            );
          })}

          {loaded && totalConfigured === 0 && (
            <Text size="xs" c="dimmed">
              No {arrLabel}, local folder, Jellyfin, or Emby sources configured.
            </Text>
          )}
        </div>

        <div className={styles.actions}>
          <ResponsiveMenu
            position="bottom-end"
            withArrow
            sheetTitle="Add source"
          >
            <Menu.Target>
              <Button
                type="button"
                size="xs"
                variant="default"
                leftSection={<FontAwesomeIcon icon={faPlus} />}
              >
                Add source
              </Button>
            </Menu.Target>
            <ResponsiveMenu.Dropdown>
              {folderSources.length === 0 ? (
                <Menu.Item
                  leftSection={
                    <FontAwesomeIcon icon={faFolderOpen} size="xs" />
                  }
                  onClick={() =>
                    setSourceEditor({
                      mode: "create-source",
                      defaultContentKind: mediaKind,
                    })
                  }
                >
                  Add local folder...
                </Menu.Item>
              ) : (
                <>
                  {folderSources.map((source) => (
                    <Menu.Item
                      key={source.id}
                      leftSection={
                        <FontAwesomeIcon icon={faFolderOpen} size="xs" />
                      }
                      onClick={() =>
                        setSourceEditor({
                          mode: "add-library",
                          source,
                          defaultContentKind: mediaKind,
                        })
                      }
                    >
                      Add {mediaLabel.toLowerCase()} folder to {source.name}...
                    </Menu.Item>
                  ))}
                  <Menu.Item
                    leftSection={<FontAwesomeIcon icon={faPlus} size="xs" />}
                    onClick={() =>
                      setSourceEditor({
                        mode: "create-source",
                        defaultContentKind: mediaKind,
                      })
                    }
                  >
                    New local folder source...
                  </Menu.Item>
                </>
              )}
              <Menu.Item
                leftSection={<FontAwesomeIcon icon={faServer} size="xs" />}
                onClick={() =>
                  setEditingInstance({ opened: true, instance: null })
                }
              >
                Add {arrLabel} instance...
              </Menu.Item>
              <Menu.Divider />
              {readyServerInstances.map((instance) => (
                <Menu.Item
                  key={instance.id}
                  leftSection={<FontAwesomeIcon icon={faTv} size="xs" />}
                  onClick={() => openServerAdd(instance)}
                >
                  Add library from {instance.name}...
                </Menu.Item>
              ))}
              {readyJellyfin.length === 0 && (
                <Menu.Item
                  leftSection={<FontAwesomeIcon icon={faTv} size="xs" />}
                  onClick={() =>
                    setServerInstanceModal({ kind: "jellyfin", instance: null })
                  }
                >
                  Add Jellyfin server...
                </Menu.Item>
              )}
              {readyEmby.length === 0 && (
                <Menu.Item
                  leftSection={<FontAwesomeIcon icon={faTv} size="xs" />}
                  onClick={() =>
                    setServerInstanceModal({ kind: "emby", instance: null })
                  }
                >
                  Add Emby server...
                </Menu.Item>
              )}
              <Menu.Divider />
              <Menu.Item
                component={Link}
                to={`/settings/connections#${arrKind}`}
                leftSection={<FontAwesomeIcon icon={faSliders} size="xs" />}
              >
                All connections
              </Menu.Item>
            </ResponsiveMenu.Dropdown>
          </ResponsiveMenu>
        </div>
      </section>

      {editingInstance && (
        <InstanceFormModal
          opened={editingInstance.opened}
          kind={arrKind}
          instance={editingInstance.instance}
          onClose={() => setEditingInstance(null)}
        />
      )}

      {sourceEditor && (
        <SourceFormModal
          editor={sourceEditor}
          onClose={() => setSourceEditor(null)}
        />
      )}

      {serverLibraryEditor && (
        <SourceLibraryEditor
          instance={serverLibraryEditor.instance}
          kind={serverLibraryEditor.kind}
          editor={serverLibraryEditor.editor}
          onClose={() => setServerLibraryEditor(null)}
        />
      )}

      {serverInstanceModal && (
        <MediaServerInstanceFormModal
          kind={serverInstanceModal.kind}
          instance={serverInstanceModal.instance}
          onClose={() => setServerInstanceModal(null)}
        />
      )}

      {removal && (
        <RemoveLibraryModal target={removal} onClose={() => setRemoval(null)} />
      )}
    </>
  );
}

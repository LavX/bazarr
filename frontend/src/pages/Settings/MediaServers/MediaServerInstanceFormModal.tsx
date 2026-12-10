/* eslint-disable camelcase */

import { FormEvent, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Divider,
  Group,
  Modal,
  PasswordInput,
  SegmentedControl,
  Stack,
  Switch,
  Text,
  TextInput,
} from "@mantine/core";
import { useForm } from "@mantine/form";
import { AxiosError } from "axios";
import {
  useMediaServerLibraries,
  useMediaServerTest,
  useSaveMediaServerInstance,
} from "@/apis/hooks/mediaServers";
import type {
  ConnectionOverrides,
  MediaServerInstance,
  MediaServerKind,
  MediaServerOptions,
  PathMapping,
} from "@/apis/raw/mediaServers";
import {
  KINDS_WITH_LIBRARIES,
  KINDS_WITH_PATH_MAPPINGS,
} from "@/apis/raw/mediaServers";
import { CREDENTIAL_LABELS, kindName, URL_PLACEHOLDERS } from "./kinds";
import LibraryPickers from "./LibraryPickers";
import PathMappings from "./PathMappings";

type KeyMode = "keep" | "replace" | "clear";
interface Props {
  kind: MediaServerKind;
  instance: MediaServerInstance | null;
  onClose: () => void;
}

function urlError(value: string) {
  try {
    const parsed = new URL(value);
    return ["http:", "https:"].includes(parsed.protocol) &&
      !parsed.username &&
      !parsed.password &&
      !parsed.search &&
      !parsed.hash
      ? null
      : "Enter a full HTTP or HTTPS URL without credentials, query or fragment";
  } catch {
    return "Enter a full HTTP or HTTPS URL";
  }
}

// Mount one editor per opening so its state and mutation observers cannot be
// reused by a different instance or a later opening of the same instance.
export default function MediaServerInstanceFormModal({
  kind,
  instance,
  onClose,
}: Props) {
  const name = kindName(kind);
  const mapped = KINDS_WITH_PATH_MAPPINGS.includes(kind);
  const scoped = KINDS_WITH_LIBRARIES.includes(kind);
  const credential = CREDENTIAL_LABELS[kind];
  const [keyMode, setKeyMode] = useState<KeyMode>(
    instance ? "keep" : "replace",
  );
  const form = useForm({
    initialValues: {
      name: instance?.name ?? "",
      enabled: instance?.enabled ?? false,
      url: instance?.url ?? "",
      externalUrl: instance?.external_url ?? "",
      apiKey: "",
      verifySsl: instance?.verify_ssl ?? true,
      mappings: instance?.path_mappings ?? ([] as PathMapping[]),
      refreshMovies: instance?.refresh_movies ?? true,
      refreshEpisodes: instance?.refresh_episodes ?? true,
      options: (instance?.options ?? {}) as MediaServerOptions,
    },
    validate: {
      name: (value) => (value.trim() ? null : "Name is required"),
      url: urlError,
      externalUrl: (value) => (value.trim() ? urlError(value) : null),
      apiKey: (value, values) =>
        values.enabled &&
        !(keyMode === "keep"
          ? instance?.api_key_set
          : keyMode === "replace" && value.trim())
          ? `An enabled instance needs ${credential === "Plex token" ? "a Plex token" : "an API key"}`
          : null,
      // Silo requires a mapping per watched folder; Emby allows saving without
      // refresh mappings so it can still be registered and used as a library source.
      mappings: (value, values) =>
        kind === "silo" && values.enabled && value.length === 0
          ? "An enabled instance needs at least one path mapping"
          : null,
    },
  });
  // A destination change means the stored credential cannot be kept: it was
  // typed with the address it is allowed to travel to. When a destination
  // field differs from the loaded row, Keep switches itself to Replace and the
  // reason is shown, so the key is entered again rather than the save being
  // refused by the server with no explanation. Turning certificate
  // verification back on only hardens the connection, so it is not a change.
  const destinationChanged =
    instance !== null &&
    (form.values.url.trim() !== instance.url ||
      (instance.verify_ssl && !form.values.verifySsl));
  useEffect(() => {
    if (instance && destinationChanged && keyMode === "keep") {
      setKeyMode("replace");
    }
  }, [instance, destinationChanged, keyMode]);
  const credentials: ConnectionOverrides =
    keyMode === "clear"
      ? { clear_api_key: true }
      : keyMode === "replace"
        ? { api_key: form.values.apiKey }
        : {};
  const connection = {
    url: form.values.url,
    verify_ssl: form.values.verifySsl,
    ...credentials,
  };
  const configured = Boolean(
    form.values.url.trim() &&
    (keyMode === "keep"
      ? instance?.api_key_set
      : keyMode === "replace" && form.values.apiKey.trim()),
  );
  const test = useMediaServerTest(kind, connection, instance?.id);
  const libraries = useMediaServerLibraries(kind, connection, instance?.id);
  const save = useSaveMediaServerInstance(
    kind,
    {
      ...connection,
      name: form.values.name,
      enabled: form.values.enabled,
      path_mappings: form.values.mappings,
      refresh_movies: form.values.refreshMovies,
      refresh_episodes: form.values.refreshEpisodes,
      options: form.values.options,
      external_url: form.values.externalUrl.trim(),
    },
    instance?.id,
  );
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    event.stopPropagation();
    if (!save.isPending && !form.validate().hasErrors)
      save.mutate(undefined, { onSuccess: onClose });
  };
  // The server explains a refusal in the body (a re-enter-the-key answer, an
  // address the account does not own); that message beats the generic retry
  // text when there is one.
  const serverErrorMessage = (error: unknown): string | undefined => {
    if (error instanceof AxiosError) {
      const data = error.response?.data as { message?: string } | undefined;
      if (data?.message) {
        return data.message;
      }
    }
    return undefined;
  };
  return (
    <Modal
      opened
      onClose={onClose}
      title={`${instance ? "Edit" : "Add"} ${name} instance`}
      centered
      size="lg"
    >
      <form
        onSubmit={submit}
        onKeyDown={(event) => {
          if ((event.ctrlKey || event.metaKey) && event.key === "s") {
            event.preventDefault();
            event.stopPropagation();
            event.currentTarget.requestSubmit();
          }
        }}
      >
        <Stack gap="md">
          <TextInput label="Name" {...form.getInputProps("name")} />
          <Switch
            label="Instance enabled"
            {...form.getInputProps("enabled", { type: "checkbox" })}
          />
          <Text size="sm" c="dimmed">
            The saved {name} master switch must also be enabled for refreshes.
          </Text>
          <TextInput
            label="Server URL"
            placeholder={URL_PLACEHOLDERS[kind]}
            description={`Full URL of your ${name} server, including any path prefix. Keep credentials in the ${credential} field.`}
            {...form.getInputProps("url")}
          />
          <TextInput
            label="Browser URL"
            placeholder={URL_PLACEHOLDERS[kind]}
            description={
              kind === "plex"
                ? "Where links from Bazarr+ open Plex Web. Leave empty to open them in app.plex.tv."
                : `Where links from Bazarr+ open ${name} in your browser, when that is not the server URL above. Leave empty to use it.`
            }
            {...form.getInputProps("externalUrl")}
          />
          {kind === "silo" && (
            <Text size="sm" c="dimmed">
              Refreshes need an IP address or a name resolved by DNS or the
              hosts file. mDNS and other local-discovery names pass the Test but
              fail refreshes.
            </Text>
          )}
          {instance && (
            <>
              <Text size="sm">
                {instance.api_key_set
                  ? `A ${credential.toLowerCase()} is stored. Keep it, replace it or clear it.`
                  : `No ${credential.toLowerCase()} is stored.`}
              </Text>
              <SegmentedControl
                aria-label={`${credential} action`}
                value={keyMode}
                onChange={(value) => setKeyMode(value as KeyMode)}
                data={[
                  // The stored key was typed for the saved address, so Keep
                  // cannot be picked while the destination differs. A typed
                  // replacement key stays in the form across mode switches,
                  // so switching back to Replace does not lose it.
                  {
                    value: "keep",
                    label: "Keep",
                    disabled: destinationChanged,
                  },
                  { value: "replace", label: "Replace" },
                  { value: "clear", label: "Clear" },
                ]}
              />
            </>
          )}
          {destinationChanged && instance.api_key_set && (
            <Text size="xs" c="orange">
              The server address changed or certificate verification was turned
              off, so the stored {credential.toLowerCase()} cannot be kept.
              Enter it again to save the new address.
            </Text>
          )}
          {keyMode === "replace" && (
            <PasswordInput
              label={credential}
              autoComplete="new-password"
              {...form.getInputProps("apiKey")}
            />
          )}
          {keyMode !== "replace" && form.errors.apiKey && (
            <Text size="sm" c="red">
              {form.errors.apiKey}
            </Text>
          )}
          {keyMode === "clear" && (
            <Alert color="yellow">
              The saved {credential.toLowerCase()} will be removed when you
              save. Disable this instance to save without one.
            </Alert>
          )}
          <Switch
            label="Verify SSL certificate"
            {...form.getInputProps("verifySsl", { type: "checkbox" })}
          />
          <Text size="xs" c="dimmed">
            Certificate verification applies to HTTPS connections.
          </Text>
          <Group>
            <Button
              type="button"
              disabled={!configured}
              loading={test.isPending}
              onClick={() => test.mutate()}
            >
              Test
            </Button>
          </Group>
          <Text size="sm" c="dimmed">
            Test checks access, not refresh permission.
          </Text>
          {!configured && (
            <Text size="sm" c="dimmed">
              Enter a Server URL and {credential} to test this connection.
            </Text>
          )}
          {test.isSuccess && test.data.success && (
            <Alert color="green">
              {test.data.server_name
                ? `Connected to ${test.data.server_name}`
                : "Connection succeeded"}
              {kind !== "silo" && test.data.version
                ? ` (v${test.data.version})`
                : ""}
              .
            </Alert>
          )}
          {(test.isError || (test.isSuccess && !test.data.success)) && (
            <Alert color="red">
              {serverErrorMessage(test.error) ??
                `Connection test failed. Check the Server URL, ${credential.toLowerCase()}, certificate and server access.`}
            </Alert>
          )}
          <Text size="sm" c="dimmed">
            Test and Load libraries use the current fields, including unsaved
            changes.
          </Text>
          <Divider label="What this instance refreshes" />
          <Switch
            label="Refresh movies"
            {...form.getInputProps("refreshMovies", { type: "checkbox" })}
          />
          <Switch
            label="Refresh episodes"
            {...form.getInputProps("refreshEpisodes", { type: "checkbox" })}
          />
          {scoped && (
            <LibraryPickers
              kind={kind as "jellyfin" | "plex"}
              value={form.values.options}
              onChange={(value) => form.setFieldValue("options", value)}
              libraries={libraries}
              configured={configured}
            />
          )}
          {kind === "jellyfin" && (
            <>
              <Text size="sm">Refresh method</Text>
              <SegmentedControl
                aria-label="Refresh method"
                value={form.values.options.refresh_method ?? "immediate"}
                onChange={(value) =>
                  form.setFieldValue("options", {
                    ...form.values.options,
                    refresh_method: value as "immediate" | "async",
                  })
                }
                data={[
                  { value: "immediate", label: "Immediate" },
                  { value: "async", label: "Async" },
                ]}
              />
              <Text size="xs" c="dimmed">
                Immediate re-reads the item's metadata straight away. Async
                reports the file change and lets Jellyfin batch the rescan.
              </Text>
            </>
          )}
          {mapped && <Divider label="Path mappings" />}
          {(kind === "silo" || kind === "emby") && (
            <>
              <Group>
                <Button
                  type="button"
                  variant="light"
                  disabled={!configured}
                  loading={libraries.isPending}
                  onClick={() => libraries.mutate()}
                >
                  Load libraries
                </Button>
              </Group>
              {libraries.isPending && (
                <Text size="sm">Loading {name} libraries...</Text>
              )}
              {libraries.isError && (
                <Alert color="red">
                  Could not load {name} libraries. Check the connection and
                  library access. Saved mappings are preserved.
                </Alert>
              )}
              {libraries.isSuccess && libraries.data.length === 0 && (
                <Alert color="gray">
                  No supported libraries found. Enable a movie or series library
                  in {name} and check the API key's access.
                </Alert>
              )}
              {kind === "emby" &&
                libraries.isSuccess &&
                libraries.data.length > 0 && (
                  <Alert color="gray">
                    Loaded libraries:{" "}
                    {libraries.data
                      .map((lib) =>
                        lib.paths.length > 0
                          ? `${lib.name} (${lib.paths.join(", ")})`
                          : lib.name,
                      )
                      .join(", ")}
                  </Alert>
                )}
              {libraries.isIdle && (
                <Text size="sm" c="dimmed">
                  {kind === "emby"
                    ? "Load libraries to inspect available Emby folders for optional refresh mappings, or configure library sources after saving."
                    : "Load libraries to add mappings or choose an available Silo library."}
                </Text>
              )}
            </>
          )}
          {mapped && (
            <>
              <PathMappings
                kind={kind}
                value={form.values.mappings}
                onChange={(value) => form.setFieldValue("mappings", value)}
                libraries={libraries.data}
              />
              {form.errors.mappings && (
                <Text size="sm" c="red">
                  {form.errors.mappings}
                </Text>
              )}
            </>
          )}
          {save.isError && (
            <Alert color="red">
              {serverErrorMessage(save.error) ??
                `Could not save this instance. Check the name, full URL, ${credential.toLowerCase()} and library settings, then try again.`}
            </Alert>
          )}
          <Group justify="flex-end">
            <Button type="button" variant="default" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" loading={save.isPending}>
              Save instance
            </Button>
          </Group>
        </Stack>
      </form>
    </Modal>
  );
}

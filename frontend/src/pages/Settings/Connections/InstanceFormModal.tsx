import { FunctionComponent, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Badge,
  Button,
  Divider,
  Group,
  Modal,
  NumberInput,
  PasswordInput,
  SegmentedControl,
  Select,
  Stack,
  Switch,
  Text,
  TextInput,
} from "@mantine/core";
import { useForm } from "@mantine/form";
import { showNotification } from "@mantine/notifications";
import {
  faCircleCheck,
  faCircleXmark,
  faPlugCircleBolt,
  faShieldHalved,
  faWandMagicSparkles,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  useApplyArrInstanceDefaultProfile,
  useCreateArrInstance,
  useLanguageProfiles,
  useTestArrInstanceById,
  useTestArrInstanceConnection,
  useUpdateArrInstance,
} from "@/apis/hooks";
import type {
  ArrInstance,
  ArrInstanceTest,
  ArrInstanceUpdate,
  ArrKind,
  ArrMediaDefaults,
  ArrPathMapping,
  ArrSportsSettings,
  ArrSubtitleSettings,
} from "@/apis/raw/arrInstances";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import {
  GLOBAL_DEFAULT,
  hasMediaDefaultProfile,
  mediaDefaultsToValue,
  NO_PROFILE,
  valueToMediaDefaults,
} from "./mediaDefaults";
import {
  ARR_META,
  buildArrInstanceCreateBody,
  normalizeBaseUrl,
  stripLeadingSlash,
} from "./meta";
import SportsPaths from "./SportsPaths";
import SportsSettings from "./SportsSettings";
import SubtitleSettingsOverrides from "./SubtitleSettingsOverrides";

// How a stored API key is treated when editing. The key itself is never sent
// to the browser, so the form only ever carries a brand new value.
type KeyMode = "keep" | "replace" | "clear";

interface FormValues {
  kind: ArrKind;
  name: string;
  ip: string;
  port: number | string;
  baseUrl: string;
  ssl: boolean;
  verifySsl: boolean;
  httpTimeout: number | string;
  apiKey: string;
  enabled: boolean;
  isDefault: boolean;
  subtitleSettings: ArrSubtitleSettings;
  mediaDefaults: ArrMediaDefaults;
  sportsSettings: ArrSportsSettings;
  pathMappings: ArrPathMapping[];
}

function initialValues(
  kind: ArrKind,
  instance: ArrInstance | null,
): FormValues {
  if (instance) {
    return {
      kind: instance.kind,
      name: instance.name,
      ip: instance.ip,
      port: instance.port,
      baseUrl: stripLeadingSlash(instance.base_url),
      ssl: instance.ssl,
      verifySsl: instance.verify_ssl,
      httpTimeout: instance.http_timeout,
      apiKey: "",
      enabled: instance.enabled,
      isDefault: instance.is_default,
      subtitleSettings: instance.subtitle_settings ?? {},
      mediaDefaults: instance.media_defaults ?? {},
      sportsSettings: instance.sports_settings ?? {},
      pathMappings: instance.path_mappings ?? [],
    };
  }
  return {
    kind,
    name: "",
    ip: "",
    port: ARR_META[kind].defaultPort,
    baseUrl: "",
    ssl: false,
    verifySsl: true,
    httpTimeout: 60,
    apiKey: "",
    enabled: true,
    isDefault: false,
    subtitleSettings: {},
    mediaDefaults: {},
    sportsSettings: {},
    pathMappings: [],
  };
}

interface Props {
  opened: boolean;
  kind: ArrKind;
  instance: ArrInstance | null;
  onClose: () => void;
}

// The stored base URL the way the client builds its request URL from it: the
// leading slash added and one trailing slash dropped, no more. The form's own
// spelling strips every boundary slash, so a stored path with repeated ones
// still serves a different path than the single-slash spelling, and the
// comparison has to read the stored side the way the client does.
function storedClientBaseUrl(value: string) {
  let base = value || "/";
  if (!base.startsWith("/")) {
    base = `/${base}`;
  }
  if (base.endsWith("/")) {
    base = base.slice(0, -1);
  }
  return base;
}

// Whether the form's destination fields moved away from the loaded row. The
// base URL is compared the way the save compares it: the outgoing form path
// against the stored path the way the client builds it, so a repeated
// boundary slash the form's own spelling would strip away still counts as
// the move it is. Turning certificate verification back on only hardens the
// connection, so it is not a change.
function destinationMoved(values: FormValues, instance: ArrInstance | null) {
  return (
    instance !== null &&
    (values.ip.trim() !== instance.ip ||
      Number(values.port) !== instance.port ||
      normalizeBaseUrl(values.baseUrl) !==
        storedClientBaseUrl(instance.base_url) ||
      values.ssl !== instance.ssl ||
      (instance.verify_ssl && !values.verifySsl))
  );
}

// The backend asks for a password confirmation when a save changes the
// per-instance post-processing override. The whole subtitle_settings blob is
// sent on every save, so the change test compares against the loaded
// instance's stored override: a resend of the same overrides never prompts.
function postprocessingOverrideChanges(
  incoming: ArrSubtitleSettings | undefined,
  stored: ArrSubtitleSettings | undefined,
): boolean {
  const incomingGeneral = incoming?.general;
  const storedGeneral = stored?.general;
  for (const key of ["use_postprocessing", "postprocessing_cmd"] as const) {
    const hasIncoming = incomingGeneral !== undefined && key in incomingGeneral;
    const hasStored = storedGeneral !== undefined && key in storedGeneral;
    if (hasIncoming !== hasStored) return true;
    if (
      hasIncoming &&
      hasStored &&
      incomingGeneral?.[key] !== storedGeneral?.[key]
    ) {
      return true;
    }
  }
  return false;
}

const InstanceFormModal: FunctionComponent<Props> = ({
  opened,
  kind,
  instance,
  onClose,
}) => {
  const create = useCreateArrInstance();
  const update = useUpdateArrInstance();
  // Two test paths: `test` sends a typed key from the body (create/replace);
  // `testById` uses the instance's stored key server-side (keep current key).
  const test = useTestArrInstanceConnection();
  const testById = useTestArrInstanceById();
  const applyDefaultProfile = useApplyArrInstanceDefaultProfile();
  const { data: languageProfiles } = useLanguageProfiles();
  const runGated = useGatedAction();

  const [keyMode, setKeyMode] = useState<KeyMode>("keep");
  const hasStoredKey = instance !== null && instance.api_key_set;

  const resetTests = () => {
    test.reset();
    testById.reset();
  };

  const formRef = useRef<HTMLFormElement>(null);

  const form = useForm<FormValues>({
    initialValues: initialValues(kind, instance),
    validateInputOnBlur: true,
    validate: {
      pathMappings: (value, values) =>
        values.kind === "sportarr" &&
        value.some((pair) => pair.some((path) => !path.trim()))
          ? "Both paths are required for each mapping"
          : null,
      name: (value) => (value.trim().length ? null : "Name is required"),
      ip: (value) => (value.trim().length ? null : "Address is required"),
      port: (value) => {
        const port = Number(value);
        return Number.isInteger(port) && port >= 1 && port <= 65535
          ? null
          : "Port must be between 1 and 65535";
      },
      httpTimeout: (value) => {
        const timeout = Number(value);
        return Number.isInteger(timeout) && timeout >= 1
          ? null
          : "Timeout must be at least 1 second";
      },
    },
    // Any change makes a previous test result stale, so drop it.
    onValuesChange: () => resetTests(),
  });

  useEffect(() => {
    if (opened) {
      form.setValues(initialValues(kind, instance));
      form.resetDirty();
      form.clearErrors();
      setKeyMode("keep");
      resetTests();
    }
    // The form and test objects are recreated every render; syncing on them
    // would loop. This effect only needs to run when the modal opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [opened, kind, instance]);

  const meta = ARR_META[form.values.kind];

  // A destination change means the stored key cannot be kept: it was typed
  // with the address it is allowed to travel to. The moment a destination
  // field differs from the loaded row, the Keep mode is switched off and the
  // reason is shown, so the key is entered again rather than the save being
  // refused by the server with no explanation.
  const destinationChanged = destinationMoved(form.values, instance);
  useEffect(() => {
    // The comparison is read live off the form store rather than off the
    // render's boolean: on the open commit that boolean was captured before
    // the open effect's setValues applied, so it still compares the empty
    // defaults and would switch the mode off for a row nobody touched. The
    // form object is recreated every render and its `values` field holds the
    // same stale snapshot, so the live store is read through getValues(),
    // which the open effect above has already filled with the row's values
    // by the time this effect runs.
    if (
      destinationMoved(form.getValues(), instance) &&
      hasStoredKey &&
      keyMode === "keep"
    ) {
      setKeyMode("replace");
      resetTests();
    }
    // The form object is recreated every render, so syncing on it would
    // loop; the derived boolean still gates re-runs on user edits.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [destinationChanged]);

  // "Use the global default" is a real, selectable choice rather than a blank
  // field: an instance that has not opted in must READ as inheriting.
  const profileOptions = useMemo(
    () => [
      {
        value: GLOBAL_DEFAULT,
        label: "Use the global default",
      },
      { value: NO_PROFILE, label: "No profile" },
      ...(languageProfiles ?? []).map((profile) => ({
        value: String(profile.profileId),
        label: profile.name,
      })),
    ],
    [languageProfiles],
  );

  // The apply action works off the SAVED override, so it stays disabled while
  // the selector holds an unsaved value.
  const savedProfileChoice = mediaDefaultsToValue(instance?.media_defaults);
  const profileChoiceDirty =
    mediaDefaultsToValue(form.values.mediaDefaults) !== savedProfileChoice;
  const canApplyDefaultProfile =
    instance !== null &&
    !profileChoiceDirty &&
    hasMediaDefaultProfile(instance.media_defaults);

  const changeKind = (next: ArrKind) => {
    const previousDefault = ARR_META[form.values.kind].defaultPort;
    if (form.values.port === previousDefault || form.values.port === "") {
      form.setFieldValue("port", ARR_META[next].defaultPort);
    }
    form.setFieldValue("kind", next);
  };

  // The typed key is included unless the user chose to keep or clear a stored
  // one. Stored keys never leave the server, so they cannot be re-sent here.
  const typedApiKey = (): string | undefined => {
    if (hasStoredKey && keyMode !== "replace") {
      return undefined;
    }
    const typed = form.values.apiKey.trim();
    return typed.length ? typed : undefined;
  };

  const runTest = () => {
    const checks = [
      form.validateField("ip"),
      form.validateField("port"),
      form.validateField("httpTimeout"),
    ];
    if (checks.some((check) => check.hasError)) {
      return;
    }
    const values = form.values;
    const overrides = {
      ip: values.ip.trim(),
      port: Number(values.port),
      base_url: normalizeBaseUrl(values.baseUrl),
      ssl: values.ssl,
      verify_ssl: values.verifySsl,
      http_timeout: Number(values.httpTimeout),
    };
    // Keeping the stored key: test server-side with that key (it never reaches
    // the browser), using the on-screen connection values as overrides.
    if (instance && hasStoredKey && keyMode === "keep") {
      test.reset();
      testById.mutate({ id: instance.id, overrides });
      return;
    }
    // Creating, replacing, or clearing the key: test with the typed key (if
    // any) straight from the body.
    testById.reset();
    const body: ArrInstanceTest = { kind: values.kind, ...overrides };
    const key = typedApiKey();
    if (key) {
      body.api_key = key;
    }
    test.mutate(body);
  };

  const testResult = testById.data ?? test.data;
  const testPending = test.isPending || testById.isPending;
  const testErrored = test.isError || testById.isError;

  const saving = create.isPending || update.isPending;

  const submit = form.onSubmit(
    (values) => {
      const perform = () => {
        const common = {
          name: values.name.trim(),
          ip: values.ip.trim(),
          port: Number(values.port),
          base_url: normalizeBaseUrl(values.baseUrl),
          ssl: values.ssl,
          verify_ssl: values.verifySsl,
          http_timeout: Number(values.httpTimeout),
          enabled: values.enabled,
        };
        const typed = values.apiKey.trim();
        if (instance) {
          const body: ArrInstanceUpdate = {
            ...common,
            is_default: values.isDefault,
            // Always sent so clearing every override (an empty object) removes the
            // stored block server-side; an absent key would instead preserve it.
            subtitle_settings: values.subtitleSettings,
            media_defaults: values.mediaDefaults,
            // Always sent for a Sportarr, for the same reason subtitle_settings
            // above is: the blob is the complete set of overrides, so omitting it
            // when empty made clearing the last one impossible.
            ...(values.kind === "sportarr"
              ? { sports_settings: values.sportsSettings }
              : {}),
          };
          if (
            values.kind === "sportarr" &&
            JSON.stringify(values.pathMappings) !==
              JSON.stringify(instance.path_mappings ?? [])
          ) {
            body["path_mappings"] = values.pathMappings;
          }
          if (hasStoredKey) {
            if (keyMode === "replace" && typed.length) {
              body.api_key = typed;
            }
            if (keyMode === "clear") {
              body.clear_api_key = true;
            }
          } else if (typed.length) {
            body.api_key = typed;
          }
          update.mutate(
            { id: instance.id, body },
            {
              onSuccess: () => {
                showNotification({
                  color: "green",
                  message: `Instance "${common.name}" updated`,
                });
                onClose();
              },
            },
          );
        } else {
          const body = buildArrInstanceCreateBody(values.kind, {
            name: common.name,
            ip: common.ip,
            port: common.port,
            base_url: common.base_url,
            ssl: common.ssl,
            verify_ssl: common.verify_ssl,
            http_timeout: common.http_timeout,
            enabled: common.enabled,
            isDefault: values.isDefault,
            apiKey: typed.length ? typed : undefined,
            subtitleSettings: values.subtitleSettings,
            mediaDefaults: values.mediaDefaults,
          });
          if (values.kind === "sportarr")
            body["sports_settings"] = values.sportsSettings;
          if (values.kind === "sportarr" && values.pathMappings.length)
            body["path_mappings"] = values.pathMappings;
          create.mutate(body, {
            onSuccess: () => {
              showNotification({
                color: "green",
                message: `Instance "${common.name}" added`,
              });
              onClose();
            },
          });
        }
      };
      if (
        postprocessingOverrideChanges(
          values.subtitleSettings,
          instance?.subtitle_settings,
        )
      ) {
        void runGated(perform, "save these instance settings");
      } else {
        perform();
      }
    },
    () => {
      window.requestAnimationFrame(() => {
        const invalid = formRef.current?.querySelector<HTMLElement>(
          '[aria-invalid="true"], [data-error="true"]',
        );
        invalid?.focus();
      });
    },
  );

  return (
    <Modal
      opened={opened}
      onClose={onClose}
      title={
        instance
          ? `Edit ${instance.name}`
          : `Add ${ARR_META[form.values.kind].label} instance`
      }
      size="lg"
      centered
    >
      <form ref={formRef} onSubmit={submit}>
        <Stack gap="md">
          {!instance && (
            <SegmentedControl
              fullWidth
              value={form.values.kind}
              onChange={(value) => changeKind(value as ArrKind)}
              data={(["sonarr", "radarr", "sportarr"] as const).map(
                (value) => ({
                  value,
                  label: (
                    <Group gap={8} justify="center" wrap="nowrap">
                      <FontAwesomeIcon icon={ARR_META[value].icon} />
                      <span>{ARR_META[value].label}</span>
                    </Group>
                  ),
                }),
              )}
            />
          )}

          <TextInput
            label="Name"
            placeholder={`e.g. Main ${meta.label}`}
            required
            data-autofocus
            {...form.getInputProps("name")}
          />

          <Group gap="md" align="flex-start" wrap="nowrap">
            <TextInput
              label="Address"
              description="Hostname or IPv4 address"
              placeholder="127.0.0.1"
              required
              style={{ flex: 1 }}
              {...form.getInputProps("ip")}
            />
            <NumberInput
              label="Port"
              w={110}
              min={1}
              max={65535}
              allowDecimal={false}
              hideControls
              required
              {...form.getInputProps("port")}
            />
          </Group>

          <Group gap="md" align="flex-start" wrap="nowrap">
            <TextInput
              label="Base URL"
              description="Only needed behind a reverse proxy"
              leftSection={
                <Text size="sm" c="dimmed">
                  /
                </Text>
              }
              placeholder={form.values.kind}
              style={{ flex: 1 }}
              {...form.getInputProps("baseUrl")}
            />
            <NumberInput
              label="Timeout"
              description="Seconds"
              w={110}
              min={1}
              allowDecimal={false}
              {...form.getInputProps("httpTimeout")}
            />
          </Group>

          <Group gap="xl">
            <Switch
              label="Use SSL"
              {...form.getInputProps("ssl", { type: "checkbox" })}
            />
            <Switch
              label="Verify certificate"
              disabled={!form.values.ssl}
              {...form.getInputProps("verifySsl", { type: "checkbox" })}
            />
          </Group>

          {hasStoredKey ? (
            <Stack gap={6}>
              <Group gap="xs">
                <Text size="sm" fw={500}>
                  API Key
                </Text>
                <Badge
                  size="xs"
                  variant="light"
                  color="green"
                  leftSection={<FontAwesomeIcon icon={faShieldHalved} />}
                >
                  Stored
                </Badge>
              </Group>
              <SegmentedControl
                size="xs"
                value={keyMode}
                onChange={(value) => {
                  setKeyMode(value as KeyMode);
                  resetTests();
                }}
                data={[
                  // The stored key was typed for the saved address, so Keep
                  // cannot be picked while the destination differs; a typed
                  // replacement key stays in the form across mode switches,
                  // so switching back to Replace does not lose it.
                  {
                    value: "keep",
                    label: "Keep current key",
                    disabled: destinationChanged,
                  },
                  { value: "replace", label: "Replace" },
                  { value: "clear", label: "Clear" },
                ]}
              />
              {keyMode === "keep" && (
                <Text size="xs" c="dimmed">
                  The stored key never leaves the server, so it is not shown
                  here. Connection tests use it automatically.
                </Text>
              )}
              {destinationChanged && hasStoredKey && (
                <Text size="xs" c="orange">
                  The address changed or certificate verification was turned
                  off, so the stored key cannot be kept. Enter the API key again
                  to save or test the new address.
                </Text>
              )}
              {keyMode === "replace" && (
                <PasswordInput
                  placeholder="Enter the new API key"
                  aria-label="New API key"
                  autoComplete="new-password"
                  {...form.getInputProps("apiKey")}
                />
              )}
              {keyMode === "clear" && (
                <Text size="xs" c="orange">
                  The stored key will be removed when you save.
                </Text>
              )}
            </Stack>
          ) : (
            <PasswordInput
              label="API Key"
              description={
                instance
                  ? "No key is stored yet. Enter one to authenticate."
                  : `Found in ${meta.label} under Settings, General`
              }
              placeholder="API key"
              autoComplete="new-password"
              {...form.getInputProps("apiKey")}
            />
          )}

          <Divider />

          <Group gap="xl">
            <Switch
              label="Enabled"
              {...form.getInputProps("enabled", { type: "checkbox" })}
            />
            <Switch
              label={`Default ${meta.label} instance`}
              {...form.getInputProps("isDefault", { type: "checkbox" })}
            />
          </Group>

          {form.values.kind === "sportarr" && (
            <>
              <Divider label="Path mappings" labelPosition="left" />
              <div
                aria-describedby={
                  form.errors.pathMappings
                    ? "sportarr-path-mappings-error"
                    : undefined
                }
              >
                <SportsPaths
                  value={form.values.pathMappings}
                  onChange={(value) =>
                    form.setFieldValue("pathMappings", value)
                  }
                />
              </div>
              {form.errors.pathMappings && (
                <Text
                  id="sportarr-path-mappings-error"
                  role="alert"
                  c="red"
                  size="sm"
                >
                  {form.errors.pathMappings}
                </Text>
              )}
            </>
          )}

          <Divider label="Default language profile" labelPosition="left" />

          <Select
            label={`Profile for newly synced ${meta.profileMedia}`}
            description={
              form.values.kind === "sportarr"
                ? "Newly synced leagues use this profile. Existing leagues keep their profiles."
                : `Assigned to ${meta.media} this instance adds from now on. A matching ` +
                  `${meta.label} tag still wins over this, and this wins over the global ` +
                  `default set in Settings, Languages. ${meta.listLabel} already in the ` +
                  `database keep the profile they have.`
            }
            data={profileOptions}
            allowDeselect={false}
            value={mediaDefaultsToValue(form.values.mediaDefaults)}
            onChange={(value) =>
              form.setFieldValue(
                "mediaDefaults",
                valueToMediaDefaults(value ?? GLOBAL_DEFAULT),
              )
            }
          />

          {instance !== null && (
            <Group justify="space-between" align="center" wrap="nowrap">
              <Text size="xs" c="dimmed">
                {profileChoiceDirty
                  ? "Save the instance to use this profile."
                  : `Optional: fill this profile in on ${meta.media} from this ` +
                    `instance that have no profile yet. Items that already have ` +
                    `one are left alone; to change those, use the profile ` +
                    `selector in the ${meta.listLabel} list.`}
              </Text>
              <Button
                type="button"
                variant="light"
                leftSection={<FontAwesomeIcon icon={faWandMagicSparkles} />}
                disabled={!canApplyDefaultProfile}
                loading={applyDefaultProfile.isPending}
                onClick={() => applyDefaultProfile.mutate(instance.id)}
              >
                Apply to unset
              </Button>
            </Group>
          )}

          {form.values.kind === "sportarr" && (
            <SportsSettings
              value={form.values.sportsSettings}
              onChange={(value) => form.setFieldValue("sportsSettings", value)}
            />
          )}

          <Divider label="Subtitle settings (optional)" labelPosition="left" />

          <SubtitleSettingsOverrides
            kind={form.values.kind}
            value={form.values.subtitleSettings}
            onChange={(next) => form.setFieldValue("subtitleSettings", next)}
          />

          <Divider label="Connection check" labelPosition="left" />

          <Group justify="space-between" align="center" wrap="nowrap">
            <Text size="xs" c="dimmed">
              Tests the values above without saving anything.
            </Text>
            <Button
              type="button"
              variant="light"
              leftSection={<FontAwesomeIcon icon={faPlugCircleBolt} />}
              loading={testPending}
              onClick={runTest}
            >
              Test Connection
            </Button>
          </Group>

          {testResult &&
            (testResult.ok ? (
              <Alert
                color="green"
                icon={<FontAwesomeIcon icon={faCircleCheck} />}
                title={`Connected to ${testResult.app_name ?? meta.label}`}
              >
                {testResult.version
                  ? `Version ${testResult.version}`
                  : "The instance responded successfully."}
              </Alert>
            ) : (
              <Alert
                color="red"
                icon={<FontAwesomeIcon icon={faCircleXmark} />}
                title="Connection failed"
              >
                {testResult.message ??
                  testResult.error ??
                  "The instance did not respond."}
              </Alert>
            ))}
          {testErrored && (
            <Alert
              color="red"
              icon={<FontAwesomeIcon icon={faCircleXmark} />}
              title="Test failed"
            >
              Could not reach the Bazarr API to run the connection test.
            </Alert>
          )}

          <Group justify="flex-end" mt="xs">
            <Button type="button" variant="default" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" loading={saving}>
              {instance ? "Save changes" : "Add instance"}
            </Button>
          </Group>
        </Stack>
      </form>
    </Modal>
  );
};

export default InstanceFormModal;

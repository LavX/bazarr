/* eslint-disable camelcase -- transport field names match backend API. */
import {
  FunctionComponent,
  ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link } from "react-router";
import {
  Alert,
  Anchor,
  Badge,
  Button,
  Group,
  SimpleGrid,
  Stack,
  Text,
  Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { faFloppyDisk, faVial } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import {
  useLinkedServiceStatus,
  usePrepareLinkedService,
  useSavePluginSettings,
  useTestPluginSettings,
} from "@/apis/hooks/pluginSettings";
import type {
  LinkedServiceInfo,
  PluginActionResult,
  PluginFieldOption,
  PluginFieldValue,
  PluginHostFlag,
  PluginHostFlags,
  PluginSettingsAction,
  PluginSettingsData,
  PluginSettingsDraft,
  PluginSettingsField,
  PluginSettingsPageSchema,
  PluginSettingsSection,
  PluginTestResult,
} from "@/apis/raw/pluginSettings";
import { Message, Section } from "@/pages/Settings/components";
import { FieldControl } from "./FieldControl";
import { ModelPickerField } from "./ModelPickerField";
import { ObjectListField } from "./ObjectListField";
import {
  extractErrorMessage,
  fieldInstanceKey,
  FormConfig,
  hasOriginChanged,
  initialConfig,
  isEmpty,
  isFieldVisible,
  matchesWhen,
  reconcileNewlyVisible,
} from "./schema";
import { SectionAction } from "./SectionAction";
import {
  HelpTip,
  isServiceBusy,
  isServiceImageMissing,
  servicePhase,
  ServicePickerField,
} from "./ServicePickerField";

interface PluginSettingsFormProps {
  pluginId: string;
  data: PluginSettingsData;
  schema: PluginSettingsPageSchema;
}

function humanize(key: string): string {
  const text = key.replace(/[_-]+/g, " ").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function normalizeHostFlags(
  raw: PluginSettingsData["host_flags"],
): PluginHostFlags | null {
  if (!raw || typeof raw !== "object") {
    return null;
  }
  if (Array.isArray((raw as PluginHostFlags).flags)) {
    const flags = (raw as PluginHostFlags).flags.filter(
      (flag) => flag && typeof flag.key === "string",
    );
    return flags.length > 0 ? { ...(raw as PluginHostFlags), flags } : null;
  }
  const flags: PluginHostFlag[] = Object.entries(raw)
    .filter(([, value]) => typeof value === "boolean")
    .map(([key, value]) => ({
      key,
      label: humanize(key),
      value: value as boolean,
    }));
  return flags.length > 0 ? { flags } : null;
}

function flagValues(flags: PluginHostFlags | null): Record<string, boolean> {
  const values: Record<string, boolean> = {};
  (flags?.flags ?? []).forEach((flag) => {
    values[flag.key] = Boolean(flag.value);
  });
  return values;
}

function isNumeric(field: PluginSettingsField) {
  return field.type === "integer" || field.type === "number";
}

const GPU_OR_CONTAINER_ERROR_RE =
  /\b(nvidia|cuda|vulkan|dri|gpu|docker|runtime|container|device|socket|image|pull)\b/i;

function shouldShowGpuHelp(
  service: LinkedServiceInfo | undefined,
  error: string | null,
): boolean {
  if (!service || (!service.gpu_help && !service.help_url)) {
    return false;
  }
  if (!service.ready) {
    return true;
  }
  return Boolean(error && GPU_OR_CONTAINER_ERROR_RE.test(error));
}

/** Splits visible fields into rows, putting consecutive number inputs side by side. */
function layoutRows(fields: PluginSettingsField[]): PluginSettingsField[][] {
  const rows: PluginSettingsField[][] = [];
  fields.forEach((field) => {
    const last = rows[rows.length - 1];
    if (
      isNumeric(field) &&
      last !== undefined &&
      last.length < 3 &&
      last.every(isNumeric)
    ) {
      last.push(field);
    } else {
      rows.push([field]);
    }
  });
  return rows;
}

export const PluginSettingsForm: FunctionComponent<PluginSettingsFormProps> = ({
  pluginId,
  data,
  schema,
}) => {
  const saveMutation = useSavePluginSettings(pluginId);
  const testMutation = useTestPluginSettings(pluginId);
  const prepareMutation = usePrepareLinkedService(pluginId);

  const hostFlags = useMemo(
    () => normalizeHostFlags(data.host_flags),
    [data.host_flags],
  );

  const [config, setConfig] = useState<FormConfig>(() => initialConfig(data));
  const [secretValues, setSecretValues] = useState<Record<string, string>>({});
  const [clearedSecrets, setClearedSecrets] = useState<string[]>([]);
  const [flags, setFlags] = useState<Record<string, boolean>>(() =>
    flagValues(hostFlags),
  );
  const [dirty, setDirty] = useState(false);
  const [fetched, setFetched] = useState<Record<string, PluginFieldOption[]>>(
    {},
  );
  const [refreshToken, setRefreshToken] = useState(0);
  const [testResult, setTestResult] = useState<PluginTestResult | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [servicePolling, setServicePolling] = useState(false);

  useEffect(() => {
    if (!dirty) {
      setConfig(initialConfig(data));
      setFlags(flagValues(hostFlags));
      setSecretValues({});
      setClearedSecrets([]);
    }
  }, [data, dirty, hostFlags]);

  const formState = useMemo<FormConfig>(
    () => ({ ...flags, ...config }),
    [config, flags],
  );

  const actionsById = useMemo(() => {
    const map: Record<string, PluginSettingsAction> = {};
    (schema.actions ?? []).forEach((action) => {
      map[action.id] = action;
    });
    return map;
  }, [schema.actions]);

  // Actions a picker offers follow their own visible_when as well.
  const visibleActionsById = useMemo(() => {
    const map: Record<string, PluginSettingsAction> = {};
    Object.values(actionsById).forEach((action) => {
      if (matchesWhen(action.visible_when, formState)) {
        map[action.id] = action;
      }
    });
    return map;
  }, [actionsById, formState]);

  // Linked managed services.
  const serviceField = schema.service_field;
  const serviceModeActive =
    Boolean(schema.service_capability) &&
    (!schema.service_mode_field ||
      config[schema.service_mode_field] === schema.service_mode_value);
  const selectedServiceId =
    serviceField && typeof config[serviceField] === "string"
      ? (config[serviceField] as string)
      : "";
  const liveStatus = useLinkedServiceStatus(
    pluginId,
    selectedServiceId,
    config,
    Boolean(data.installed && serviceModeActive),
    servicePolling,
  );
  const linked = liveStatus.data ?? data.linked_services ?? undefined;
  const hostAvailable = linked?.managed_containers_available !== false;
  const activeService = useMemo(
    () =>
      (linked?.services ?? []).find(
        (svc) =>
          svc.installed &&
          svc.enabled &&
          svc.active &&
          (!selectedServiceId || svc.id === selectedServiceId),
      ),
    [linked?.services, selectedServiceId],
  );
  const activeServiceId = activeService?.id ?? "";
  const activePhase = servicePhase(activeService);
  const serviceBusy = isServiceBusy(activeService) || prepareMutation.isPending;
  const serviceImageMissing = isServiceImageMissing(activeService);

  // Live options are asked again when a value they may depend on changes: anything the field's
  // visibility reads, plus the service mode and service fields.
  const optionsDepsKey = useCallback(
    (
      section: PluginSettingsSection,
      field: PluginSettingsField,
      state: FormConfig,
    ) => {
      const keys = new Set<string>([
        ...Object.keys(section.visible_when ?? {}),
        ...Object.keys(field.visible_when ?? {}),
        ...(field.options_depends_on ?? []),
      ]);
      if (schema.service_mode_field) keys.add(schema.service_mode_field);
      if (schema.service_field) keys.add(schema.service_field);
      keys.delete(field.key);
      return JSON.stringify(
        Array.from(keys)
          .sort((a, b) => a.localeCompare(b))
          .map((key) => [key, state[key] ?? null]),
      );
    },
    [schema.service_field, schema.service_mode_field],
  );

  // Live options are cached per dependency context so switching modes never leaks stale options.
  const fetchedKeyFor = useCallback(
    (
      section: PluginSettingsSection,
      field: PluginSettingsField,
      state: FormConfig,
    ) =>
      `${fieldInstanceKey(section, field)}|${optionsDepsKey(section, field, state)}`,
    [optionsDepsKey],
  );

  const resetTestState = useCallback(() => {
    setTestResult(null);
    setTestError(null);
    setServicePolling(false);
  }, []);

  const updateConfig = useCallback(
    (key: string, value: PluginFieldValue) => {
      setConfig((prev) => {
        const next = { ...prev, [key]: value };
        const reconciled = reconcileNewlyVisible(
          schema,
          { ...flags, ...prev },
          { ...flags, ...next },
          (section, field, state) =>
            fetched[fetchedKeyFor(section, field, state)],
        );
        const out = { ...next };
        schema.sections.forEach((section) =>
          section.fields.forEach((field) => {
            if (reconciled[field.key] !== next[field.key]) {
              out[field.key] = reconciled[field.key];
            }
          }),
        );
        return out;
      });
      if (key === schema.service_field || key === schema.service_mode_field) {
        resetTestState();
      }
      setDirty(true);
    },
    [fetched, fetchedKeyFor, flags, resetTestState, schema],
  );

  const buildDraft = useCallback((): PluginSettingsDraft => {
    const secrets: Record<string, string> = {};
    Object.entries(secretValues).forEach(([key, value]) => {
      if (value.trim() && !clearedSecrets.includes(key)) {
        secrets[key] = value.trim();
      }
    });
    return {
      config,
      secrets,
      clear_secrets: clearedSecrets,
    };
  }, [clearedSecrets, config, secretValues]);

  const title = schema.title || data.name || pluginId;

  const handleSave = useCallback(() => {
    saveMutation.mutate(
      {
        ...buildDraft(),
        ...(hostFlags ? { host_flags: flags } : {}),
      },
      {
        onSuccess: () => {
          setDirty(false);
          notifications.show({
            title: `${title} Settings Saved`,
            message: `Updated ${title} configuration.`,
            color: "green",
          });
        },
        onError: (error: unknown) => {
          notifications.show({
            title: "Could Not Save Settings",
            message: extractErrorMessage(
              error,
              `Failed to save ${title} settings.`,
            ),
            color: "red",
          });
        },
      },
    );
  }, [buildDraft, flags, hostFlags, saveMutation, title]);

  const handleTest = useCallback(() => {
    setTestResult(null);
    setTestError(null);
    testMutation.mutate(buildDraft(), {
      onSuccess: (result) => {
        if (result.pending) {
          setServicePolling(true);
          return;
        }
        if (result.ok === false) {
          setTestError(result.message || "The test did not pass.");
          return;
        }
        setTestResult(result);
      },
      onError: (error: unknown) => {
        setTestError(extractErrorMessage(error, `${title} test failed.`));
      },
    });
  }, [buildDraft, testMutation, title]);

  const handlePrepare = useCallback(() => {
    if (!activeService) {
      return;
    }
    resetTestState();
    setServicePolling(true);
    prepareMutation.mutate(
      { serviceId: activeService.id, config },
      {
        onError: (error: unknown) => {
          setServicePolling(false);
          setTestError(
            extractErrorMessage(error, "Could not start service setup."),
          );
        },
      },
    );
  }, [activeService, config, prepareMutation, resetTestState]);

  // A prepare that finishes while this page waits runs the test it was started for.
  const prevPhase = useRef({ serviceId: "", phase: "idle" });
  useEffect(() => {
    const prev = prevPhase.current;
    prevPhase.current = { serviceId: activeServiceId, phase: activePhase };
    const sameService =
      prev.serviceId !== "" && prev.serviceId === activeServiceId;
    const readyAfterWait =
      prev.phase === "pulling" ||
      prev.phase === "starting" ||
      (servicePolling && prev.phase !== "ready");
    if (sameService && readyAfterWait && activePhase === "ready") {
      setServicePolling(false);
      if (schema.test_action) {
        handleTest();
      }
    } else if (!serviceBusy && activePhase !== "idle") {
      setServicePolling(false);
    }
  }, [
    activePhase,
    activeServiceId,
    handleTest,
    schema.test_action,
    serviceBusy,
    servicePolling,
  ]);

  const originField = schema.origin_field;
  const originChanged =
    originField !== undefined &&
    hasOriginChanged(
      String(data.config?.[originField] ?? ""),
      String(config[originField] ?? ""),
    );
  const originLabel = useMemo(() => {
    if (!originField) {
      return undefined;
    }
    for (const section of schema.sections) {
      const field = section.fields.find((item) => item.key === originField);
      if (field) {
        return field.label;
      }
    }
    return undefined;
  }, [originField, schema.sections]);

  const visibleSections = useMemo(
    () =>
      schema.sections
        .filter((section) => matchesWhen(section.visible_when, formState))
        .map((section) => ({
          section,
          fields: section.fields.filter((field) =>
            isFieldVisible(section, field, formState),
          ),
          actions: (schema.actions ?? []).filter(
            (action) =>
              action.section === section.id &&
              matchesWhen(action.visible_when, formState),
          ),
        }))
        .filter((entry) => entry.fields.length > 0 || entry.actions.length > 0),
    [formState, schema.actions, schema.sections],
  );

  const looseActions = useMemo(() => {
    const referenced = new Set<string>();
    schema.sections.forEach((section) =>
      section.fields.forEach((field) => {
        if (field.download_action) referenced.add(field.download_action);
        if (field.delete_action) referenced.add(field.delete_action);
      }),
    );
    const sectionIds = new Set(schema.sections.map((section) => section.id));
    return (schema.actions ?? []).filter(
      (action) =>
        !referenced.has(action.id) &&
        !(action.section && sectionIds.has(action.section)) &&
        matchesWhen(action.visible_when, formState),
    );
  }, [formState, schema.actions, schema.sections]);

  const missingRequired = visibleSections.some(({ fields }) =>
    fields.some((field) => {
      if (!field.required || field.type === "service_picker") {
        return false;
      }
      if (field.type === "secret") {
        const stored =
          data.secrets_configured?.[field.key] === true &&
          !clearedSecrets.includes(field.key);
        return !stored && !(secretValues[field.key] ?? "").trim();
      }
      return isEmpty(config[field.key]);
    }),
  );

  const serviceUnusable =
    serviceModeActive && (!activeService || !hostAvailable || serviceBusy);

  const onActionDone = useCallback(
    (action: PluginSettingsAction, result: PluginActionResult) => {
      if (action.result_field && typeof result.value === "string") {
        updateConfig(action.result_field, result.value);
      }
      setRefreshToken((token) => token + 1);
    },
    [updateConfig],
  );

  const renderField = (
    section: PluginSettingsSection,
    field: PluginSettingsField,
  ): ReactNode => {
    const instance = fieldInstanceKey(section, field);
    if (
      field.type === "model_picker" ||
      (field.type === "choice" && Boolean(field.options_op))
    ) {
      const depsKey = optionsDepsKey(section, field, formState);
      const fetchedKey = `${instance}|${depsKey}`;
      return (
        <ModelPickerField
          key={instance}
          pluginId={pluginId}
          field={field}
          value={config[field.key]}
          onChange={(next) => updateConfig(field.key, next)}
          fetched={fetched[fetchedKey]}
          onFetched={(requestDeps, list) =>
            setFetched((prev) => ({
              ...prev,
              [`${instance}|${requestDeps}`]: list,
            }))
          }
          buildDraft={buildDraft}
          actions={visibleActionsById}
          disabled={
            !data.installed ||
            (serviceModeActive && (serviceUnusable || serviceImageMissing))
          }
          refreshToken={refreshToken}
          depsKey={depsKey}
          serviceModeActive={serviceModeActive}
          onActionDone={onActionDone}
        />
      );
    }
    if (field.type === "service_picker") {
      return (
        <ServicePickerField
          key={instance}
          field={field}
          value={config[field.key]}
          onChange={(next) => updateConfig(field.key, next)}
          linked={linked}
          activeService={activeService}
          onPrepare={handlePrepare}
          preparing={prepareMutation.isPending}
          suppressSetupError={Boolean(testError || testResult)}
        />
      );
    }
    if (field.type === "object_list") {
      return (
        <ObjectListField
          key={instance}
          idPrefix={instance}
          field={field}
          value={config[field.key]}
          onChange={(next) => updateConfig(field.key, next)}
          disabled={!data.installed}
        />
      );
    }
    return (
      <FieldControl
        key={instance}
        field={field}
        value={config[field.key]}
        onChange={(next) => updateConfig(field.key, next)}
        originLabel={originLabel}
        secret={
          field.type === "secret"
            ? {
                configured: data.secrets_configured?.[field.key] === true,
                value: secretValues[field.key] ?? "",
                cleared: clearedSecrets.includes(field.key),
                originChanged,
              }
            : undefined
        }
        onSecretChange={(next) => {
          setSecretValues((prev) => ({ ...prev, [field.key]: next }));
          setClearedSecrets((prev) => prev.filter((key) => key !== field.key));
          setDirty(true);
        }}
        onSecretClear={() => {
          setSecretValues((prev) => ({ ...prev, [field.key]: "" }));
          setClearedSecrets((prev) =>
            prev.includes(field.key) ? prev : [...prev, field.key],
          );
          setDirty(true);
        }}
      />
    );
  };

  const statusLabel = data.available
    ? "Ready"
    : data.enabled
      ? "Needs Configuration"
      : "Disabled";
  const statusColor = data.available
    ? "green"
    : data.enabled
      ? "yellow"
      : "gray";
  const testLabel = schema.test_action?.label || "Test";

  return (
    <Stack gap="md" maw={900}>
      <Group justify="space-between" align="center" wrap="wrap">
        <Group gap="sm" align="center">
          <Title order={2}>{title}</Title>
          {data.version && (
            <Badge variant="light" color="blue">
              v{data.version}
            </Badge>
          )}
          <Badge variant="light" color={statusColor}>
            {statusLabel}
          </Badge>
        </Group>
        <Group gap="sm" align="center">
          <Anchor
            component={Link}
            to={`/plugin-hub?tab=installed&type=${encodeURIComponent(data.kind)}`}
            size="sm"
          >
            Manage in Plugin Hub
          </Anchor>
          {schema.test_action && (
            <Button
              variant="default"
              leftSection={<FontAwesomeIcon icon={faVial} />}
              onClick={handleTest}
              loading={testMutation.isPending}
              disabled={
                testMutation.isPending || missingRequired || serviceUnusable
              }
            >
              {testLabel}
            </Button>
          )}
          <Button
            leftSection={<FontAwesomeIcon icon={faFloppyDisk} />}
            onClick={handleSave}
            loading={saveMutation.isPending}
            disabled={!dirty || saveMutation.isPending}
          >
            Save
          </Button>
        </Group>
      </Group>
      {schema.description && <Text c="dimmed">{schema.description}</Text>}

      {!data.enabled && (
        <Alert color="yellow" title="Plugin Disabled">
          <Text size="sm">
            {`${title} is switched off in Plugin Hub. Enable it there to use it.`}
          </Text>
        </Alert>
      )}
      {data.enabled && !data.available && data.reason && (
        <Alert color="yellow" title="Not Ready Yet">
          <Text size="sm">{data.reason}</Text>
        </Alert>
      )}

      {testResult && (
        <Alert color="green" title={testResult.server || `${testLabel} Passed`}>
          <Stack gap={4}>
            {testResult.message && <Text size="sm">{testResult.message}</Text>}
            {typeof testResult.latency_ms === "number" && (
              <Text size="xs" c="dimmed">
                Latency: {testResult.latency_ms} ms
              </Text>
            )}
            {(testResult.details ?? []).map((detail) => (
              <Text key={detail.label} size="xs" c="dimmed">
                {detail.label}: {detail.value}
              </Text>
            ))}
          </Stack>
        </Alert>
      )}
      {testError && (
        <Alert color="red" title={`${testLabel} Failed`}>
          <Stack gap="xs">
            <Text size="sm">{testError}</Text>
            {serviceModeActive &&
              activeService &&
              shouldShowGpuHelp(activeService, testError) && (
                <HelpTip
                  text={activeService.gpu_help ?? ""}
                  url={activeService.help_url}
                />
              )}
          </Stack>
        </Alert>
      )}
      {testMutation.isPending && (
        <Message>
          {serviceModeActive && !activeService?.ready
            ? `Starting ${activeService?.name || "managed container"} and testing connection...`
            : `Testing connection to ${title}...`}
        </Message>
      )}
      {servicePolling && !serviceBusy && !testResult && !testError && (
        <Message>Waiting for the service to start before testing.</Message>
      )}

      {visibleSections.map(({ section, fields, actions }) => (
        <Section key={section.id} header={section.title}>
          {section.description && <Message>{section.description}</Message>}
          {layoutRows(fields).map((row) =>
            row.length === 1 ? (
              renderField(section, row[0])
            ) : (
              <SimpleGrid
                key={row.map((field) => field.key).join("+")}
                cols={{ base: 1, sm: row.length }}
                spacing="sm"
              >
                {row.map((field) => renderField(section, field))}
              </SimpleGrid>
            ),
          )}
          {actions.map((action) => (
            <SectionAction
              key={action.id}
              pluginId={pluginId}
              action={action}
              buildDraft={buildDraft}
              disabled={!data.installed}
              onDone={onActionDone}
            />
          ))}
        </Section>
      ))}

      {looseActions.length > 0 && (
        <Section header="Actions">
          {looseActions.map((action) => (
            <SectionAction
              key={action.id}
              pluginId={pluginId}
              action={action}
              buildDraft={buildDraft}
              disabled={!data.installed}
              onDone={onActionDone}
            />
          ))}
        </Section>
      )}

      {hostFlags && (
        <Section header={hostFlags.title || "Host Integration"}>
          {hostFlags.flags
            .filter((flag) => matchesWhen(flag.visible_when, formState))
            .map((flag) => (
              <FieldControl
                key={flag.key}
                field={{
                  key: flag.key,
                  type: "toggle",
                  label: flag.label,
                  description: flag.description,
                }}
                value={flags[flag.key] ?? false}
                onChange={(next) => {
                  setFlags((prev) => ({ ...prev, [flag.key]: next === true }));
                  setDirty(true);
                }}
              />
            ))}
        </Section>
      )}
    </Stack>
  );
};

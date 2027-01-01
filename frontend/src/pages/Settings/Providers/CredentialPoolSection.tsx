import { FunctionComponent, useMemo, useState } from "react";
import {
  Alert,
  Badge,
  Button,
  Divider,
  Group,
  NumberInput,
  PasswordInput,
  Stack,
  Switch,
  Text,
  TextInput,
} from "@mantine/core";
import { AxiosError } from "axios";
import { capitalize } from "lodash";
import {
  useCreateProviderCredential,
  useDeleteProviderCredential,
  useProviderCredentialPool,
  useTestProviderCredential,
  useUpdateProviderCredential,
} from "@/apis/hooks/providers";
import type {
  ProviderCredentialEntry,
  ProviderCredentialState,
} from "@/apis/raw/providers";
import type { AvailableInput } from "./list";

const SENSITIVE_CREDENTIAL_KEYS = new Set([
  "apikey",
  "api_key",
  "token",
  "passkey",
  "secret",
  "password",
  "cookies",
]);

const ACCOUNT_TEXT_KEYS = new Set(["username", "user", "email", "account"]);

export function extractPoolableFields(inputs?: AvailableInput[]): {
  secretFields: { key: string; label: string }[];
  overrideFields: { key: string; label: string }[];
} {
  const secretFields: { key: string; label: string }[] = [];
  const overrideFields: { key: string; label: string }[] = [];
  for (const input of inputs ?? []) {
    const label = input.name ?? capitalize(input.key);
    const lowered = input.key.toLowerCase();
    if (input.type === "password" || SENSITIVE_CREDENTIAL_KEYS.has(lowered)) {
      secretFields.push({ key: input.key, label });
    } else if (input.type === "text" && ACCOUNT_TEXT_KEYS.has(lowered)) {
      overrideFields.push({ key: input.key, label });
    }
  }
  return { secretFields, overrideFields };
}

const STATE_META: Record<
  ProviderCredentialState,
  { label: string; color: string }
> = {
  active: { label: "Active", color: "green" },
  throttled: { label: "Throttled", color: "yellow" },
  exhausted: { label: "Exhausted", color: "orange" },
  auth_failed: { label: "Auth failed", color: "red" },
};

function formatCooldown(seconds: number): string {
  if (seconds <= 0) return "";
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.ceil(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  const rem = minutes % 60;
  return rem > 0 ? `${hours}h ${rem}m` : `${hours}h`;
}

function errorMessageOf(error: unknown): string {
  if (error instanceof AxiosError) {
    const data = error.response?.data as { error?: string } | undefined;
    if (data?.error) return data.error;
  }
  return error instanceof Error ? error.message : "Request failed";
}

interface CredentialPoolSectionProps {
  providerId: string;
  inputs?: AvailableInput[];
}

export const CredentialPoolSection: FunctionComponent<
  CredentialPoolSectionProps
> = ({ providerId, inputs }) => {
  const { secretFields, overrideFields } = useMemo(
    () => extractPoolableFields(inputs),
    [inputs],
  );
  const isPoolable = secretFields.length > 0 || overrideFields.length > 0;

  const { data: entries = [], isLoading } = useProviderCredentialPool(
    providerId,
    isPoolable,
  );
  const createMutation = useCreateProviderCredential(providerId);
  const updateMutation = useUpdateProviderCredential(providerId);
  const deleteMutation = useDeleteProviderCredential(providerId);
  const testMutation = useTestProviderCredential(providerId);

  const [formMode, setFormMode] = useState<"closed" | "add" | "edit">("closed");
  const [editingId, setEditingId] = useState<number | null>(null);
  const [label, setLabel] = useState("");
  const [priority, setPriority] = useState<number>(0);
  const [secretValues, setSecretValues] = useState<Record<string, string>>({});
  const [overrideValues, setOverrideValues] = useState<Record<string, string>>(
    {},
  );
  const [formError, setFormError] = useState<string | null>(null);
  const [testNotice, setTestNotice] = useState<{
    entryId: number;
    ok: boolean;
    message: string;
  } | null>(null);

  if (!isPoolable) {
    return null;
  }

  const openAdd = () => {
    setFormMode("add");
    setEditingId(null);
    setLabel("");
    setPriority(0);
    setSecretValues({});
    setOverrideValues({});
    setFormError(null);
  };

  const openEdit = (entry: ProviderCredentialEntry) => {
    setFormMode("edit");
    setEditingId(entry.id);
    setLabel(entry.label);
    setPriority(entry.priority);
    // Never prefill password/secret inputs; empty means keep stored secret.
    setSecretValues({});
    const nextOverrides: Record<string, string> = {};
    for (const field of overrideFields) {
      const existing = entry.non_secret_overrides?.[field.key];
      if (existing !== undefined && existing !== null) {
        nextOverrides[field.key] = String(existing);
      }
    }
    setOverrideValues(nextOverrides);
    setFormError(null);
  };

  const closeForm = () => {
    setFormMode("closed");
    setEditingId(null);
    setFormError(null);
  };

  const handleSubmit = async () => {
    setFormError(null);
    const trimmedLabel = label.trim();
    if (!trimmedLabel) {
      setFormError("Label is required");
      return;
    }

    const filteredSecrets: Record<string, string> = {};
    for (const [k, v] of Object.entries(secretValues)) {
      if (v.trim()) {
        filteredSecrets[k] = v;
      }
    }
    const filteredOverrides: Record<string, string> = {};
    for (const [k, v] of Object.entries(overrideValues)) {
      if (v.trim()) {
        filteredOverrides[k] = v.trim();
      }
    }

    try {
      if (formMode === "add") {
        await createMutation.mutateAsync({
          label: trimmedLabel,
          priority,
          enabled: true,
          secrets: filteredSecrets,
          /* eslint-disable camelcase -- backend API contract */
          non_secret_overrides:
            Object.keys(filteredOverrides).length > 0
              ? filteredOverrides
              : undefined,
          /* eslint-enable camelcase */
        });
      } else if (formMode === "edit" && editingId !== null) {
        await updateMutation.mutateAsync({
          entryId: editingId,
          payload: {
            label: trimmedLabel,
            priority,
            ...(Object.keys(filteredSecrets).length > 0
              ? { secrets: filteredSecrets }
              : {}),
            /* eslint-disable camelcase -- backend API contract */
            non_secret_overrides: filteredOverrides,
            /* eslint-enable camelcase */
          },
        });
      }
      closeForm();
    } catch (error) {
      setFormError(errorMessageOf(error));
    }
  };

  const busy =
    createMutation.isPending ||
    updateMutation.isPending ||
    deleteMutation.isPending ||
    testMutation.isPending;

  return (
    <Stack gap="xs">
      <Divider my="xs" />
      <Group justify="space-between" align="center">
        <Text size="sm" fw={600}>
          Credential Pool
        </Text>
        {formMode === "closed" && (
          <Button size="xs" variant="light" onClick={openAdd}>
            Add credential
          </Button>
        )}
      </Group>
      <Text size="xs" c="dimmed">
        Rotate multiple accounts or API keys for this provider. When one key
        hits a rate limit or daily download cap, Bazarr automatically fails over
        to the next healthy entry.
      </Text>

      {!isLoading && entries.length === 0 && formMode === "closed" && (
        <Text size="xs" c="dimmed">
          No pooled credentials configured. The primary credentials above are
          used.
        </Text>
      )}

      {entries.map((entry, idx) => {
        const meta = STATE_META[entry.state] ?? STATE_META.active;
        const cooldownText = formatCooldown(entry.cooldown_remaining_seconds);
        const usageText =
          entry.daily_limit_observed !== null
            ? `${entry.daily_used} / ${entry.daily_limit_observed} daily`
            : entry.daily_used > 0
              ? `${entry.daily_used} used today`
              : null;

        return (
          <Stack key={entry.id} gap={6}>
            {idx > 0 && <Divider />}
            <Group justify="space-between" align="center" wrap="wrap" gap="xs">
              <Group gap="xs" align="center">
                <Text size="sm" fw={500}>
                  {entry.label}
                </Text>
                <Badge size="xs" color={meta.color} variant="light">
                  {meta.label}
                </Badge>
                {cooldownText && (
                  <Text size="xs" c="dimmed">
                    Resets in {cooldownText}
                  </Text>
                )}
                {usageText && (
                  <Text size="xs" c="dimmed">
                    {usageText}
                  </Text>
                )}
                <Text size="xs" c="dimmed">
                  Priority {entry.priority}
                </Text>
              </Group>
              <Switch
                size="xs"
                aria-label={`Enable ${entry.label}`}
                checked={entry.enabled}
                disabled={busy}
                onChange={(event) =>
                  updateMutation.mutate({
                    entryId: entry.id,
                    payload: { enabled: event.currentTarget.checked },
                  })
                }
              />
            </Group>
            <Group gap="xs" wrap="wrap">
              <Button
                size="xs"
                variant="default"
                disabled={busy}
                onClick={async () => {
                  try {
                    const res = await testMutation.mutateAsync(entry.id);
                    setTestNotice({
                      entryId: entry.id,
                      ok: res.ok,
                      message: res.message,
                    });
                  } catch (err) {
                    setTestNotice({
                      entryId: entry.id,
                      ok: false,
                      message: errorMessageOf(err),
                    });
                  }
                }}
              >
                Test
              </Button>
              {entry.state !== "active" && (
                <Button
                  size="xs"
                  variant="light"
                  color="yellow"
                  disabled={busy}
                  onClick={() =>
                    updateMutation.mutate({
                      entryId: entry.id,
                      // eslint-disable-next-line camelcase -- backend API contract
                      payload: { reset_cooldown: true },
                    })
                  }
                >
                  Reset Cooldown
                </Button>
              )}
              <Button
                size="xs"
                variant="subtle"
                disabled={busy}
                onClick={() => openEdit(entry)}
              >
                Edit
              </Button>
              <Button
                size="xs"
                variant="subtle"
                color="red"
                disabled={busy}
                onClick={() => deleteMutation.mutate(entry.id)}
              >
                Delete
              </Button>
            </Group>
            {testNotice?.entryId === entry.id && (
              <Text size="xs" c={testNotice.ok ? "green" : "red"}>
                {testNotice.message}
              </Text>
            )}
          </Stack>
        );
      })}

      {formMode !== "closed" && (
        <Stack gap="xs" pt="xs">
          <Divider />
          <Text size="sm" fw={500}>
            {formMode === "add" ? "New credential entry" : "Edit credential"}
          </Text>
          {formError && (
            <Alert color="red" py="xs">
              {formError}
            </Alert>
          )}
          <Group grow align="flex-start">
            <TextInput
              label="Label"
              placeholder="Primary VIP or Backup Key"
              value={label}
              onChange={(event) => setLabel(event.currentTarget.value)}
            />
            <NumberInput
              label="Priority"
              value={priority}
              onChange={(value) =>
                setPriority(typeof value === "number" ? value : 0)
              }
              min={0}
              max={1000}
              allowDecimal={false}
            />
          </Group>
          {overrideFields.map((field) => (
            <TextInput
              key={field.key}
              label={field.label}
              value={overrideValues[field.key] ?? ""}
              onChange={(event) => {
                const nextValue = event.currentTarget.value;
                setOverrideValues((prev) => ({
                  ...prev,
                  [field.key]: nextValue,
                }));
              }}
            />
          ))}
          {secretFields.map((field) => (
            <PasswordInput
              key={field.key}
              label={field.label}
              placeholder={
                formMode === "edit"
                  ? "Leave blank to keep stored secret"
                  : undefined
              }
              value={secretValues[field.key] ?? ""}
              onChange={(event) => {
                const nextValue = event.currentTarget.value;
                setSecretValues((prev) => ({
                  ...prev,
                  [field.key]: nextValue,
                }));
              }}
            />
          ))}
          <Group justify="flex-end" gap="xs">
            <Button size="xs" variant="default" onClick={closeForm}>
              Cancel
            </Button>
            <Button size="xs" loading={busy} onClick={handleSubmit}>
              {formMode === "add" ? "Save credential" : "Update credential"}
            </Button>
          </Group>
        </Stack>
      )}
    </Stack>
  );
};

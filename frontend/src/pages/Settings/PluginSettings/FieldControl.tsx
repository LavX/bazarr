import { FunctionComponent } from "react";
import {
  Button,
  Group,
  NumberInput,
  PasswordInput,
  Select,
  Stack,
  Switch,
  Textarea,
  TextInput,
} from "@mantine/core";
import type {
  PluginFieldValue,
  PluginSettingsField,
} from "@/apis/raw/pluginSettings";
import { FreeTextDropdown } from "@/components/inputs/FreeTextDropdown";
import { Message } from "@/pages/Settings/components";

export interface SecretState {
  configured: boolean;
  value: string;
  cleared: boolean;
  /** True when the origin this secret is bound to changed since the last save. */
  originChanged: boolean;
}

interface FieldControlProps {
  id?: string;
  field: PluginSettingsField;
  value: PluginFieldValue | undefined;
  onChange: (value: PluginFieldValue) => void;
  disabled?: boolean;
  secret?: SecretState;
  onSecretChange?: (value: string) => void;
  onSecretClear?: () => void;
  originLabel?: string;
}

function asString(value: PluginFieldValue | undefined): string {
  if (value === undefined || value === null || Array.isArray(value)) {
    return "";
  }
  return String(value);
}

function asNumber(value: PluginFieldValue | undefined): number | string {
  if (typeof value === "number") {
    return value;
  }
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : "";
  }
  return "";
}

function decimalScaleOf(step: number | undefined): number | undefined {
  if (step === undefined || Number.isInteger(step)) {
    return undefined;
  }
  const [, decimals = ""] = String(step).split(".");
  return Math.max(decimals.length, 1);
}

/** Renders one scalar field. Pickers have their own components. */
export const FieldControl: FunctionComponent<FieldControlProps> = ({
  id,
  field,
  value,
  onChange,
  disabled,
  secret,
  onSecretChange,
  onSecretClear,
  originLabel,
}) => {
  const description = field.description ? (
    <Message>{field.description}</Message>
  ) : null;

  switch (field.type) {
    case "toggle":
      return (
        <Stack gap={4}>
          <Switch
            id={id}
            label={field.label}
            checked={value === true}
            disabled={disabled}
            onChange={(event) => onChange(event.currentTarget.checked)}
          />
          {description}
        </Stack>
      );
    case "choice":
      if (field.free_text) {
        return (
          <Stack gap={4}>
            <FreeTextDropdown
              id={id}
              label={field.label}
              placeholder={field.placeholder ?? "Select or type an option"}
              required={field.required}
              disabled={disabled}
              options={(field.options ?? []).map((option) => ({
                value: String(option.value),
                label: option.label || String(option.value),
              }))}
              value={asString(value)}
              onChange={onChange}
            />
            {description}
          </Stack>
        );
      }
      return (
        <Stack gap={4}>
          <Select
            id={id}
            label={field.label}
            placeholder={field.placeholder}
            required={field.required}
            disabled={disabled}
            data={(field.options ?? []).map((option) => ({
              value: option.value,
              label: option.label,
            }))}
            value={asString(value) || null}
            onChange={(next) => {
              if (next !== null) {
                onChange(next);
              }
            }}
            allowDeselect={false}
          />
          {(() => {
            const selected = (field.options ?? []).find(
              (option) => option.value === value,
            );
            return selected?.description ? (
              <Message>{selected.description}</Message>
            ) : null;
          })()}
          {description}
        </Stack>
      );
    case "integer":
    case "number": {
      const isInteger = field.type === "integer";
      return (
        <Stack gap={4}>
          <NumberInput
            id={id}
            label={field.label}
            placeholder={field.placeholder}
            required={field.required}
            disabled={disabled}
            min={field.min}
            max={field.max}
            step={field.step ?? (isInteger ? 1 : undefined)}
            allowDecimal={!isInteger}
            decimalScale={isInteger ? undefined : decimalScaleOf(field.step)}
            value={asNumber(value)}
            onChange={(next) => {
              if (typeof next === "number") {
                onChange(next);
              } else if (next === "") {
                onChange(
                  typeof field.default === "number" ? field.default : null,
                );
              }
            }}
          />
          {description}
        </Stack>
      );
    }
    case "textarea":
      return (
        <Stack gap={4}>
          <Textarea
            id={id}
            label={field.label}
            placeholder={field.placeholder}
            required={field.required}
            disabled={disabled}
            maxLength={field.max_length}
            rows={3}
            value={asString(value)}
            onChange={(event) => onChange(event.currentTarget.value)}
          />
          {description}
        </Stack>
      );
    case "secret": {
      const state = secret ?? {
        configured: false,
        value: "",
        cleared: false,
        originChanged: false,
      };
      const storedActive = state.configured && !state.cleared;
      return (
        <Stack gap={4}>
          <Group align="flex-end" gap="sm" wrap="nowrap">
            <PasswordInput
              id={id}
              style={{ flex: 1, minWidth: 0 }}
              label={field.label}
              required={field.required && !storedActive}
              disabled={disabled}
              maxLength={field.max_length}
              placeholder={
                storedActive
                  ? "Stored securely (enter a new value to replace)"
                  : field.placeholder
              }
              autoComplete="new-password"
              value={state.value}
              onChange={(event) => onSecretChange?.(event.currentTarget.value)}
            />
            {storedActive && (
              <Button
                variant="default"
                disabled={disabled}
                onClick={onSecretClear}
              >
                Clear
              </Button>
            )}
          </Group>
          {state.cleared ? (
            <Message>The stored value will be removed when you save.</Message>
          ) : (
            description
          )}
          {field.origin_bound_secret &&
            storedActive &&
            state.originChanged &&
            state.value.trim() === "" && (
              <Message type="warning">
                {`The stored value is cleared on save because ${originLabel ?? "the address"} changed. Enter it again to keep using it.`}
              </Message>
            )}
        </Stack>
      );
    }
    case "text":
    default:
      return (
        <Stack gap={4}>
          <TextInput
            id={id}
            label={field.label}
            type={field.url ? "url" : undefined}
            placeholder={field.placeholder}
            required={field.required}
            disabled={disabled}
            maxLength={field.max_length}
            value={asString(value)}
            onChange={(event) => onChange(event.currentTarget.value)}
          />
          {description}
        </Stack>
      );
  }
};

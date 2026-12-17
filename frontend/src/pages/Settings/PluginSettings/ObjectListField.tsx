import { FunctionComponent, useCallback, useMemo, useRef } from "react";
import { ActionIcon, Button, Divider, Group, Stack, Text } from "@mantine/core";
import {
  faArrowDown,
  faArrowUp,
  faPlus,
  faTrash,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import type {
  PluginFieldScalar,
  PluginFieldValue,
  PluginObjectRow,
  PluginSettingsField,
} from "@/apis/raw/pluginSettings";
import { Message } from "@/pages/Settings/components";
import { FieldControl } from "./FieldControl";
import { defaultObjectRow, matchesWhen } from "./schema";

interface ObjectListFieldProps {
  idPrefix?: string;
  field: PluginSettingsField;
  value: PluginFieldValue | undefined;
  onChange: (rows: PluginObjectRow[]) => void;
  disabled?: boolean;
  error?: string;
}

function isObjectRow(entry: unknown): entry is PluginObjectRow {
  return typeof entry === "object" && entry !== null && !Array.isArray(entry);
}

/** Renders a repeatable list of scalar-field rows separated by hairline dividers. */
export const ObjectListField: FunctionComponent<ObjectListFieldProps> = ({
  idPrefix,
  field,
  value,
  onChange,
  disabled = false,
  error,
}) => {
  const rows = useMemo<PluginObjectRow[]>(
    () => (Array.isArray(value) ? value.filter(isObjectRow) : []),
    [value],
  );
  const subFields = useMemo(() => field.fields ?? [], [field.fields]);
  const minItems = field.min_items ?? 0;
  const maxItems = field.max_items;
  const prefix = idPrefix ?? field.key;

  const keyMapRef = useRef<WeakMap<PluginObjectRow, string>>(new WeakMap());
  const nextKeyRef = useRef(0);
  const getRowKey = (row: PluginObjectRow): string => {
    const existing = keyMapRef.current.get(row);
    if (existing) {
      return existing;
    }
    const created = `row-${++nextKeyRef.current}`;
    keyMapRef.current.set(row, created);
    return created;
  };

  const handleAdd = useCallback(() => {
    if (disabled || (maxItems !== undefined && rows.length >= maxItems)) {
      return;
    }
    onChange([...rows, defaultObjectRow(subFields)]);
  }, [disabled, maxItems, onChange, rows, subFields]);

  const handleRemove = useCallback(
    (index: number) => {
      if (disabled || rows.length <= minItems) {
        return;
      }
      onChange(rows.filter((_, idx) => idx !== index));
    },
    [disabled, minItems, onChange, rows],
  );

  const handleMove = useCallback(
    (from: number, to: number) => {
      if (disabled || to < 0 || to >= rows.length || from === to) {
        return;
      }
      const next = [...rows];
      const [moved] = next.splice(from, 1);
      next.splice(to, 0, moved);
      onChange(next);
    },
    [disabled, onChange, rows],
  );

  const handleSubFieldChange = useCallback(
    (index: number, key: string, nextValue: PluginFieldScalar) => {
      if (disabled) {
        return;
      }
      const prevRow = rows[index];
      const updatedRow: PluginObjectRow = { ...prevRow, [key]: nextValue };
      const existingKey = keyMapRef.current.get(prevRow);
      if (existingKey) {
        keyMapRef.current.set(updatedRow, existingKey);
      }
      const next = rows.map((row, idx) => (idx === index ? updatedRow : row));
      onChange(next);
    },
    [disabled, onChange, rows],
  );

  const atMax = maxItems !== undefined && rows.length >= maxItems;

  return (
    <Stack gap="xs">
      <Stack gap={2}>
        <Text fw={500} size="sm">
          {field.label}
          {field.required && (
            <Text span c="red" ml={4}>
              *
            </Text>
          )}
        </Text>
        {field.description && <Message>{field.description}</Message>}
        {error && (
          <Text size="xs" c="red" role="alert">
            {error}
          </Text>
        )}
      </Stack>

      {rows.length === 0 ? (
        <Text size="sm" c="dimmed">
          No items configured.
        </Text>
      ) : (
        <Stack gap="sm">
          {rows.map((row, index) => {
            const rawLabel = field.item_label_field
              ? row[field.item_label_field]
              : undefined;
            const labelText =
              typeof rawLabel === "string" || typeof rawLabel === "number"
                ? String(rawLabel).trim()
                : "";
            const rowTitle = labelText || `Item ${index + 1}`;
            const visibleSubFields = subFields.filter((subField) =>
              matchesWhen(subField.visible_when, row),
            );

            return (
              <Stack key={getRowKey(row)} gap="xs">
                {index > 0 && <Divider />}
                <Group
                  justify="space-between"
                  align="center"
                  gap="sm"
                  wrap="nowrap"
                >
                  <Text
                    fw={600}
                    size="sm"
                    style={{
                      minWidth: 0,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {rowTitle}
                  </Text>
                  <Group gap={4} wrap="nowrap">
                    <ActionIcon
                      variant="subtle"
                      color="gray"
                      size="sm"
                      aria-label={`Move item ${index + 1} up`}
                      disabled={disabled || index === 0}
                      onClick={() => handleMove(index, index - 1)}
                    >
                      <FontAwesomeIcon icon={faArrowUp} />
                    </ActionIcon>
                    <ActionIcon
                      variant="subtle"
                      color="gray"
                      size="sm"
                      aria-label={`Move item ${index + 1} down`}
                      disabled={disabled || index === rows.length - 1}
                      onClick={() => handleMove(index, index + 1)}
                    >
                      <FontAwesomeIcon icon={faArrowDown} />
                    </ActionIcon>
                    <ActionIcon
                      variant="subtle"
                      color="red"
                      size="sm"
                      aria-label={`Remove item ${index + 1}`}
                      disabled={disabled || rows.length <= minItems}
                      onClick={() => handleRemove(index)}
                    >
                      <FontAwesomeIcon icon={faTrash} />
                    </ActionIcon>
                  </Group>
                </Group>
                <Stack gap="xs" pl="sm">
                  {visibleSubFields.map((subField) => (
                    <FieldControl
                      key={subField.key}
                      id={`${prefix}-${index}-${subField.key}`}
                      field={subField}
                      value={row[subField.key]}
                      disabled={disabled}
                      onChange={(next) => {
                        if (!Array.isArray(next)) {
                          handleSubFieldChange(index, subField.key, next);
                        }
                      }}
                    />
                  ))}
                </Stack>
              </Stack>
            );
          })}
        </Stack>
      )}

      <Group>
        <Button
          variant="default"
          size="xs"
          leftSection={<FontAwesomeIcon icon={faPlus} />}
          disabled={disabled || atMax}
          onClick={handleAdd}
        >
          {field.add_label || "Add item"}
        </Button>
      </Group>
    </Stack>
  );
};

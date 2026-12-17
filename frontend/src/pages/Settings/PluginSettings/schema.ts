import type {
  PluginFieldOption,
  PluginFieldValue,
  PluginObjectRow,
  PluginSettingsData,
  PluginSettingsField,
  PluginSettingsPageSchema,
  PluginSettingsSection,
  PluginVisibleWhen,
} from "@/apis/raw/pluginSettings";

export type FormConfig = Record<string, PluginFieldValue>;

/** Every key must match; an array matches any of its members, a scalar by strict equality. */
export function matchesWhen(
  when: PluginVisibleWhen | undefined,
  state: Readonly<Record<string, PluginFieldValue | undefined>>,
): boolean {
  if (!when) {
    return true;
  }
  return Object.entries(when).every(([key, expected]) => {
    const current = Object.prototype.hasOwnProperty.call(state, key)
      ? state[key]
      : undefined;
    if (Array.isArray(expected)) {
      return expected.some((value) => valuesEqual(current, value));
    }
    return valuesEqual(current, expected);
  });
}

function isObjectRow(value: unknown): value is PluginObjectRow {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function cloneObjectList(value: unknown): PluginObjectRow[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.filter(isObjectRow).map((row) => ({ ...row }));
}

function valuesEqual(
  current: PluginFieldValue | undefined,
  expected: PluginFieldValue,
): boolean {
  if (Array.isArray(current) || Array.isArray(expected)) {
    if (!Array.isArray(current) || !Array.isArray(expected)) {
      return false;
    }
    try {
      return JSON.stringify(current) === JSON.stringify(expected);
    } catch {
      return false;
    }
  }
  if (
    (typeof current === "object" && current !== null) ||
    (typeof expected === "object" && expected !== null)
  ) {
    return false;
  }
  if (current === undefined || current === null) {
    return expected === null || expected === "" || expected === false;
  }
  return current === expected;
}

export function isFieldVisible(
  section: PluginSettingsSection,
  field: PluginSettingsField,
  state: FormConfig,
): boolean {
  return (
    matchesWhen(section.visible_when, state) &&
    matchesWhen(field.visible_when, state)
  );
}

/** Field defaults, first declaration wins, under the saved config. */
export function initialConfig(data: PluginSettingsData): FormConfig {
  const defaults: FormConfig = {};
  const objectListKeys = new Set<string>();
  for (const section of data.settings_page?.sections ?? []) {
    for (const field of section.fields) {
      if (field.type === "object_list") {
        objectListKeys.add(field.key);
      }
      if (
        field.type !== "secret" &&
        !Object.prototype.hasOwnProperty.call(defaults, field.key)
      ) {
        if (field.type === "object_list") {
          defaults[field.key] = cloneObjectList(field.default);
        } else if (field.default !== undefined) {
          defaults[field.key] = field.default;
        }
      }
    }
  }
  const merged: FormConfig = { ...defaults, ...(data.config ?? {}) };
  for (const key of objectListKeys) {
    merged[key] = cloneObjectList(merged[key]);
  }
  return merged;
}

/** Builds a new object_list row from each sub-field's default or scalar fallback. */
export function defaultObjectRow(
  fields: PluginSettingsField[],
): PluginObjectRow {
  const row: PluginObjectRow = {};
  for (const field of fields) {
    if (field.default !== undefined && !Array.isArray(field.default)) {
      row[field.key] = field.default;
      continue;
    }
    switch (field.type) {
      case "integer":
      case "number": {
        const base =
          typeof field.min === "number" && Number.isFinite(field.min)
            ? field.min
            : 0;
        row[field.key] = field.type === "integer" ? Math.trunc(base) : base;
        break;
      }
      case "toggle":
        row[field.key] = false;
        break;
      case "choice":
        row[field.key] =
          field.options && field.options.length > 0
            ? field.options[0].value
            : "";
        break;
      case "text":
      case "textarea":
      default:
        row[field.key] = "";
        break;
    }
  }
  return row;
}

export function isEmpty(value: PluginFieldValue | undefined): boolean {
  return (
    value === undefined ||
    value === null ||
    (typeof value === "string" && value.trim() === "") ||
    (Array.isArray(value) && value.length === 0)
  );
}

/** Joins live options over static ones, keeping the live entry when both carry a value. */
export function mergeOptions(
  staticOptions: PluginFieldOption[] | undefined,
  fetched: PluginFieldOption[] | undefined,
): PluginFieldOption[] {
  const seen = new Set<string>();
  const merged: PluginFieldOption[] = [];
  for (const option of [...(fetched ?? []), ...(staticOptions ?? [])]) {
    if (!seen.has(option.value)) {
      seen.add(option.value);
      merged.push(option);
    }
  }
  return merged;
}

export function fieldInstanceKey(
  section: PluginSettingsSection,
  field: PluginSettingsField,
) {
  return `${section.id}.${field.key}`;
}

/**
 * Fields that just became visible because another value changed get a value that suits them. A picker
 * whose options are fixed falls back to its default when the carried value is not one of them, and a
 * free-text picker drops a value that only belongs to a sibling field with the same key.
 */
export function reconcileNewlyVisible(
  schema: PluginSettingsPageSchema,
  prev: FormConfig,
  next: FormConfig,
  fetchedFor: (
    section: PluginSettingsSection,
    field: PluginSettingsField,
    state: FormConfig,
  ) => PluginFieldOption[] | undefined,
): FormConfig {
  const result = { ...next };
  const appeared: Array<[PluginSettingsSection, PluginSettingsField]> = [];
  const disappeared: PluginSettingsField[] = [];
  for (const section of schema.sections) {
    for (const field of section.fields) {
      const before = isFieldVisible(section, field, prev);
      const after = isFieldVisible(section, field, next);
      if (!before && after) {
        appeared.push([section, field]);
      } else if (before && !after) {
        disappeared.push(field);
      }
    }
  }

  for (const [section, field] of appeared) {
    if (field.type !== "choice" && field.type !== "model_picker") {
      continue;
    }
    const value = result[field.key];
    const own = mergeOptions(field.options, fetchedFor(section, field, next));
    const ownValues = new Set(own.map((option) => option.value));
    const fallback = field.default ?? (field.free_text ? "" : value);
    if (typeof value === "string" && ownValues.has(value)) {
      continue;
    }
    if (isEmpty(value)) {
      if (field.default !== undefined) {
        result[field.key] = field.default;
      }
      continue;
    }
    if (!field.free_text) {
      if (own.length > 0) {
        result[field.key] = fallback ?? null;
      }
      continue;
    }
    const belongsToSibling = disappeared.some(
      (sibling) =>
        sibling.key === field.key &&
        (sibling.options ?? []).some((option) => option.value === value),
    );
    if (belongsToSibling) {
      result[field.key] = fallback ?? "";
    }
  }
  return result;
}

export function formatBytes(bytes: number | null | undefined): string {
  if (!bytes || bytes <= 0) {
    return "";
  }
  const mb = bytes / (1024 * 1024);
  if (mb >= 1024) {
    return `${(mb / 1024).toFixed(2)} GB`;
  }
  if (mb >= 1) {
    return `${Math.round(mb)} MB`;
  }
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

export function extractErrorMessage(error: unknown, fallback: string): string {
  if (error && typeof error === "object") {
    const resp = (error as { response?: { data?: { message?: unknown } } })
      .response;
    if (typeof resp?.data?.message === "string" && resp.data.message.trim()) {
      return resp.data.message;
    }
    const message = (error as { message?: unknown }).message;
    if (typeof message === "string" && message.trim()) {
      return message;
    }
  }
  return fallback;
}

export function errorStatus(error: unknown): number | undefined {
  if (error && typeof error === "object") {
    const status = (error as { response?: { status?: unknown } }).response
      ?.status;
    return typeof status === "number" ? status : undefined;
  }
  return undefined;
}

/** True when two URL strings point at different origins (scheme, host or port). */
export function hasOriginChanged(saved: string, draft: string): boolean {
  const a = saved.trim();
  const b = draft.trim();
  if (a === b) {
    return false;
  }
  try {
    return new URL(a).origin !== new URL(b).origin;
  } catch {
    return true;
  }
}

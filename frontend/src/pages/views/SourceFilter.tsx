import { Select } from "@mantine/core";

interface Props {
  labels: Map<MediaSourceKey, string>;
  value: MediaSourceKey | readonly MediaSourceKey[] | null;
  onChange: (value: string | null) => void;
  includeSources?: boolean;
  showSingleSource?: boolean;
  showSingleOwner?: boolean;
  showLabel?: boolean;
}

const multipleSelection = "multiple";

export default function SourceFilter({
  labels,
  value,
  onChange,
  includeSources = true,
  showSingleSource = false,
  showSingleOwner = false,
  showLabel = false,
}: Props) {
  const hasSource =
    showSingleSource &&
    [...labels.keys()].some((key) => key.startsWith("source:"));
  const selected = typeof value === "string" ? [value] : (value ?? []);
  if (labels.size <= 1 && !selected.length && !hasSource && !showSingleOwner)
    return null;
  const label = includeSources ? "Source" : "Instance";

  // History can restore several keys from the URL. Keep its single-choice
  // control usable to replace or clear that scope, and show every active key.
  const summary =
    selected.length > 1
      ? selected.map((key) => labels.get(key) ?? key).join(", ")
      : undefined;
  return (
    <Select
      aria-label={label}
      label={showLabel ? label : undefined}
      placeholder={includeSources ? "All sources" : "All instances"}
      data={[
        ...(summary
          ? [{ value: multipleSelection, label: summary, disabled: true }]
          : []),
        ...Array.from(labels, ([value, label]) => ({ value, label })),
      ]}
      title={summary}
      value={summary ? multipleSelection : (selected[0] ?? null)}
      onChange={(next) => {
        if (next !== multipleSelection) onChange(next);
      }}
      allowDeselect
      searchable
      clearable
      clearButtonProps={{
        "aria-label": `Clear ${label.toLowerCase()} filter`,
        "aria-hidden": false,
        tabIndex: 0,
      }}
      size="sm"
      w={156}
    />
  );
}

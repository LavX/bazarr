import { FunctionComponent, useState } from "react";
import { Button, Group, Progress, Stack, TextInput } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { usePluginAction } from "@/apis/hooks/pluginSettings";
import type {
  PluginActionResult,
  PluginSettingsAction,
  PluginSettingsDraft,
} from "@/apis/raw/pluginSettings";
import { Message } from "@/pages/Settings/components";
import { extractErrorMessage, formatBytes } from "./schema";
import { useTrackedPluginJob } from "./useTrackedPluginJob";

interface SectionActionProps {
  pluginId: string;
  action: PluginSettingsAction;
  buildDraft: () => PluginSettingsDraft;
  disabled: boolean;
  onDone: (action: PluginSettingsAction, result: PluginActionResult) => void;
}

function inputValid(pattern: string | undefined, value: string): boolean {
  if (!pattern || pattern.length > 256 || value.length > 2048) {
    return true;
  }
  try {
    return new RegExp(pattern).test(value);
  } catch {
    // A pattern the browser cannot compile never blocks the button; the server validates again.
    return true;
  }
}

/** A manifest action rendered as a button, with any inputs it declares beside it. */
export const SectionAction: FunctionComponent<SectionActionProps> = ({
  pluginId,
  action,
  buildDraft,
  disabled,
  onDone,
}) => {
  const mutation = usePluginAction(pluginId);
  const trackedJob = useTrackedPluginJob({ onDone });
  const inputs = action.inputs ?? [];
  const [values, setValues] = useState<Record<string, string>>({});

  const ready = inputs.every((input) => {
    const value = (values[input.key] ?? "").trim();
    if (value === "") {
      return !input.required;
    }
    return inputValid(input.pattern, value);
  });

  const run = () => {
    const params: Record<string, string> = {};
    inputs.forEach((input) => {
      const value = (values[input.key] ?? "").trim();
      if (value) {
        params[input.key] = value;
      }
    });
    const runAsync = Boolean(action.heavy || action.network);
    mutation.mutate(
      {
        actionId: action.id,
        payload: {
          ...buildDraft(),
          params,
          ...(runAsync ? { async: true } : {}),
        },
      },
      {
        onSuccess: (result) => {
          if (result?.queued && typeof result.job_id === "number") {
            trackedJob.track(result.job_id, action);
            notifications.show({
              title: `${action.label} Started`,
              message:
                result.message ||
                "Running in Jobs. Track live progress or stop it in the Jobs drawer.",
              color: "blue",
            });
            setValues({});
            return;
          }
          const size = formatBytes(result?.size_bytes);
          notifications.show({
            title: `${action.label} Finished`,
            message:
              result?.message ||
              `${result?.value ? `"${result.value}" is ready` : "Done"}${size ? ` (${size})` : ""}.`,
            color: "green",
          });
          setValues({});
          onDone(action, result ?? {});
        },
        onError: (error: unknown) => {
          notifications.show({
            title: `${action.label} Failed`,
            message: extractErrorMessage(
              error,
              `Could not run ${action.label}.`,
            ),
            color: "red",
          });
        },
      },
    );
  };

  const busy = mutation.isPending || trackedJob.active;
  const button = (
    <Button
      size={inputs.length > 0 ? "sm" : "xs"}
      variant="default"
      onClick={run}
      loading={busy}
      disabled={disabled || busy || !ready}
    >
      {action.label}
    </Button>
  );

  return (
    <Stack gap={4}>
      {inputs.length > 0 ? (
        <Group align="flex-end" gap="sm" wrap="nowrap">
          {inputs.map((input, idx) => (
            <TextInput
              key={input.key}
              style={{ flex: idx === 0 ? 2 : 1, minWidth: 0 }}
              label={input.label}
              placeholder={input.placeholder}
              required={input.required}
              value={values[input.key] ?? ""}
              onChange={(event) => {
                const next = event.currentTarget.value;
                setValues((prev) => ({ ...prev, [input.key]: next }));
              }}
            />
          ))}
          {button}
        </Group>
      ) : (
        <Group>{button}</Group>
      )}
      {trackedJob.active && (
        <Stack gap={4}>
          <Progress
            value={trackedJob.percent ?? 100}
            animated
            size="sm"
            aria-label={trackedJob.message}
          />
          <Message>{trackedJob.message}</Message>
        </Stack>
      )}
      {action.description && <Message>{action.description}</Message>}
    </Stack>
  );
};

import { FunctionComponent, useState } from "react";
import { Button, Divider, Group, Select, Stack, Text } from "@mantine/core";
import { showNotification } from "@mantine/notifications";
import { useSystemSettings } from "@/apis/hooks";
import { useEpisodeWhisperOverride } from "@/apis/hooks/episodes";
import { useSportsEventWhisperOverride } from "@/apis/hooks/sports";
import { useModals, withModal } from "@/modules/modals";
import { notification } from "@/modules/notification";
import {
  type SourceGroup,
  type SourceItem,
  useSourceWhisperOverride,
} from "@/pages/SourceDetail/api";

export type WhisperOverrideChoice = "inherit" | "allow" | "deny";

export function whisperOverrideToChoice(
  value: boolean | null | undefined,
): WhisperOverrideChoice {
  if (value === true) return "allow";
  if (value === false) return "deny";
  return "inherit";
}

export function choiceToWhisperOverride(
  choice: string | null | undefined,
): boolean | null {
  if (choice === "allow") return true;
  if (choice === "deny") return false;
  return null;
}

export function getInheritedWhisperRule(
  settings: Settings | undefined,
  mediaType: "movie" | "series" | "episode" | "sports",
  seriesOverride?: boolean | null,
): boolean {
  if (
    mediaType === "episode" &&
    seriesOverride !== null &&
    seriesOverride !== undefined
  ) {
    return Boolean(seriesOverride);
  }
  const globalFallback = Boolean(settings?.general?.use_whisper_fallback);
  if (mediaType === "series" || mediaType === "episode") {
    return (
      globalFallback && Boolean(settings?.general?.use_whisper_fallback_series)
    );
  }
  return globalFallback;
}

export function getEffectiveWhisperRule(
  itemOverride: boolean | null | undefined,
  inheritedEnabled: boolean,
  serverEffective?: boolean,
): boolean {
  if (itemOverride !== null && itemOverride !== undefined) {
    return Boolean(itemOverride);
  }
  if (serverEffective !== undefined) {
    return Boolean(serverEffective);
  }
  return inheritedEnabled;
}

interface WhisperOverrideSelectProps {
  value: WhisperOverrideChoice;
  onChange: (choice: WhisperOverrideChoice) => void;
  inheritedEnabled: boolean;
  effectiveEnabled: boolean;
  disabled?: boolean;
}

export const WhisperOverrideSelect: FunctionComponent<
  WhisperOverrideSelectProps
> = ({ value, onChange, inheritedEnabled, effectiveEnabled, disabled }) => {
  return (
    <Stack gap={4}>
      <Select
        label="WhisperAI Automatic Fallback"
        allowDeselect={false}
        disabled={disabled}
        value={value}
        onChange={(next) => {
          if (next === "inherit" || next === "allow" || next === "deny") {
            onChange(next);
          }
        }}
        data={[
          {
            value: "inherit",
            label: inheritedEnabled
              ? "Inherit (Enabled)"
              : "Inherit (Disabled)",
          },
          { value: "allow", label: "Always Allow" },
          { value: "deny", label: "Never Allow" },
        ]}
      />
      <Text size="xs" c="dimmed">
        Effective rule: {effectiveEnabled ? "Enabled" : "Disabled"}
      </Text>
    </Stack>
  );
};

export type WhisperOverrideTarget =
  | {
      kind: "episode";
      id: number;
      arrInstanceId?: number;
      title: string;
      whisperFallback?: boolean | null;
      effectiveWhisperFallback?: boolean;
      seriesWhisperFallback?: boolean | null;
    }
  | {
      kind: "sports";
      eventId: number;
      owner?: number;
      title: string;
      whisperFallback?: boolean | null;
      effectiveWhisperFallback?: boolean;
    }
  | {
      kind: "source_item";
      itemId: number;
      itemKind: SourceItem["kind"];
      title: string;
      whisperFallback?: boolean | null;
      effectiveWhisperFallback?: boolean;
      groupWhisperFallback?: boolean | null;
    }
  | {
      kind: "source_group";
      groupId: number;
      groupKind: SourceGroup["kind"];
      title: string;
      whisperFallback?: boolean | null;
      effectiveWhisperFallback?: boolean;
    };

interface Props {
  target: WhisperOverrideTarget;
  onComplete?: () => void;
}

function resolveTargetInheritedRule(
  settings: Settings | undefined,
  target: WhisperOverrideTarget,
): boolean {
  if (target.kind === "episode") {
    return getInheritedWhisperRule(
      settings,
      "episode",
      target.seriesWhisperFallback,
    );
  }
  if (target.kind === "sports") {
    return getInheritedWhisperRule(settings, "sports");
  }
  if (target.kind === "source_group") {
    return getInheritedWhisperRule(
      settings,
      target.groupKind === "show" ? "series" : "sports",
    );
  }
  if (target.itemKind === "sports_event") {
    if (
      target.groupWhisperFallback !== null &&
      target.groupWhisperFallback !== undefined
    ) {
      return Boolean(target.groupWhisperFallback);
    }
    return getInheritedWhisperRule(settings, "sports");
  }
  return getInheritedWhisperRule(
    settings,
    target.itemKind,
    target.groupWhisperFallback,
  );
}

const WhisperOverrideForm: FunctionComponent<Props> = ({
  target,
  onComplete,
}) => {
  const modals = useModals();
  const { data: settings } = useSystemSettings();
  const episodeMutation = useEpisodeWhisperOverride();
  const sportsMutation = useSportsEventWhisperOverride();
  const sourceMutation = useSourceWhisperOverride();

  const [choice, setChoice] = useState<WhisperOverrideChoice>(() =>
    whisperOverrideToChoice(target.whisperFallback),
  );

  const inheritedEnabled = resolveTargetInheritedRule(settings, target);
  const selectedOverride = choiceToWhisperOverride(choice);
  const effectiveEnabled = getEffectiveWhisperRule(
    selectedOverride,
    inheritedEnabled,
    selectedOverride === (target.whisperFallback ?? null)
      ? target.effectiveWhisperFallback
      : undefined,
  );

  let isPending = sourceMutation.isPending;
  if (target.kind === "episode") {
    isPending = episodeMutation.isPending;
  } else if (target.kind === "sports") {
    isPending = sportsMutation.isPending;
  }

  const handleSave = () => {
    const callbacks = {
      onSuccess: () => {
        showNotification(
          notification.info(
            "WhisperAI Rule Saved",
            `Updated automatic WhisperAI fallback rule for ${target.title}`,
          ),
        );
        onComplete?.();
        modals.closeSelf();
      },
      onError: () => {
        showNotification(
          notification.error(
            "Save Failed",
            "Could not update WhisperAI fallback rule",
          ),
        );
      },
    };

    if (target.kind === "episode") {
      episodeMutation.mutate(
        {
          id: target.id,
          whisperFallback: selectedOverride,
          arrInstanceId: target.arrInstanceId,
        },
        callbacks,
      );
    } else if (target.kind === "sports") {
      sportsMutation.mutate(
        {
          eventId: target.eventId,
          whisperFallback: selectedOverride,
          owner: target.owner,
        },
        callbacks,
      );
    } else if (target.kind === "source_item") {
      sourceMutation.mutate(
        {
          kind: "items",
          id: target.itemId,
          whisperFallback: selectedOverride,
          expectedKind: target.itemKind,
        },
        callbacks,
      );
    } else {
      sourceMutation.mutate(
        {
          kind: "groups",
          id: target.groupId,
          whisperFallback: selectedOverride,
          expectedKind: target.groupKind,
        },
        callbacks,
      );
    }
  };

  return (
    <Stack>
      <Text size="sm" c="dimmed">
        {target.title}
      </Text>
      <WhisperOverrideSelect
        value={choice}
        onChange={setChoice}
        inheritedEnabled={inheritedEnabled}
        effectiveEnabled={effectiveEnabled}
        disabled={isPending}
      />
      <Divider />
      <Group justify="right">
        <Button
          disabled={isPending}
          color="gray"
          variant="subtle"
          onClick={() => modals.closeSelf()}
        >
          Cancel
        </Button>
        <Button loading={isPending} onClick={handleSave}>
          Save
        </Button>
      </Group>
    </Stack>
  );
};

export const WhisperOverrideModal = withModal(
  WhisperOverrideForm,
  "whisper-override-modal",
  {
    title: "WhisperAI Rule",
    size: "md",
  },
);

export default WhisperOverrideForm;

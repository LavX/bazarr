import { FunctionComponent } from "react";
import { Badge, Group, Tooltip } from "@mantine/core";

export const GENERATED_SUBTITLE_PROVIDERS = new Set([
  "autotranslate",
  "whisperai",
]);

export function isUserOwnedSubtitleProvider(
  provider?: string | null,
  action?: number,
): boolean {
  if (action === 6) {
    return true;
  }
  const normalized = (provider ?? "").trim().toLowerCase();
  return normalized.length > 0 && GENERATED_SUBTITLE_PROVIDERS.has(normalized);
}

interface HistoryProviderProps {
  provider?: string | null;
  aiTranslated?: boolean;
  machineTranslated?: boolean;
  action?: number;
}

const HistoryProvider: FunctionComponent<HistoryProviderProps> = ({
  provider,
  aiTranslated,
  machineTranslated,
  action,
}) => {
  const userOwned = isUserOwnedSubtitleProvider(provider, action);
  const showMt = !userOwned && machineTranslated === true;
  const showAi = !userOwned && !showMt && aiTranslated === true;

  return (
    <Group gap={5} wrap="nowrap">
      <span>{provider}</span>
      {showMt && (
        <Tooltip label="Machine-translated by provider">
          <Badge
            size="xs"
            variant="light"
            color="orange"
            aria-label="Machine-translated by provider"
          >
            MT
          </Badge>
        </Tooltip>
      )}
      {showAi && (
        <Tooltip label="AI-translated by provider">
          <Badge
            size="xs"
            variant="light"
            color="violet"
            aria-label="AI-translated by provider"
          >
            AI
          </Badge>
        </Tooltip>
      )}
    </Group>
  );
};

export default HistoryProvider;

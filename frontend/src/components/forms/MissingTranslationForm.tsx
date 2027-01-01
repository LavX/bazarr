import { FunctionComponent, useEffect, useMemo, useState } from "react";
import { Alert, Button, Divider, Select, Stack, Text } from "@mantine/core";
import { showNotification } from "@mantine/notifications";
import {
  isShownSubtitleActionError,
  useSubtitleAction,
  useTranslationAvailability,
  useTranslationRefusal,
} from "@/apis/hooks";
import { usePluginInstallations } from "@/apis/hooks/plugins";
import {
  useTranslationRuntime,
  useTranslationState,
} from "@/apis/hooks/translation";
import { type PickFields } from "@/components/forms/TranslationPick";
import { useModals, withModal } from "@/modules/modals";
import { notification } from "@/modules/notification";
import {
  backendName,
  engineName,
  orderedEngines,
  pickableChoices,
} from "@/pages/Translation/model";
import { toPython } from "@/utilities";
import {
  embeddedTrackLabel,
  isBitmapCodec,
  isOcrCodec,
  subtitleCodecLabel,
} from "@/utilities/subtitles";

const AUTOMATIC = "automatic";

/**
 * What the translate-from-image-track option says about the file OCR writes.
 * Kept consistent with the server's HI/forced filename rules and subtitle folder setting.
 */
export const OCR_TRANSLATE_NOTE =
  "Reads the track with OCR first and saves the result as a subtitle file in your subtitle folder, named like downloaded subtitles, then translates it.";

export const SPORTS_OCR_NOTE =
  "Not available for sports events. Run OCR to text on this track first, then translate the file it writes.";

export const SOURCE_EMBEDDED_NOTE =
  "Source translation requires an indexed external subtitle file. Extract an embedded track to file first, or upload an external subtitle.";

export interface MissingTranslationFormProps {
  missingLanguage: Subtitle;
  translationSources: Subtitle[];
  mediaId: number;
  mediaType: "episode" | "movie" | "sports" | "source";
  arrInstanceId?: number;
}

interface SourceOption {
  value: string;
  label: string;
  disabled: boolean;
  source: Subtitle;
  isEmbedded: boolean;
  isOcr: boolean;
  ocrUnavailableOnSports: boolean;
  embeddedUnavailableOnSource: boolean;
}

interface EngineChoiceOption {
  value: string;
  engineId: number;
  name: string;
  isDefault: boolean;
  hasBackends: boolean;
  backends: {
    value: string;
    connectionId: number;
    label: string;
  }[];
}

function fileBasename(path: string | null | undefined): string {
  if (!path) return "";
  const normalized = path.replaceAll("\\", "/");
  const idx = normalized.lastIndexOf("/");
  return idx >= 0 ? normalized.slice(idx + 1) : normalized;
}

function buildSourceOptions(
  sources: Subtitle[],
  mediaType: "episode" | "movie" | "sports" | "source",
): SourceOption[] {
  const entries = sources.map((source, index) => {
    const isEmbedded = !source.path;
    const isImage = isEmbedded && isBitmapCodec(source.codec);
    const isOcr = isEmbedded && isOcrCodec(source.codec);
    const isUnreadable = isImage && !isOcr;
    const ocrUnavailableOnSports = isOcr && mediaType === "sports";
    const embeddedUnavailableOnSource = isEmbedded && mediaType === "source";
    const flags = [source.hi && "HI", source.forced && "forced"]
      .filter(Boolean)
      .join(", ");
    const lang = source.name || source.code2;
    const codecLabel = subtitleCodecLabel(source.codec);

    let baseLabel: string;
    if (embeddedUnavailableOnSource) {
      const codecPart = codecLabel ? `embedded ${codecLabel}` : "embedded";
      baseLabel = `${lang} (${codecPart}, extract to file first)`;
    } else if (isUnreadable) {
      baseLabel = `${lang} (embedded ${codecLabel}, no text)`;
    } else if (isOcr) {
      baseLabel = `${lang} (embedded ${codecLabel}, read with OCR${flags ? `, ${flags}` : ""})`;
    } else if (isEmbedded) {
      const details = [
        codecLabel ? `embedded ${codecLabel}` : "embedded",
        flags,
      ]
        .filter(Boolean)
        .join(", ");
      baseLabel = `${lang} (${details})`;
    } else {
      baseLabel = flags ? `${lang} (${flags})` : lang;
    }

    return {
      value: String(index),
      baseLabel,
      disabled:
        isUnreadable || ocrUnavailableOnSports || embeddedUnavailableOnSource,
      source,
      isEmbedded,
      isOcr,
      ocrUnavailableOnSports,
      embeddedUnavailableOnSource,
    };
  });

  // Disambiguate colliding file labels with filename first, then numeric suffix.
  const baseCounts = new Map<string, number>();
  for (const item of entries) {
    baseCounts.set(item.baseLabel, (baseCounts.get(item.baseLabel) ?? 0) + 1);
  }
  const withFiles = entries.map((item) => {
    if (
      !item.isEmbedded &&
      (baseCounts.get(item.baseLabel) ?? 0) > 1 &&
      item.source.path
    ) {
      return `${item.baseLabel} (${fileBasename(item.source.path)})`;
    }
    return item.baseLabel;
  });

  const finalCounts = new Map<string, number>();
  for (const label of withFiles) {
    finalCounts.set(label, (finalCounts.get(label) ?? 0) + 1);
  }
  const seen = new Map<string, number>();
  return entries.map((item, idx) => {
    const label = withFiles[idx];
    let uniqueLabel = label;
    if ((finalCounts.get(label) ?? 0) > 1) {
      const n = (seen.get(label) ?? 0) + 1;
      seen.set(label, n);
      uniqueLabel = `${label} (#${n})`;
    }
    return {
      value: item.value,
      label: uniqueLabel,
      disabled: item.disabled,
      source: item.source,
      isEmbedded: item.isEmbedded,
      isOcr: item.isOcr,
      ocrUnavailableOnSports: item.ocrUnavailableOnSports,
      embeddedUnavailableOnSource: item.embeddedUnavailableOnSource,
    };
  });
}

const MissingTranslationForm: FunctionComponent<
  MissingTranslationFormProps
> = ({
  missingLanguage,
  translationSources,
  mediaId,
  mediaType,
  arrInstanceId,
}) => {
  const modals = useModals();
  const { mutateAsync, isPending } = useSubtitleAction();
  const translation = useTranslationAvailability();
  const showTranslationRefusal = useTranslationRefusal();

  const runtime = useTranslationRuntime();
  const { data: translationState } = useTranslationState(runtime);
  const { data: installations } = usePluginInstallations(undefined, runtime);

  const sourceOptions = useMemo(
    () => buildSourceOptions(translationSources, mediaType),
    [translationSources, mediaType],
  );

  const defaultSourceValue = useMemo(() => {
    const firstText = sourceOptions.find((o) => !o.disabled && !o.isOcr);
    if (firstText) return firstText.value;
    return sourceOptions.find((o) => !o.disabled)?.value ?? null;
  }, [sourceOptions]);

  const [selectedSourceKey, setSelectedSourceKey] = useState<string | null>(
    defaultSourceValue,
  );

  const activeSourceOption =
    sourceOptions.find((o) => o.value === selectedSourceKey && !o.disabled) ??
    sourceOptions.find((o) => o.value === defaultSourceValue && !o.disabled) ??
    null;

  const engineOptions = useMemo<EngineChoiceOption[]>(() => {
    if (!runtime || !translationState) return [];
    const installed =
      installations &&
      new Set(
        installations
          .filter((item) => item.active_version && item.state !== "removed")
          .map((item) => item.provider_id),
      );
    const validChoices = pickableChoices(translationState, installed);
    const validConnectionIds = new Set<number>();
    const validEngineIds = new Set<number>();
    for (const c of validChoices) {
      if (c.connectionId !== undefined) validConnectionIds.add(c.connectionId);
      if (c.engineId !== undefined) validEngineIds.add(c.engineId);
    }

    const result: EngineChoiceOption[] = [];
    for (const eng of orderedEngines(translationState.instances)) {
      const backends = eng.connections
        .filter((item) => validConnectionIds.has(item.id))
        .map((item) => ({
          value: `connection:${item.id}`,
          connectionId: item.id,
          label: backendName(eng, item),
        }));
      if (backends.length > 0) {
        result.push({
          value: `engine:${eng.id}`,
          engineId: eng.id,
          name: engineName(eng),
          isDefault: translationState.engine === eng.id,
          hasBackends: true,
          backends,
        });
      } else if (validEngineIds.has(eng.id)) {
        result.push({
          value: `engine:${eng.id}`,
          engineId: eng.id,
          name: engineName(eng),
          isDefault: translationState.engine === eng.id,
          hasBackends: false,
          backends: [],
        });
      }
    }
    return result;
  }, [runtime, translationState, installations]);

  const defaultEngineOption =
    engineOptions.find((item) => item.isDefault) ?? null;

  const engineSelectData = useMemo(() => {
    const items = engineOptions.map((item) => ({
      value: item.value,
      label: item.isDefault ? `${item.name} (default)` : item.name,
    }));
    if (defaultEngineOption) {
      return items;
    }
    return [{ value: AUTOMATIC, label: "Automatic (default)" }, ...items];
  }, [engineOptions, defaultEngineOption]);

  const [pickedEngineKey, setPickedEngineKey] = useState<string | null>(null);
  const [pickedBackendKey, setPickedBackendKey] = useState<string | null>(null);

  // Forget a removed engine or backend pick instead of re-applying it if re-added.
  const engineKeyValid =
    pickedEngineKey === null ||
    engineSelectData.some((item) => item.value === pickedEngineKey);
  useEffect(() => {
    if (!engineKeyValid) {
      setPickedEngineKey(null);
      setPickedBackendKey(null);
    }
  }, [engineKeyValid]);

  const effectiveEngineValue = engineKeyValid
    ? (pickedEngineKey ??
      (defaultEngineOption ? defaultEngineOption.value : AUTOMATIC))
    : defaultEngineOption
      ? defaultEngineOption.value
      : AUTOMATIC;

  const selectedEngineOption =
    engineOptions.find((item) => item.value === effectiveEngineValue) ?? null;

  const backendSelectData = useMemo(() => {
    if (!selectedEngineOption || !selectedEngineOption.hasBackends) {
      return [];
    }
    const items = selectedEngineOption.backends.map((item) => ({
      value: item.value,
      label: item.label,
    }));
    if (selectedEngineOption.isDefault) {
      return [
        { value: AUTOMATIC, label: "Automatic (fallback order)" },
        ...items,
      ];
    }
    return items;
  }, [selectedEngineOption]);

  const backendKeyValid =
    pickedBackendKey === null ||
    backendSelectData.some((item) => item.value === pickedBackendKey);
  useEffect(() => {
    if (!backendKeyValid) {
      setPickedBackendKey(null);
    }
  }, [backendKeyValid]);

  const defaultBackendValue = selectedEngineOption?.hasBackends
    ? selectedEngineOption.isDefault
      ? AUTOMATIC
      : (selectedEngineOption.backends[0]?.value ?? null)
    : null;

  const effectiveBackendValue = backendKeyValid
    ? (pickedBackendKey ?? defaultBackendValue)
    : defaultBackendValue;

  const { pickFields, pickLabel } = useMemo<{
    pickFields: PickFields;
    pickLabel: string | null;
  }>(() => {
    const none: PickFields = {};
    if (!runtime || !selectedEngineOption) {
      return { pickFields: none, pickLabel: null };
    }
    if (selectedEngineOption.hasBackends) {
      if (effectiveBackendValue && effectiveBackendValue !== AUTOMATIC) {
        const chosen = selectedEngineOption.backends.find(
          (item) => item.value === effectiveBackendValue,
        );
        if (chosen) {
          return {
            // eslint-disable-next-line camelcase
            pickFields: { connection_id: chosen.connectionId },
            pickLabel: chosen.label,
          };
        }
      }
      return { pickFields: none, pickLabel: null };
    }
    if (!selectedEngineOption.isDefault) {
      return {
        // eslint-disable-next-line camelcase
        pickFields: { engine_id: selectedEngineOption.engineId },
        pickLabel: selectedEngineOption.name,
      };
    }
    return { pickFields: none, pickLabel: null };
  }, [runtime, selectedEngineOption, effectiveBackendValue]);

  const targetLabel = embeddedTrackLabel(missingLanguage);
  const allSourcesDisabled = activeSourceOption === null;
  const hasSportsOcrSource = sourceOptions.some(
    (item) => item.ocrUnavailableOnSports,
  );
  const hasSourceEmbedded = sourceOptions.some(
    (item) => item.embeddedUnavailableOnSource,
  );

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!activeSourceOption) return;
    const { source, isEmbedded } = activeSourceOption;
    try {
      await mutateAsync({
        action: "translate",
        form: {
          id: mediaId,
          type: mediaType,
          language: missingLanguage.code2,
          // Empty string tells backend to extract the embedded track
          path: source.path ?? "",
          forced: toPython(missingLanguage.forced),
          hi: toPython(missingLanguage.hi),
          // eslint-disable-next-line camelcase
          from_language:
            isEmbedded || mediaType === "source" ? source.code2 : undefined,
          // eslint-disable-next-line camelcase
          from_hi: isEmbedded ? toPython(source.hi) : undefined,
          // eslint-disable-next-line camelcase
          from_forced: isEmbedded ? toPython(source.forced) : undefined,
          codec: isEmbedded ? (source.codec ?? undefined) : undefined,
          // eslint-disable-next-line camelcase
          stream_index:
            isEmbedded && source.stream_index != null
              ? source.stream_index
              : undefined,
          // eslint-disable-next-line camelcase
          arr_instance_id: mediaType === "source" ? undefined : arrInstanceId,
          ...pickFields,
        },
      });
      showNotification(
        notification.info(
          "Translation started",
          `Translating to ${targetLabel}`,
        ),
      );
      modals.closeSelf();
    } catch (error) {
      if (isShownSubtitleActionError(error)) return;
      if (!showTranslationRefusal(error)) {
        showNotification(
          notification.error(
            "Translation failed",
            "An error occurred while translating subtitles",
          ),
        );
      }
    }
  };

  return (
    <form onSubmit={handleSubmit}>
      <Stack pos="relative" gap="sm">
        <Select
          label="Source subtitle"
          data={sourceOptions.map((item) => ({
            value: item.value,
            label: item.label,
            disabled: item.disabled,
          }))}
          value={activeSourceOption?.value ?? null}
          allowDeselect={false}
          disabled={isPending}
          onChange={(next) => {
            if (next !== null) setSelectedSourceKey(next);
          }}
        />

        {allSourcesDisabled && (
          <Alert color="yellow">
            <Text size="sm">
              {hasSportsOcrSource
                ? SPORTS_OCR_NOTE
                : hasSourceEmbedded
                  ? SOURCE_EMBEDDED_NOTE
                  : "No readable text or OCR-supported subtitle tracks are available for translation."}
            </Text>
          </Alert>
        )}

        {activeSourceOption?.isOcr && (
          <Alert>
            <Text size="sm">{OCR_TRANSLATE_NOTE}</Text>
          </Alert>
        )}

        {runtime && engineOptions.length > 0 && (
          <Select
            label="Engine"
            data={engineSelectData}
            value={effectiveEngineValue}
            allowDeselect={false}
            disabled={isPending}
            onChange={(next) => {
              setPickedEngineKey(next);
              setPickedBackendKey(null);
            }}
          />
        )}

        {runtime && selectedEngineOption?.hasBackends && (
          <Select
            label="Back end"
            data={backendSelectData}
            value={effectiveBackendValue}
            allowDeselect={false}
            disabled={isPending}
            onChange={(next) => setPickedBackendKey(next)}
          />
        )}

        {pickLabel !== null ? (
          <Alert>{pickLabel} will be used for this translation alone.</Alert>
        ) : translation.available ? (
          <Alert>
            {runtime
              ? "The engine selected on the Translation page will be used."
              : "The translator configured in settings will be used."}
          </Alert>
        ) : (
          <Alert color="red">{translation.reason}</Alert>
        )}

        <Divider />
        <Button
          type="submit"
          loading={isPending}
          disabled={
            allSourcesDisabled || (!translation.available && pickLabel === null)
          }
        >
          Start
        </Button>
      </Stack>
    </form>
  );
};

export const MissingTranslationModal = withModal(
  MissingTranslationForm,
  "missing-translation-tool",
  {
    title: "Translate Subtitle",
  },
);

export default MissingTranslationForm;

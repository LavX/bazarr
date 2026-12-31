import { FunctionComponent } from "react";
import {
  Alert,
  Badge,
  Button,
  Divider,
  Group,
  Stack,
  Text,
} from "@mantine/core";
import { useForm } from "@mantine/form";
import { notifications } from "@mantine/notifications";
import { isObject } from "lodash";
import {
  useBatchAction,
  useTranslationAvailability,
  useTranslationRefusal,
} from "@/apis/hooks";
import { BatchItem } from "@/apis/raw/subtitles";
import TranslationPick, {
  useManualPick,
} from "@/components/forms/TranslationPick";
import { Selector } from "@/components/inputs";
import { useModals, withModal } from "@/modules/modals";
import { useSelectorOptions } from "@/utilities";
import FormUtils from "@/utilities/form";
import { useEnabledLanguages } from "@/utilities/languages";

export interface WantedEpisodeItem {
  type: "episode";
  sonarrSeriesId: number;
  sonarrEpisodeId: number;
  arrInstanceId?: number;
  seriesTitle: string;
  episodeTitle: string;
}

export interface WantedMovieItem {
  type: "movie";
  radarrId: number;
  arrInstanceId?: number;
  title: string;
}

export interface WantedSeriesItem {
  type: "series";
  sonarrSeriesId: number;
  arrInstanceId?: number;
  title: string;
}

export interface WantedSportsEventItem {
  type: "sports";
  sportsEventId: number;
  arrInstanceId?: number;
  title: string;
}

export interface WantedSportsLeagueItem {
  type: "sportsLeague";
  sportsLeagueId: number;
  arrInstanceId?: number;
  title: string;
}

export type WantedItem =
  | WantedEpisodeItem
  | WantedMovieItem
  | WantedSeriesItem
  | WantedSportsEventItem
  | WantedSportsLeagueItem;

interface Props {
  items: WantedItem[];
  onComplete?: () => void;
}

const MassTranslateForm: FunctionComponent<Props> = ({ items, onComplete }) => {
  const { mutateAsync, isPending } = useBatchAction();
  const modals = useModals();
  const translation = useTranslationAvailability();
  // The availability above is a cached status, so the gate can have closed
  // since it was read: a 409 is where the server's reason gets a say.
  const showTranslationRefusal = useTranslationRefusal();
  const pick = useManualPick();

  const { data: languages } = useEnabledLanguages();

  const form = useForm({
    initialValues: {
      sourceLanguage: null as Language.Info | null,
      targetLanguage: null as Language.Info | null,
    },
    validate: {
      sourceLanguage: FormUtils.validation(
        isObject,
        "Please select a source language",
      ),
      targetLanguage: (
        value: Language.Info | null,
        values: { sourceLanguage: Language.Info | null },
      ) => {
        if (!isObject(value)) return "Please select a target language";
        if (
          value &&
          values.sourceLanguage &&
          value.code2 === values.sourceLanguage.code2
        )
          return "Target language must be different from source";
        return null;
      },
    },
  });

  const sourceOptions = useSelectorOptions(
    languages,
    (v) => v.name,
    (v) => v.code2,
  );

  const targetOptions = useSelectorOptions(
    languages,
    (v) => v.name,
    (v) => v.code2,
  );

  const handleSubmit = async (values: {
    sourceLanguage: Language.Info | null;
    targetLanguage: Language.Info | null;
  }) => {
    if (!values.sourceLanguage || !values.targetLanguage) return;

    if (items.length >= 100) {
      const confirmed = window.confirm(
        `This will translate subtitles for ${items.length} items. This may take a while. Continue?`,
      );
      if (!confirmed) return;
    }

    const batchItems: BatchItem[] = items.map((item) => {
      if (item.type === "episode") {
        return {
          type: "episode" as const,
          sonarrSeriesId: item.sonarrSeriesId,
          sonarrEpisodeId: item.sonarrEpisodeId,
          arr_instance_id: item.arrInstanceId,
        };
      } else if (item.type === "series") {
        return {
          type: "series" as const,
          sonarrSeriesId: item.sonarrSeriesId,
          arr_instance_id: item.arrInstanceId,
        };
      } else if (item.type === "sports") {
        return {
          type: "sports" as const,
          sportsEventId: item.sportsEventId,
          arr_instance_id: item.arrInstanceId,
        };
      } else if (item.type === "sportsLeague") {
        return {
          type: "sportsLeague" as const,
          sportsLeagueId: item.sportsLeagueId,
          arr_instance_id: item.arrInstanceId,
        };
      } else {
        return {
          type: "movie" as const,
          radarrId: item.radarrId,
          arr_instance_id: item.arrInstanceId,
        };
      }
    });

    try {
      const result = await mutateAsync({
        items: batchItems,
        action: "translate",
        options: {
          fromLang: values.sourceLanguage!.code2,
          toLang: values.targetLanguage!.code2,
          ...(pick.connectionId !== null && {
            connectionId: pick.connectionId,
          }),
          ...("engine_id" in pick.fields && {
            engineId: pick.fields.engine_id,
          }),
        },
      });

      notifications.show({
        title: "Translation Queued",
        message: `Queued: ${result.queued}, Skipped: ${result.skipped}${result.errors.length > 0 ? `, Errors: ${result.errors.length}` : ""}`,
        color: result.errors.length > 0 ? "yellow" : "green",
      });

      onComplete?.();
      modals.closeSelf();
    } catch (error) {
      // A stale status can leave the action enabled while the gate is
      // closed: a 409 shows the server's own reason, and the raw transport
      // error stays for every other failure.
      if (!showTranslationRefusal(error)) {
        notifications.show({
          title: "Translation Failed",
          message: String(error),
          color: "red",
        });
      }
    }
  };

  return (
    <form onSubmit={form.onSubmit(handleSubmit)}>
      <Stack>
        {pick.picked ? (
          <Alert>
            <Text size="sm">
              {pick.label} will be used to translate{" "}
              <strong>{items.length}</strong> item(s), with no other back end to
              fall back on.
            </Text>
          </Alert>
        ) : translation.available ? (
          <Alert>
            <Text size="sm">
              The engine selected on the Translation page will be used to
              translate <strong>{items.length}</strong> item(s).
            </Text>
          </Alert>
        ) : (
          <Alert color="red">{translation.reason}</Alert>
        )}

        {items.length > 0 && items.length <= 5 && (
          <Stack gap="xs">
            <Text size="sm" fw={500}>
              Selected items:
            </Text>
            <Group gap="xs">
              {items.map((item, idx) => (
                <Badge key={idx} variant="light" size="sm">
                  {item.type === "episode"
                    ? `${item.seriesTitle} - ${item.episodeTitle}`
                    : item.title}
                </Badge>
              ))}
            </Group>
          </Stack>
        )}

        {items.length > 5 && (
          <Text size="sm" c="var(--bz-text-tertiary)">
            {items.length} items selected for translation
          </Text>
        )}

        <TranslationPick pick={pick} disabled={isPending} />

        <Selector
          label="Source Language"
          placeholder="Select source language (e.g., English)"
          {...sourceOptions}
          {...form.getInputProps("sourceLanguage")}
        />

        <Selector
          label="Target Language"
          placeholder="Select target language"
          {...targetOptions}
          {...form.getInputProps("targetLanguage")}
        />

        <Divider />

        <Alert variant="light" color="blue">
          <Text size="xs">
            Each item needs a subtitle in the source language, either a file or
            a text track inside the video. Items with neither are skipped.
          </Text>
        </Alert>

        <Group justify="space-between">
          <Button variant="default" onClick={() => modals.closeSelf()}>
            Cancel
          </Button>
          <Button
            type="submit"
            loading={isPending}
            disabled={
              items.length === 0 ||
              (!translation.available && pick.picked === null)
            }
          >
            Translate {items.length} Item(s)
          </Button>
        </Group>
      </Stack>
    </form>
  );
};

export const MassTranslateModal = withModal(
  MassTranslateForm,
  "mass-translate",
  {
    title: "Mass Translate Subtitles",
    size: "md",
  },
);

export default MassTranslateForm;

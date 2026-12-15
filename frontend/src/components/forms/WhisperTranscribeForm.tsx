import { FunctionComponent, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Checkbox,
  Divider,
  Group,
  Select,
  Stack,
  Text,
} from "@mantine/core";
import { showNotification } from "@mantine/notifications";
import { isAxiosError } from "axios";
import { useEpisodeWhisperTranscribe } from "@/apis/hooks/episodes";
import { useMovieWhisperTranscribe } from "@/apis/hooks/movies";
import { useSportsEventWhisperTranscribe } from "@/apis/hooks/sports";
import { useModals, withModal } from "@/modules/modals";
import { notification } from "@/modules/notification";
import { useSourceWhisperTranscribe } from "@/pages/SourceDetail/api";
import {
  useEnabledLanguages,
  useLanguageProfileBy,
  useProfileItemsToLanguages,
} from "@/utilities/languages";

export type WhisperTranscribeTarget =
  | {
      kind: "episode";
      seriesId: number;
      episodeId: number;
      arrInstanceId?: number;
      title: string;
      profileId?: number | null;
    }
  | {
      kind: "movie";
      radarrId: number;
      arrInstanceId?: number;
      title: string;
      profileId?: number | null;
    }
  | {
      kind: "sports";
      eventId: number;
      arrInstanceId: number;
      title: string;
      profileId?: number | null;
    }
  | {
      kind: "source";
      itemId: number;
      title: string;
      profileId?: number | null;
    };

interface Props {
  target: WhisperTranscribeTarget;
  defaultLanguage?: string;
}

function extractErrorMessage(error: unknown): string {
  if (isAxiosError(error)) {
    const data = error.response?.data as
      | { message?: string; error?: string }
      | string
      | undefined;
    if (typeof data === "string" && data.trim().length > 0) {
      return data;
    }
    if (data && typeof data === "object") {
      if (data.message) return data.message;
      if (data.error) return data.error;
    }
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return "Could not queue WhisperAI transcription.";
}

function isTargetMutationPending(
  kind: WhisperTranscribeTarget["kind"],
  pending: Record<WhisperTranscribeTarget["kind"], boolean>,
): boolean {
  return pending[kind];
}

const WhisperTranscribeForm: FunctionComponent<Props> = ({
  target,
  defaultLanguage,
}) => {
  const modals = useModals();
  const profile = useLanguageProfileBy(target.profileId ?? null);
  const profileLanguages = useProfileItemsToLanguages(profile);
  const { data: enabledLanguages } = useEnabledLanguages();

  const languageOptions = useMemo(() => {
    const seen = new Set<string>();
    const options: { value: string; label: string }[] = [];

    for (const item of profileLanguages) {
      if (!item.code2 || seen.has(item.code2)) continue;
      seen.add(item.code2);
      options.push({
        value: item.code2,
        label: item.name ? `${item.name} (${item.code2})` : item.code2,
      });
    }

    for (const lang of enabledLanguages) {
      if (!lang.code2 || seen.has(lang.code2)) continue;
      seen.add(lang.code2);
      options.push({
        value: lang.code2,
        label: lang.name ? `${lang.name} (${lang.code2})` : lang.code2,
      });
    }

    if (options.length === 0) {
      options.push({ value: "en", label: "English (en)" });
    }

    return options;
  }, [profileLanguages, enabledLanguages]);

  const initialLanguage =
    (defaultLanguage &&
    languageOptions.some((opt) => opt.value === defaultLanguage)
      ? defaultLanguage
      : languageOptions[0]?.value) ?? "en";

  const [language, setLanguage] = useState<string>(initialLanguage);
  const [translate, setTranslate] = useState<boolean>(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  useEffect(() => {
    if (!languageOptions.some((opt) => opt.value === language)) {
      setLanguage(initialLanguage);
    }
  }, [languageOptions, language, initialLanguage]);

  const episodeMutation = useEpisodeWhisperTranscribe();
  const movieMutation = useMovieWhisperTranscribe();
  const sportsMutation = useSportsEventWhisperTranscribe();
  const sourceMutation = useSourceWhisperTranscribe();

  const isPending = isTargetMutationPending(target.kind, {
    episode: episodeMutation.isPending,
    movie: movieMutation.isPending,
    sports: sportsMutation.isPending,
    source: sourceMutation.isPending,
  });

  const handleSubmit = async () => {
    setErrorMessage(null);
    const form: FormType.WhisperTranscribe = {
      language,
      hi: false,
      forced: false,
      translate,
    };

    try {
      if (target.kind === "episode") {
        await episodeMutation.mutateAsync({
          seriesId: target.seriesId,
          episodeId: target.episodeId,
          arrInstanceId: target.arrInstanceId,
          form,
        });
      } else if (target.kind === "movie") {
        await movieMutation.mutateAsync({
          radarrId: target.radarrId,
          arrInstanceId: target.arrInstanceId,
          form,
        });
      } else if (target.kind === "sports") {
        await sportsMutation.mutateAsync({
          event: {
            id: target.eventId,
            // eslint-disable-next-line camelcase
            arr_instance_id: target.arrInstanceId,
          },
          form,
        });
      } else {
        await sourceMutation.mutateAsync({
          itemId: target.itemId,
          form,
        });
      }

      showNotification(
        notification.info(
          "WhisperAI Transcription Queued",
          `Queued on-demand transcription for ${target.title}`,
        ),
      );
      modals.closeSelf();
    } catch (error) {
      setErrorMessage(extractErrorMessage(error));
    }
  };

  return (
    <Stack>
      <Text size="sm" c="dimmed">
        {target.title}
      </Text>
      {errorMessage && (
        <Alert color="red" title="WhisperAI Unavailable">
          {errorMessage}
        </Alert>
      )}
      <Select
        label="Target Language"
        allowDeselect={false}
        searchable
        disabled={isPending}
        value={language}
        onChange={(next) => {
          if (next) setLanguage(next);
        }}
        data={languageOptions}
      />
      <Checkbox
        label="Translate to other profile languages after transcription"
        disabled={isPending}
        checked={translate}
        onChange={(event) => setTranslate(event.currentTarget.checked)}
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
        <Button loading={isPending} onClick={() => void handleSubmit()}>
          Transcribe with WhisperAI
        </Button>
      </Group>
    </Stack>
  );
};

export const WhisperTranscribeModal = withModal(
  WhisperTranscribeForm,
  "whisper-transcribe-modal",
  {
    title: "Transcribe with WhisperAI",
    size: "md",
  },
);

export default WhisperTranscribeForm;

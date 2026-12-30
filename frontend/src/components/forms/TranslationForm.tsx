import { FunctionComponent } from "react";
import { Alert, Button, Divider, LoadingOverlay, Stack } from "@mantine/core";
import { useForm } from "@mantine/form";
import { showNotification } from "@mantine/notifications";
import { isObject } from "lodash";
import {
  isShownSubtitleActionError,
  useSubtitleAction,
  useTranslationAvailability,
  useTranslationRefusal,
} from "@/apis/hooks";
import TranslationPick, {
  useManualPick,
} from "@/components/forms/TranslationPick";
import { Selector } from "@/components/inputs";
import { useModals, withModal } from "@/modules/modals";
import { notification } from "@/modules/notification";
import { useSelectorOptions } from "@/utilities";
import FormUtils from "@/utilities/form";
import { useEnabledLanguages } from "@/utilities/languages";

interface Props {
  selections: FormType.ModifySubtitle[];
  onSubmit?: VoidFunction;
}

const TranslationForm: FunctionComponent<Props> = ({
  selections,
  onSubmit,
}) => {
  const { mutateAsync, isPending } = useSubtitleAction();
  const modals = useModals();
  const translation = useTranslationAvailability();
  // The availability above is a cached status, so the gate can have closed
  // since it was read: a 409 is where the server's reason gets a say.
  const showTranslationRefusal = useTranslationRefusal();
  const pick = useManualPick();

  const { data: languages } = useEnabledLanguages();

  const form = useForm({
    initialValues: {
      language: null as Language.Info | null,
    },
    validate: {
      language: FormUtils.validation(isObject, "Please select a language"),
    },
  });

  const options = useSelectorOptions(
    languages,
    (v) => v.name,
    (v) => v.code2,
  );

  return (
    <form
      onSubmit={form.onSubmit(async ({ language }) => {
        if (language) {
          try {
            await Promise.all(
              selections.map((s) =>
                mutateAsync({
                  action: "translate",
                  form: {
                    ...s,
                    language: language.code2,
                    // eslint-disable-next-line camelcase
                    arr_instance_id: s.arr_instance_id,
                    ...pick.fields,
                  },
                }),
              ),
            );
            showNotification(
              notification.info(
                "Translation started",
                `${selections.length} subtitle(s) submitted for translation`,
              ),
            );
            onSubmit?.();
            modals.closeSelf();
          } catch (error) {
            if (isShownSubtitleActionError(error)) return;
            // A stale status can leave the action enabled while the gate is
            // closed: a 409 shows the server's own reason, and the generic
            // sentence stays for every other failure.
            if (!showTranslationRefusal(error)) {
              showNotification(
                notification.error(
                  "Translation failed",
                  "An error occurred while translating subtitles",
                ),
              );
            }
          }
        }
      })}
    >
      <Stack pos="relative">
        <LoadingOverlay visible={isPending} />
        {pick.picked ? (
          <Alert>{pick.label} will be used for this translation alone.</Alert>
        ) : translation.available ? (
          <Alert>
            <div>The engine selected on the Translation page will be used.</div>
          </Alert>
        ) : (
          <Alert color="red">{translation.reason}</Alert>
        )}
        <TranslationPick pick={pick} disabled={isPending} />
        <Selector {...options} {...form.getInputProps("language")}></Selector>
        <Divider></Divider>
        <Button
          type="submit"
          loading={isPending}
          disabled={!translation.available && pick.picked === null}
        >
          Start
        </Button>
      </Stack>
    </form>
  );
};

export const TranslationModal = withModal(TranslationForm, "translation-tool", {
  title: "Translate Subtitle(s)",
});

export default TranslationForm;

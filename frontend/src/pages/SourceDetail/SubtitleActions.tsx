import { type ReactElement, useState } from "react";
import { Alert, Menu, Stack, Text } from "@mantine/core";
import { showNotification } from "@mantine/notifications";
import {
  faEllipsis,
  faFileExcel,
  faLayerGroup,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { isAxiosError } from "axios";
import { useEmbeddedTrackVisibility, usePermissions } from "@/apis/hooks";
import queryClient from "@/apis/queries";
import { expireSourceSubtitleDocument } from "@/apis/queries/sourceSubtitleDocument";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import { Action, Toolbox } from "@/components";
import { CombineModal } from "@/components/forms/CombineForm";
import { WhisperTranscribeModal } from "@/components/forms/WhisperTranscribeForm";
import SubtitleToolsMenu from "@/components/SubtitleToolsMenu";
import { useModals } from "@/modules/modals";
import { notification } from "@/modules/notification";
import { subtitleEditorUrl } from "@/pages/SubtitleEditor/editorScope";
import { toPython } from "@/utilities";
import { basename, saveBlobAs } from "@/utilities/files";
import {
  buildSubtitleLanguageKey,
  canSynchronizeSubtitle,
  combineRequestForSubtitle,
  embeddedTrackLabel,
  embeddedTracksSharingKey,
  isCombinedOutputSubtitle,
  isSyncOutputSubtitle,
} from "@/utilities/subtitles";
import {
  sourceDetailApi,
  sourceError,
  SourceItem,
  sourceItemHasFile,
  useSourceOwnerAvailable,
  useSourceSearch,
  useSourceWrite,
} from "./api";
import { SourceManualSearchModal, SourceUploadModal } from "./forms";
import {
  sourceHistoryApi,
  sourceReleaseForSubtitle,
  useSourceHistory,
  useSourceReleaseExclusion,
} from "./History";

export type OpenSourceEditor = (path: string) => void;

async function requireCurrentSubtitle(
  item: SourceItem,
  subtitle: Subtitle,
  readByLanguage?: boolean,
) {
  const current = await sourceDetailApi.requireCurrentItem(item, subtitle);
  if (
    readByLanguage &&
    current.subtitles.some(
      (row) =>
        row.path &&
        row.path !== subtitle.path &&
        buildSubtitleLanguageKey(row) === buildSubtitleLanguageKey(subtitle),
    )
  ) {
    throw new Error("More than one file is listed for this subtitle language.");
  }
}

export function sourceSubtitleSelection(
  item: SourceItem,
  subtitle: Subtitle,
): FormType.ModifySubtitle {
  return {
    type: "source",
    id: item.id,
    path: subtitle.path ?? "",
    language: subtitle.code2,
    hi: toPython(subtitle.hi),
    forced: toPython(subtitle.forced),
    sourceLanguage: buildSubtitleLanguageKey(subtitle),
    validateSource: (readByLanguage) =>
      requireCurrentSubtitle(item, subtitle, readByLanguage),
  };
}

export function canSynchronizeSourceSubtitle(subtitle: Subtitle) {
  return !subtitle.forced && canSynchronizeSubtitle(subtitle);
}

function combineInputs(item: SourceItem) {
  return item.subtitles.flatMap((row) =>
    row.path?.toLowerCase().endsWith(".srt") &&
    !isSyncOutputSubtitle(row) &&
    !isCombinedOutputSubtitle(row)
      ? [{ path: row.path, language: buildSubtitleLanguageKey(row) }]
      : [],
  );
}

function combineScope(
  item: SourceItem,
  output?: Subtitle,
  rebuildRequest?: NonNullable<ReturnType<typeof combineRequestForSubtitle>>,
) {
  return {
    kind: "source" as const,
    itemId: item.id,
    validate: async (body: Api.CombineRequest) => {
      const current = await sourceDetailApi.requireCurrentItem(item, output);
      const available =
        rebuildRequest && output
          ? compatibleRebuildInputs(current, output, rebuildRequest.languages)
          : combineInputs(current);
      if (
        (rebuildRequest &&
          (body.format !== rebuildRequest.format ||
            body.languages?.length !== rebuildRequest.languages.length ||
            body.languages.some(
              (language, index) => language !== rebuildRequest.languages[index],
            ))) ||
        !body.inputs ||
        body.inputs.length !== body.languages?.length ||
        body.inputs.some(
          (input, index) =>
            input.language.split(":")[0] !== body.languages?.[index] ||
            !available.some(
              (row) =>
                row.path === input.path && row.language === input.language,
            ),
        )
      ) {
        throw new Error(
          "A selected subtitle is no longer listed for this item.",
        );
      }
    },
  };
}

function compatibleRebuildInputs(
  item: SourceItem,
  subtitle: Subtitle,
  languages: string[],
) {
  const modifiers = buildSubtitleLanguageKey(subtitle).split(":").slice(1);
  const primaryVariants = [
    ...(subtitle.hi || modifiers.includes("hi") ? ["hi"] : []),
    ...(subtitle.forced || modifiers.includes("forced") ? ["forced"] : []),
  ];
  return combineInputs(item).filter((input) => {
    const [code, ...variants] = input.language.split(":");
    if (
      variants.length > 1 ||
      (variants.length === 1 && !["hi", "forced"].includes(variants[0]))
    )
      return false;
    if (!languages.includes(code)) return false;
    return (
      code !== languages[0] ||
      primaryVariants.length === 0 ||
      input.language === [code, ...primaryVariants].join(":")
    );
  });
}

function rebuildInputs(
  item: SourceItem,
  subtitle: Subtitle,
  languages: string[],
) {
  const available = compatibleRebuildInputs(item, subtitle, languages);
  return languages.flatMap((language) => {
    const candidates = available.filter(
      (input) => input.language.split(":")[0] === language,
    );
    return candidates.length === 1 ? candidates : [];
  });
}

export function useSourceCombineAction(item: SourceItem) {
  const modals = useModals();
  const sourceInputs = combineInputs(item);
  const availableLanguages = [
    ...new Set(sourceInputs.map((row) => row.language.split(":")[0])),
  ];
  return {
    canCombine: availableLanguages.length >= 2,
    openCombine: () =>
      modals.openContextModal(CombineModal, {
        scope: combineScope(item),
        availableLanguages,
        sourceInputs,
      }),
  };
}

export function SourceCombineButton({
  item,
  disabled,
}: {
  item: SourceItem;
  disabled?: boolean;
}) {
  const { canCombine, openCombine } = useSourceCombineAction(item);
  return (
    <Toolbox.Button
      icon={faLayerGroup}
      disabled={disabled || !canCombine}
      onClick={openCombine}
    >
      Combine Subtitles
    </Toolbox.Button>
  );
}

export function SourceSubtitleMenu({
  item,
  subtitle,
  openEditor,
  target,
  onOpenChange,
}: {
  item: SourceItem;
  subtitle: Subtitle;
  openEditor: OpenSourceEditor;
  target?: ReactElement;
  onOpenChange?: (open: boolean) => void;
}) {
  const { can } = usePermissions();
  const canWrite = can("subtitles.write");
  const modals = useModals();
  const { hide } = useEmbeddedTrackVisibility();
  const write = useSourceWrite({ notifyError: true });
  const deleteAndExclude = useSourceWrite();
  const excludeRelease = useSourceReleaseExclusion(item);
  const { canCombine, openCombine } = useSourceCombineAction(item);
  const [opened, setOpened] = useState(false);
  const [fileError, setFileError] = useState<string>();
  const [checkingRebuild, setCheckingRebuild] = useState(false);
  const isEmbedded = !subtitle.path;
  const history = useSourceHistory(item, opened && !isEmbedded);
  const release = isEmbedded
    ? undefined
    : sourceReleaseForSubtitle(history.data?.data ?? [], item, subtitle);
  const combined = !isEmbedded && isCombinedOutputSubtitle(subtitle);
  const language = buildSubtitleLanguageKey(subtitle);
  const busy =
    write.isPending ||
    deleteAndExclude.isPending ||
    excludeRelease.isPending ||
    checkingRebuild;
  const reportError = (message: string) => {
    if (target) {
      showNotification(notification.error("Subtitle action failed", message));
    } else {
      setFileError(message);
    }
  };
  const readFile = async (action: "view" | "edit" | "download") => {
    setFileError(undefined);
    try {
      await requireCurrentSubtitle(item, subtitle, true);
      if (action === "download") {
        const { data } = await api.subtitles.getContent(
          "source",
          item.id,
          language,
        );
        saveBlobAs(
          new Blob([data.content], { type: "text/plain;charset=utf-8" }),
          basename(subtitle.path ?? "subtitle.srt"),
        );
        return;
      }
      await expireSourceSubtitleDocument(queryClient, item.id, language);
      modals.closeAll();
      openEditor(
        subtitleEditorUrl(
          action === "view" ? "preview" : "edit",
          "source",
          item.id,
          language,
        ),
      );
    } catch (error) {
      reportError(sourceError(error));
    }
  };
  const rebuildFile = async () => {
    const body = combineRequestForSubtitle(subtitle);
    if (!body) return;
    setFileError(undefined);
    setCheckingRebuild(true);
    try {
      const current = await sourceDetailApi.requireCurrentItem(item, subtitle);
      const previousInputs = rebuildInputs(item, subtitle, body.languages);
      const inputs = rebuildInputs(current, subtitle, body.languages).filter(
        (input) => {
          const previous = previousInputs.find(
            (row) =>
              row.language.split(":")[0] === input.language.split(":")[0],
          );
          return (
            previous?.path === input.path &&
            previous.language === input.language
          );
        },
      );
      const sourceInputs = compatibleRebuildInputs(
        current,
        subtitle,
        body.languages,
      );
      modals.openContextModal(CombineModal, {
        scope: combineScope(current, subtitle, body),
        availableLanguages: body.languages,
        sourceInputs,
        initialRequest: { ...body, inputs },
        rebuild: true,
      });
    } catch (error) {
      reportError(sourceError(error));
    } finally {
      setCheckingRebuild(false);
    }
  };

  const menuEl = (
    <SubtitleToolsMenu
      selections={[sourceSubtitleSelection(item, subtitle)]}
      readOnly={!canWrite}
      menu={{
        disabled: busy,
        ...(target ? { position: "bottom-start" } : {}),
        onChange: (open) => {
          setOpened(open);
          onOpenChange?.(open);
        },
      }}
      embeddedTrack={
        isEmbedded
          ? {
              codec: subtitle.codec ?? null,
              // eslint-disable-next-line camelcase
              stream_index: subtitle.stream_index ?? null,
            }
          : undefined
      }
      trackLabel={embeddedTrackLabel(subtitle)}
      coveredTracks={
        isEmbedded
          ? embeddedTracksSharingKey(subtitle, item.subtitles).map((track) =>
              embeddedTrackLabel(track),
            )
          : undefined
      }
      canSync={canSynchronizeSourceSubtitle(subtitle)}
      canTranslate={!isEmbedded}
      fileActions={!isEmbedded}
      isCombinedOutput={combined}
      onAction={(action) => {
        if (busy) return;
        if (action === "view" || action === "edit" || action === "download") {
          void readFile(action);
        } else if (action === "delete") {
          write.mutate(async () => {
            await sourceDetailApi.requireCurrentItem(item, subtitle);
            return sourceDetailApi.removeSubtitle(item.id, subtitle);
          });
        } else if (action === "rebuild") {
          void rebuildFile();
        } else if (action === "hide" && isEmbedded) {
          hide.mutate({
            /* eslint-disable camelcase */
            media_type: "source",
            media_id: item.id,
            ...(subtitle.stream_index != null
              ? { stream_index: subtitle.stream_index }
              : {}),
            /* eslint-enable camelcase */
            language: subtitle.code2,
            hi: toPython(subtitle.hi),
            forced: toPython(subtitle.forced),
          });
        }
      }}
      extraActions={
        canWrite ? (
          <>
            {!isEmbedded && !combined && canCombine && (
              <Menu.Item
                leftSection={<FontAwesomeIcon icon={faLayerGroup} />}
                onClick={openCombine}
              >
                Combine Subtitles...
              </Menu.Item>
            )}
            {release && (
              <Menu.Item
                color="red"
                leftSection={<FontAwesomeIcon icon={faFileExcel} />}
                onClick={() =>
                  modals.openConfirmModal({
                    title: "Exclude from search?",
                    children: (
                      <Text size="sm">
                        Delete {basename(subtitle.path ?? "")} and exclude this
                        release from future searches.
                      </Text>
                    ),
                    labels: {
                      confirm: "Exclude from search",
                      cancel: "Cancel",
                    },
                    confirmProps: { color: "red" },
                    onConfirm: () => {
                      setFileError(undefined);
                      excludeRelease.reset();
                      deleteAndExclude.mutate(async () => {
                        try {
                          const current =
                            await sourceDetailApi.requireCurrentItem(
                              item,
                              subtitle,
                            );
                          const { data } = await withInlineErrors(() =>
                            sourceHistoryApi.history(item.id),
                          );
                          const latest = sourceReleaseForSubtitle(
                            data,
                            current,
                            subtitle,
                          );
                          if (
                            latest?.history_id !== release.history_id ||
                            latest.provider !== release.provider ||
                            latest.subs_id !== release.subs_id
                          ) {
                            throw new Error(
                              "The subtitle release changed. Reopen its actions to try again.",
                            );
                          }
                          await withInlineErrors(() =>
                            sourceHistoryApi.exclude(item.id, latest),
                          );
                        } catch (error) {
                          if (
                            !isAxiosError<{ code?: string }>(error) ||
                            error.response?.status !== 409 ||
                            error.response.data?.code !==
                              "source_release_changed"
                          ) {
                            showNotification(
                              notification.error(
                                "Subtitle action failed",
                                sourceError(error),
                              ),
                            );
                          } else {
                            modals.openConfirmModal({
                              title: "Exclude release without deleting?",
                              children: (
                                <Text size="sm">
                                  The current subtitle could not be verified for
                                  this release, so no file was deleted. Exclude
                                  only the selected release from future
                                  searches? No subtitle file will be deleted,
                                  even if it changed, was replaced, or is
                                  already missing.
                                </Text>
                              ),
                              labels: {
                                confirm: "Exclude release only",
                                cancel: "Cancel",
                              },
                              onConfirm: () =>
                                excludeRelease.mutate(
                                  release,
                                  target
                                    ? {
                                        onSuccess: () =>
                                          showNotification(
                                            notification.info(
                                              "Release excluded",
                                              "Release excluded from search. No subtitle file was deleted.",
                                            ),
                                          ),
                                        onError: (err) =>
                                          showNotification(
                                            notification.error(
                                              "Exclude failed",
                                              sourceError(err),
                                            ),
                                          ),
                                      }
                                    : undefined,
                                ),
                            });
                          }
                          throw error;
                        }
                      });
                    },
                  })
                }
              >
                Exclude from search...
              </Menu.Item>
            )}
          </>
        ) : undefined
      }
    >
      {target ?? <Action label="Actions" icon={faEllipsis} disabled={busy} />}
    </SubtitleToolsMenu>
  );

  if (target) {
    return menuEl;
  }

  return (
    <Stack gap="xs">
      {menuEl}
      {fileError && <Alert color="red">{fileError}</Alert>}
      {excludeRelease.isError && (
        <Alert color="red">{sourceError(excludeRelease.error)}</Alert>
      )}
      {excludeRelease.isSuccess && (
        <Text role="status" size="sm">
          Release excluded from search. No subtitle file was deleted.
        </Text>
      )}
    </Stack>
  );
}

export function SourceMissingSubtitleMenu({
  item,
  language,
  target,
}: {
  item: SourceItem;
  language: Language.Info;
  target?: ReactElement;
}) {
  const { can } = usePermissions();
  const canWrite = can("subtitles.write");
  const modals = useModals();
  const search = useSourceSearch();
  const available = useSourceOwnerAvailable(item);
  const hasFile = available && sourceItemHasFile(item);
  const filesAvailable =
    available && Boolean(item.path) && !item.server_missing;
  const effectiveProfileId =
    item.effective_profile_id !== undefined
      ? item.effective_profile_id
      : item.profile_id;
  const ready =
    effectiveProfileId !== null &&
    hasFile &&
    ["identified", "parsed"].includes(item.identity_state);
  const manualReady = item.kind === "sports_event" ? filesAvailable : ready;
  const canTranscribe = item.kind === "sports_event" ? filesAvailable : hasFile;
  const missingSubtitle: Subtitle = {
    code2: language.code2,
    name: language.name,
    hi: Boolean(language.hi),
    forced: Boolean(language.forced),
    path: null,
  };
  const translationSources = (item.subtitles ?? []).filter(
    (s) => !isSyncOutputSubtitle(s) && !isCombinedOutputSubtitle(s),
  );
  const mediaLabel =
    item.season != null && item.episode != null
      ? `S${String(item.season).padStart(2, "0")}E${String(item.episode).padStart(2, "0")} ${item.title}`
      : item.title;

  if (!canWrite) {
    return target ?? null;
  }

  return (
    <SubtitleToolsMenu
      selections={[]}
      missingLanguage={missingSubtitle}
      translationSources={translationSources}
      mediaId={item.id}
      mediaType="source"
      trackLabel={embeddedTrackLabel(missingSubtitle)}
      mediaLabel={mediaLabel}
      fileActions={false}
      canSearch={item.kind !== "sports_event" && ready}
      canManualSearch={manualReady}
      canTranscribe={canTranscribe}
      canUpload={manualReady}
      menu={target ? { trigger: "click", position: "bottom-start" } : undefined}
      onAction={(action) => {
        if (action === "search") {
          search.mutate(item.id);
        } else if (action === "manual-search") {
          modals.openContextModal(SourceManualSearchModal, { item });
        } else if (action === "transcribe") {
          modals.openContextModal(WhisperTranscribeModal, {
            target: {
              kind: "source",
              itemId: item.id,
              title: item.title,
              profileId: effectiveProfileId,
            },
          });
        } else if (action === "upload") {
          modals.openContextModal(SourceUploadModal, { item });
        }
      }}
    >
      {target ?? (
        <Action
          label="Missing Subtitle Actions"
          icon={faEllipsis}
          disabled={search.isPending}
        />
      )}
    </SubtitleToolsMenu>
  );
}

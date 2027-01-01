import {
  FormEvent,
  FunctionComponent,
  ReactNode,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  Alert,
  Badge,
  Box,
  Button,
  Container,
  Group,
  LoadingOverlay,
  Transition,
} from "@mantine/core";
import { useForm } from "@mantine/form";
import {
  useDidUpdate,
  useDocumentTitle,
  useReducedMotion,
} from "@mantine/hooks";
import { faFloppyDisk } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { isEqual } from "lodash";
import {
  isMetadataFollowupError,
  isSettingsFollowupError,
  useSettingsMutation,
  useSystemSettings,
} from "@/apis/hooks";
import { useAppTitle } from "@/apis/hooks/site";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import { LoadingProvider, PendingChangesProvider } from "@/contexts";
import {
  FormContext,
  FormValues,
  runHooks,
} from "@/pages/Settings/utilities/FormValues";
import { SettingsProvider } from "@/pages/Settings/utilities/SettingsProvider";
import { useOnValueChange } from "@/utilities";
import { LOG } from "@/utilities/console";
import { usePrompt } from "@/utilities/routers";

interface Props {
  name: string;
  children: ReactNode;
  fluid?: boolean;
  saveDisabled?: boolean;
  canSave?: () => boolean;
}

// A saved metadata field clears the form at once. The reload after a save
// leaves a form holding one alone.
const isMetadataKey = (key: string) =>
  key.startsWith("settings-discover-") ||
  key === "settings-general-metadata_language";

// The backend asks for a password confirmation on a save that changes any of
// these keys: they run code, decide who may sign in, decide whose address the
// login throttle counts, lower plugin isolation, or open the API to other
// origins. Keep in step with GATED_SETTINGS_KEYS in bazarr/api/system/settings.py.
const GATED_SETTINGS_KEYS = new Set([
  "settings-general-postprocessing_cmd",
  "settings-general-use_postprocessing",
  "settings-subsync-lapse_path",
  "settings-general-subtitle_trash_dir",
  "settings-auth-type",
  "settings-auth-username",
  "settings-auth-password",
  "settings-general-trusted_proxy",
  "settings-general-provider_hub_sandbox",
  "settings-cors-enabled",
]);

const AUTH_RELOAD_KEYS = new Set([
  "settings-auth-type",
  "settings-auth-username",
  "settings-auth-password",
]);

const isAuthReloadKey = (key: string) =>
  AUTH_RELOAD_KEYS.has(key.toLowerCase());

const isGatedSettingsKey = (key: string) =>
  GATED_SETTINGS_KEYS.has(key.toLowerCase());

const Layout: FunctionComponent<Props> = (props) => {
  const {
    children,
    fluid = false,
    name,
    saveDisabled = false,
    canSave,
  } = props;

  const { data: settings, isLoading, isRefetching } = useSystemSettings();
  const [metadataRefreshFailed, setMetadataRefreshFailed] = useState(false);
  const [isAuthReloadPending, setIsAuthReloadPending] = useState(false);
  const reducedMotion = useReducedMotion();

  const form = useForm<FormValues>({
    initialValues: {
      settings: {},
      hooks: {},
    },
  });

  const formRef = useRef(form);
  formRef.current = form;
  const totalStagedCount = Object.keys(form.values.settings).length;
  const {
    mutate,
    mutateAsync,
    isPending: isMutating,
  } = useSettingsMutation(metadataRefreshFailed && totalStagedCount === 0);
  const runGated = useGatedAction();
  // A settings refetch has several causes: the refresh the app runs when the
  // socket first reports online, the one it runs again on every reconnect, and
  // the reload that follows a save. Only the save is meant to clear the form.
  // Resetting on every refetch threw away whatever the user had staged while a
  // response was in flight, took the Save control with it, and posted nothing.
  const savedRef = useRef(false);
  const submittedSettingsRef = useRef<LooseObject>({});

  const clearSubmittedFields = useCallback((submitted: LooseObject) => {
    const { settings: currentSettings, hooks: currentHooks } =
      formRef.current.values;
    const remainingSettings: LooseObject = {};
    const remainingHooks: typeof currentHooks = {};
    let kept = false;
    for (const [key, value] of Object.entries(currentSettings)) {
      if (!(key in submitted) || !isEqual(value, submitted[key])) {
        remainingSettings[key] = value;
        if (currentHooks[key]) {
          remainingHooks[key] = currentHooks[key];
        }
        kept = true;
      }
    }
    if (!kept) {
      formRef.current.reset();
    } else {
      formRef.current.setValues({
        settings: remainingSettings,
        hooks: remainingHooks,
      });
    }
  }, []);

  const handleSaveError = useCallback(
    (error: unknown, submitted: LooseObject, rawSubmitted: LooseObject) => {
      if (isMetadataFollowupError(error)) {
        clearSubmittedFields(rawSubmitted);
        setMetadataRefreshFailed(true);
      } else if (isSettingsFollowupError(error)) {
        // Written all the same, so the submitted keys clear as after a save:
        // by the reload, or at once when the save carried a metadata or auth
        // field, which clears immediately.
        const isAuthenticationChanged =
          Object.keys(submitted).some(isAuthReloadKey);
        if (
          Object.keys(submitted).some(isMetadataKey) ||
          isAuthenticationChanged
        ) {
          clearSubmittedFields(rawSubmitted);
        } else {
          submittedSettingsRef.current = {
            ...submittedSettingsRef.current,
            ...rawSubmitted,
          };
          savedRef.current = true;
        }
        if (isAuthenticationChanged) {
          setIsAuthReloadPending(true);
        }
      }
    },
    [clearSubmittedFields],
  );

  useOnValueChange(isRefetching, (value) => {
    if (value || !savedRef.current) {
      return;
    }

    const toClear = submittedSettingsRef.current;
    submittedSettingsRef.current = {};
    savedRef.current = false;

    clearSubmittedFields(toClear);
  });

  const submit = useCallback(
    (values: FormValues) => {
      if (canSave && !canSave()) return;
      const { settings, hooks } = values;
      if (Object.keys(settings).length > 0 || metadataRefreshFailed) {
        const rawSubmitted = { ...settings };
        const settingsToSubmit = { ...settings };
        runHooks(hooks, settingsToSubmit);
        LOG("info", "submitting settings", Object.keys(settingsToSubmit));
        const save = () => {
          if (canSave && !canSave()) return;
          mutate(settingsToSubmit, {
            onSuccess: () => {
              setMetadataRefreshFailed(false);
              const isAuthenticationChanged =
                Object.keys(settingsToSubmit).some(isAuthReloadKey);
              // Clear only the keys and values this save submitted once the
              // reload finishes, or at once for metadata and auth saves.
              if (
                Object.keys(settingsToSubmit).some(isMetadataKey) ||
                isAuthenticationChanged
              ) {
                clearSubmittedFields(rawSubmitted);
              } else {
                submittedSettingsRef.current = {
                  ...submittedSettingsRef.current,
                  ...rawSubmitted,
                };
                savedRef.current = true;
              }
              if (isAuthenticationChanged) {
                setIsAuthReloadPending(true);
              }
            },
            onError: (error) =>
              handleSaveError(error, settingsToSubmit, rawSubmitted),
          });
        };
        if (Object.keys(settingsToSubmit).some(isGatedSettingsKey)) {
          void runGated(save, "save these settings");
        } else {
          save();
        }
      }
    },
    [
      mutate,
      metadataRefreshFailed,
      clearSubmittedFields,
      handleSaveError,
      runGated,
      canSave,
    ],
  );

  const submitAndLeave = useCallback(async () => {
    if (canSave && !canSave())
      throw new Error("Settings cannot be saved while status is being checked");
    const { settings, hooks } = form.values;
    if (Object.keys(settings).length > 0 || metadataRefreshFailed) {
      const rawSubmitted = { ...settings };
      const settingsToSubmit = { ...settings };
      runHooks(hooks, settingsToSubmit);
      LOG("info", "save & leave", Object.keys(settingsToSubmit));
      const save = async () => {
        if (canSave && !canSave())
          throw new Error(
            "Settings cannot be saved while status is being checked",
          );
        try {
          await mutateAsync(settingsToSubmit);
          setMetadataRefreshFailed(false);
          const isAuthenticationChanged =
            Object.keys(settingsToSubmit).some(isAuthReloadKey);
          if (
            Object.keys(settingsToSubmit).some(isMetadataKey) ||
            isAuthenticationChanged
          ) {
            clearSubmittedFields(rawSubmitted);
          } else {
            submittedSettingsRef.current = {
              ...submittedSettingsRef.current,
              ...rawSubmitted,
            };
            savedRef.current = true;
          }
          if (isAuthenticationChanged) {
            setIsAuthReloadPending(true);
          }
        } catch (error) {
          handleSaveError(error, settingsToSubmit, rawSubmitted);
          // Written all the same: leaving loses nothing.
          if (!isSettingsFollowupError(error)) {
            throw error;
          }
        }
      };
      if (Object.keys(settingsToSubmit).some(isGatedSettingsKey)) {
        // A cancelled prompt keeps the draft and the blocker in place.
        if (!(await runGated(save, "save these settings"))) {
          throw new Error("The password confirmation was cancelled");
        }
      } else {
        await save();
      }
    }
  }, [
    form.values,
    mutateAsync,
    metadataRefreshFailed,
    clearSubmittedFields,
    handleSaveError,
    runGated,
    canSave,
  ]);

  const isLeaveBlocked = totalStagedCount > 0 || metadataRefreshFailed;

  usePrompt(
    isLeaveBlocked,
    metadataRefreshFailed
      ? `Your previous settings were saved, but application refresh failed. Leaving keeps those saved settings.${totalStagedCount > 0 ? ` You also have ${totalStagedCount} new unsaved change${totalStagedCount !== 1 ? "s" : ""}, which will be discarded if you leave without saving.` : ""}`
      : `You have ${totalStagedCount} unsaved change${totalStagedCount !== 1 ? "s" : ""}. What would you like to do?`,
    submitAndLeave,
    metadataRefreshFailed,
  );

  // Wait until no unsaved changes remain before reloading after an auth change.
  useDidUpdate(() => {
    if (!isAuthReloadPending || isLeaveBlocked) {
      return;
    }

    window.location.reload();
  }, [isAuthReloadPending, isLeaveBlocked]);

  useDocumentTitle(`${name} - ${useAppTitle()} (Settings)`);

  // Some inputs only stage their value when they are left, so the focused field
  // is blurred first and the submit waits a tick for that change to land.
  // Without it a save keeps the value the field held before the user's last
  // edit. Every route into a save goes through here: the Save button, Enter in
  // a field, and the keyboard shortcut below.
  const commitAndSubmit = useCallback(
    (onlyWhenStaged = false) => {
      if (canSave && !canSave()) return;
      const focused = document.activeElement;
      if (focused instanceof HTMLElement) {
        focused.blur();
      }

      // formRef, not form: a blur handler restages values, and the closure this
      // was created in would otherwise submit the ones captured before it ran.
      window.setTimeout(() => {
        // Counted after the blur, never before it. A field that stages only on blur
        // is not in the count yet when a keystroke arrives, so gating on the earlier
        // number silently discarded whatever the user had just typed into one.
        if (
          onlyWhenStaged &&
          !Object.keys(formRef.current.values.settings).length
        ) {
          return;
        }
        formRef.current.onSubmit(submit)();
      }, 0);
    },
    [submit, canSave],
  );

  const onFormSubmit = useCallback(
    (e: FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      commitAndSubmit();
    },
    [commitAndSubmit],
  );

  // Ctrl+S / Cmd+S keyboard shortcut
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "s") {
        e.preventDefault();
        // Blur first, then count: a field that stages only on blur is not in the
        // count yet when the keystroke arrives. A failed metadata refresh is the one
        // case worth submitting with nothing staged, because it is a retry.
        commitAndSubmit(!metadataRefreshFailed);
      }
    };
    document.addEventListener("keydown", handler);
    return () => document.removeEventListener("keydown", handler);
  }, [commitAndSubmit, metadataRefreshFailed]);

  return (
    <SettingsProvider value={settings ?? null}>
      <LoadingProvider value={isLoading || isMutating}>
        <form onSubmit={onFormSubmit} style={{ position: "relative" }}>
          <LoadingOverlay visible={settings === undefined} />
          <FormContext.Provider value={form}>
            <PendingChangesProvider
              value={
                totalStagedCount > 0 ? true : metadataRefreshFailed && "refresh"
              }
            >
              <Container
                data-testid="settings-layout-content"
                fluid={fluid}
                size="xl"
                mx={0}
                pb={80}
                style={
                  fluid
                    ? {
                        maxWidth: "none",
                        width: "100%",
                      }
                    : undefined
                }
              >
                {metadataRefreshFailed && (
                  <Alert color="yellow" mb="md">
                    Your previous settings were saved, but application refresh
                    failed. Leaving keeps the saved settings.
                  </Alert>
                )}
                {children}
              </Container>
            </PendingChangesProvider>
          </FormContext.Provider>
          {/* Floating save, sticky bottom, after form fields in DOM for correct tab order */}
          <Transition
            transition={reducedMotion ? "fade" : "slide-up"}
            mounted={totalStagedCount > 0 || metadataRefreshFailed}
          >
            {(styles) => (
              <Box
                pos="sticky"
                bottom={16}
                style={{
                  ...styles,
                  zIndex: 100,
                  display: "flex",
                  justifyContent: "flex-end",
                  paddingRight: 24,
                  pointerEvents: "none",
                }}
              >
                <Group justify="flex-end" style={{ pointerEvents: "auto" }}>
                  <div
                    aria-live="polite"
                    role="status"
                    style={{
                      position: "absolute",
                      width: 1,
                      height: 1,
                      overflow: "hidden",
                      clip: "rect(0,0,0,0)",
                    }}
                  >
                    {totalStagedCount > 0
                      ? `You have ${totalStagedCount} unsaved change${totalStagedCount !== 1 ? "s" : ""}`
                      : ""}
                  </div>
                  <Button
                    type="submit"
                    radius="xl"
                    variant="gradient"
                    gradient={{ from: "brand.5", to: "brand.6", deg: 135 }}
                    size="md"
                    leftSection={<FontAwesomeIcon icon={faFloppyDisk} />}
                    loading={isMutating}
                    disabled={saveDisabled}
                    aria-label={
                      metadataRefreshFailed && totalStagedCount === 0
                        ? "Retry application refresh"
                        : `Save ${totalStagedCount} pending change${totalStagedCount !== 1 ? "s" : ""}`
                    }
                    style={{ boxShadow: "var(--bz-shadow-float)" }}
                  >
                    {metadataRefreshFailed && totalStagedCount === 0
                      ? "Retry refresh"
                      : "Save"}
                    {totalStagedCount > 0 && (
                      <Badge
                        size="sm"
                        radius="xl"
                        ml={8}
                        aria-label={`${totalStagedCount} unsaved change${totalStagedCount !== 1 ? "s" : ""}`}
                        variant="filled"
                        style={{
                          minWidth: 22,
                          height: 22,
                          paddingInline: 7,
                          background: "var(--mantine-color-white)",
                          color: "var(--mantine-color-brand-7)",
                          fontWeight: 800,
                          lineHeight: "22px",
                          boxShadow: "0 0 0 1px rgba(255, 255, 255, 0.42)",
                        }}
                      >
                        {totalStagedCount}
                      </Badge>
                    )}
                  </Button>
                </Group>
              </Box>
            )}
          </Transition>
        </form>
      </LoadingProvider>
    </SettingsProvider>
  );
};

export default Layout;

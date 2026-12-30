import { ReactElement, useCallback, useMemo, useRef, useState } from "react";
import { showNotification } from "@mantine/notifications";
import { isAxiosError } from "axios";
import { usePluginApplyUpdate } from "@/apis/hooks/plugins";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import { notification } from "@/modules/notification";
import { PluginCostCaps } from "./InstallSummary";
import PluginConsent, { PluginConsentTarget, wordingOf } from "./PluginConsent";
import { needsPassword, reasonOf } from "./refusal";

export interface BackgroundPluginRun {
  pluginId: string;
  source?: string;
}

export interface PluginConsentFlow {
  /**
   * Start an install, an update or a roll back. An install or a roll back always opens the dialog.
   * An update opens it only when the server says it adds a destination, a permission, a program or a
   * plugin, and otherwise goes ahead on its own, with the digest the server gave.
   */
  begin: (target: PluginConsentTarget) => Promise<void>;
  /** The dialog. Render it once, anywhere under the providers. */
  dialog: ReactElement;
  /** The plugin whose install, update, or consent dialog is active. */
  updating: string | null;
  /** The plugin id that currently owns the flow (dialog open or request in flight). */
  activePluginId: string | null;
  /** Plugin ids whose install or update was sent to run in the background and has not settled yet. */
  backgroundIds: ReadonlySet<string>;
  /** Whether a specific plugin (and optional catalog source) is currently running in the background. */
  isBackgroundRunning: (pluginId: string, source?: string | null) => boolean;
  /**
   * Whether the flow is in the middle of something a page must not be left during: a request going
   * ahead, or the dialog open, from the first press until it is confirmed, cancelled or refused and
   * closed. A refusal lives in the dialog, so leaving the page earlier would lose it.
   */
  busy: boolean;
}

/**
 * The decision "does this one need the dialog" in one place, for every page that offers an install or
 * an update. The dialog it renders is the same component that works mounted on its own.
 */
export function usePluginConsentFlow({
  onDone,
  onClosed,
  onUpdateWithoutPreview,
  costCaps,
}: {
  onDone?: (target: PluginConsentTarget) => void;
  onClosed?: () => void;
  /** The legacy provider update action, used when the canonical preview returns 404. */
  onUpdateWithoutPreview?: (id: string) => Promise<void>;
  costCaps?: PluginCostCaps;
} = {}): PluginConsentFlow {
  const [target, setTarget] = useState<PluginConsentTarget | null>(null);
  const [updating, setUpdating] = useState<string | null>(null);
  const [backgroundRuns, setBackgroundRuns] = useState<
    ReadonlyMap<number, BackgroundPluginRun>
  >(() => new Map());
  const running = useRef(false);
  const runGated = useGatedAction();
  const applyUpdate = usePluginApplyUpdate({ inlineErrors: true });

  /** One request behind the password gate, asked again once if the server wanted a fresh confirmation. */
  const gated = useCallback(
    async (send: () => Promise<unknown>, label: string) => {
      try {
        return await runGated(async () => void (await send()), label);
      } catch (error) {
        if (!needsPassword(error)) {
          throw error;
        }
        return runGated(async () => void (await send()), label);
      }
    },
    [runGated],
  );

  const begin = useCallback(
    async (next: PluginConsentTarget) => {
      if (running.current) {
        return;
      }
      running.current = true;
      setUpdating(next.pluginId);
      const label = next.name ?? next.pluginId;
      try {
        if (
          next.action === "rollback" ||
          next.action === "install" ||
          next.action === "install_local"
        ) {
          setTarget(next);
          return;
        }
        const delta = await withInlineErrors(() =>
          api.plugins.updateConsent(next.pluginId),
        ).catch(async (error) => {
          if (
            onUpdateWithoutPreview &&
            isAxiosError(error) &&
            error.response?.status === 404
          ) {
            await onUpdateWithoutPreview(next.pluginId);
            return;
          }
          throw error;
        });
        if (!delta) {
          return;
        }
        if (delta.needs_consent) {
          setTarget(next);
          return;
        }
        const confirmed = await gated(
          () =>
            applyUpdate.mutateAsync({
              id: next.pluginId,
              consent: delta.digest,
            }),
          `update ${label}`,
        );
        if (confirmed) {
          onDone?.(next);
        }
      } catch (error) {
        showNotification(
          notification.error(
            `${label} was not ${wordingOf(next) === "install" ? "installed" : "updated"}`,
            reasonOf(error) ||
              `The ${wordingOf(next)} did not finish. Check the Activity tab for the reason.`,
          ),
        );
      } finally {
        running.current = false;
        setUpdating(null);
      }
    },
    [applyUpdate, gated, onDone, onUpdateWithoutPreview],
  );

  const onBackgroundStart = useCallback(
    (runId: number, item: PluginConsentTarget) => {
      if (item.action === "install_local") {
        return;
      }
      setBackgroundRuns((prev) => {
        const next = new Map(prev);
        next.set(runId, {
          pluginId: item.pluginId,
          ...(item.action === "install" ? { source: item.source } : {}),
        });
        return next;
      });
    },
    [],
  );

  const onBackgroundEnd = useCallback((runId: number) => {
    setBackgroundRuns((prev) => {
      if (!prev.has(runId)) {
        return prev;
      }
      const next = new Map(prev);
      next.delete(runId);
      return next;
    });
  }, []);

  const backgroundIds = useMemo(
    () => new Set(Array.from(backgroundRuns.values(), (run) => run.pluginId)),
    [backgroundRuns],
  );

  const isBackgroundRunning = useCallback(
    (pluginId: string, source?: string | null) => {
      for (const run of backgroundRuns.values()) {
        if (run.pluginId !== pluginId) {
          continue;
        }
        if (
          run.source === undefined ||
          source === undefined ||
          run.source === source
        ) {
          return true;
        }
      }
      return false;
    },
    [backgroundRuns],
  );

  const dialog = (
    <PluginConsent
      target={target}
      costCaps={costCaps}
      onClose={() => setTarget(null)}
      onClosed={onClosed}
      onDone={onDone}
      onBackgroundStart={onBackgroundStart}
      onBackgroundEnd={onBackgroundEnd}
    />
  );
  return {
    begin,
    dialog,
    updating,
    activePluginId: updating ?? target?.pluginId ?? null,
    backgroundIds,
    isBackgroundRunning,
    busy: updating !== null || target !== null,
  };
}

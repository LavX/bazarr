import { FunctionComponent, useEffect, useId, useState } from "react";
import { Link } from "react-router";
import { Anchor, Collapse, Stack } from "@mantine/core";
import {
  faShieldHalved,
  faTriangleExclamation,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import clsx from "clsx";
import { useSystemStatus } from "@/apis/hooks";
import { Check, Message } from "@/pages/Settings/components";
import styles from "@/components/hub/hub.module.scss";

/**
 * The switch for the subtitle provider sandbox, and the notice that says when a
 * provider is running without it, or was not started. The sandbox keeps a
 * provider plugin from reading the configuration or the database and leaves the
 * media library read-only. A kernel with no Landlock runs providers without it;
 * where the host may enforce it but could not confirm it, providers are not
 * started. The notice (worded by the backend, from the same status as System >
 * Status) says which, so nothing here ever reads as protection that is not there.
 */
const ProviderSandboxSetting: FunctionComponent = () => {
  const { data, refetch } = useSystemStatus();
  const [detailsOpen, setDetailsOpen] = useState(false);
  const detailsId = useId();
  const providers = data?.sandbox?.providers;
  const notice = providers?.notice ?? null;
  const partial = providers?.state === "partial";
  const blocked = providers?.state === "blocked";
  const pending = data?.sandbox?.pending === true;
  // The host check runs once, in the background, after boot. Opened before it
  // answers, this page asks again until it has, as System > Status does.
  useEffect(() => {
    if (!pending) return;
    let timer: ReturnType<typeof setInterval> | undefined;
    const start = () => {
      if (timer !== undefined) return;
      timer = setInterval(() => void refetch(), 3000);
    };
    const stop = () => {
      if (timer === undefined) return;
      clearInterval(timer);
      timer = undefined;
    };
    const onVisibility = () => {
      if (document.hidden) stop();
      else {
        void refetch();
        start();
      }
    };
    if (!document.hidden) start();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      stop();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [pending, refetch]);

  const bannerTitle = partial
    ? "Sandbox with gaps"
    : blocked
      ? "Provider not started"
      : "Running without the sandbox";

  return (
    <Stack gap="xs">
      <Check
        label="Sandbox subtitle provider plugins"
        settingKey="settings-general-provider_hub_sandbox"
      />
      <Message>
        Isolates subtitle provider plugins from config.yaml and the database,
        with read-only access to Sonarr, Radarr, and Sportarr media folders.
        Takes effect when a provider worker next starts.
      </Message>
      <Anchor
        component="button"
        type="button"
        size="sm"
        aria-expanded={detailsOpen}
        aria-controls={detailsId}
        style={{ alignSelf: "flex-start" }}
        onClick={() => setDetailsOpen((open) => !open)}
      >
        How provider sandboxing works
      </Anchor>
      <Collapse id={detailsId} expanded={detailsOpen}>
        <Stack gap={6} pt={4}>
          <Message>
            Plugins keep their own data and temporary folders, and only media
            inside the root folders of Sonarr, Radarr, and Sportarr is readable
            to them. They are not stopped from changing the mode, owner, or
            timestamps of files owned by the Bazarr+ user. On kernels before
            Landlock ABI 4, nothing stops a plugin from calling Bazarr+&apos;s
            own web API, so keep Authentication enabled above.
          </Message>
          <Message>
            A kernel with no Landlock runs providers without the sandbox. Where
            the host check cannot confirm enforcement, providers are not started
            until the host is fixed or this switch is turned off. On by default.
            Check full host status on{" "}
            <Anchor component={Link} to="/system/status" size="sm">
              System &gt; Status
            </Anchor>
            .
          </Message>
        </Stack>
      </Collapse>
      {notice ? (
        <div
          className={clsx(
            styles.banner,
            blocked ? styles["banner-danger"] : styles["banner-warning"],
          )}
          role="alert"
          style={{ marginBottom: 0 }}
        >
          <FontAwesomeIcon
            icon={blocked ? faTriangleExclamation : faShieldHalved}
            className={styles.bannerIcon}
            aria-hidden="true"
          />
          <div className={styles.bannerBody}>
            <div className={styles.bannerTitle}>{bannerTitle}</div>
            <div className={styles.bannerSubtitle}>{notice}</div>
            <Anchor
              component={Link}
              to="/system/status"
              size="xs"
              mt={6}
              display="inline-block"
            >
              System &gt; Status
            </Anchor>
          </div>
        </div>
      ) : null}
    </Stack>
  );
};

export default ProviderSandboxSetting;

import { FunctionComponent, useEffect, useRef, useState } from "react";
import { Button, PasswordInput, Stack, Text, TextInput } from "@mantine/core";
import { useForm } from "@mantine/form";
import { useSystem } from "@/apis/hooks";
import { Environment } from "@/utilities";
import styles from "./Authentication.module.scss";

interface BackdropsResponse {
  backdrops: string[];
}

// How long each backdrop stays before cross-fading to the next.
const ROTATE_INTERVAL_MS = 9000;

const prefersReducedMotion = (): boolean =>
  typeof window !== "undefined" &&
  typeof window.matchMedia === "function" &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const Authentication: FunctionComponent = () => {
  const { login } = useSystem();

  const [backdrops, setBackdrops] = useState<string[]>([]);
  const [activeIndex, setActiveIndex] = useState(0);
  const rotateRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const form = useForm({
    initialValues: {
      username: "",
      password: "",
    },
  });

  // Fetch the (unauthenticated) backdrop list on mount, then preload each
  // image so the cross-fade has bytes ready. Any failure leaves the plain
  // Atmospheric Dark gradient in place.
  useEffect(() => {
    let cancelled = false;

    const controller = new AbortController();
    fetch(`${Environment.baseUrl}/system/backdrops`, {
      signal: controller.signal,
      ...({ priority: "low" } as RequestInit),
    })
      .then((res) => (res.ok ? res.json() : { backdrops: [] }))
      .then((data: BackdropsResponse) => {
        if (cancelled || !Array.isArray(data.backdrops)) {
          return;
        }
        setBackdrops(data.backdrops);
      })
      .catch(() => {
        // Network/abort error: keep the gradient fallback.
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, []);

  // Preload only the active and next backdrop so login does not eagerly fetch
  // a dozen full-resolution images on initial render.
  useEffect(() => {
    if (backdrops.length === 0) return;
    const toPreload =
      backdrops.length === 1
        ? [backdrops[0]]
        : [
            backdrops[activeIndex % backdrops.length],
            backdrops[(activeIndex + 1) % backdrops.length],
          ];
    for (const url of toPreload) {
      const img = new Image();
      img.referrerPolicy = "no-referrer";
      img.src = url;
    }
  }, [backdrops, activeIndex]);

  // Auto-rotate backdrops while the tab is visible unless reduced motion is set.
  useEffect(() => {
    if (backdrops.length <= 1 || prefersReducedMotion()) {
      return;
    }
    const start = () => {
      if (rotateRef.current !== null) return;
      rotateRef.current = setInterval(() => {
        setActiveIndex((prev) => (prev + 1) % backdrops.length);
      }, ROTATE_INTERVAL_MS);
    };
    const stop = () => {
      if (rotateRef.current === null) return;
      clearInterval(rotateRef.current);
      rotateRef.current = null;
    };
    const onVisibility = () => {
      if (document.hidden) stop();
      else start();
    };
    if (!document.hidden) start();
    document.addEventListener("visibilitychange", onVisibility);

    return () => {
      stop();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [backdrops]);

  useEffect(() => {
    document.title = "Sign in - Bazarr+";
  }, []);

  return (
    <main id="main-content" className={styles.page}>
      <div className={styles.backdrops} aria-hidden="true">
        {backdrops.map((url, index) => (
          <div
            key={url}
            data-testid="login-backdrop"
            className={`${styles.backdrop} ${
              index === activeIndex ? styles.backdropActive : ""
            }`}
            style={{ backgroundImage: `url("${url}")` }}
          />
        ))}
      </div>
      <div className={styles.overlay} aria-hidden="true" />
      <div className={styles.glow} aria-hidden="true" />

      <section className={styles.card}>
        <Stack>
          <div className={styles.brand}>
            <img
              className={styles.logo}
              src={`${Environment.baseUrl}/images/logo_no_orb128.png`}
              alt=""
            />
            <Text className={styles.wordmark} component="h1">
              Bazarr<span className={styles.accent}>+</span>
            </Text>
            <Text className={styles.subtitle} component="div">
              Sign in to your library
            </Text>
          </div>
          <form
            onSubmit={form.onSubmit((values) => {
              login(values);
            })}
          >
            <Stack>
              <TextInput
                name="username"
                label="Username"
                placeholder="Username"
                autoComplete="username"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                enterKeyHint="next"
                required
                {...form.getInputProps("username")}
              ></TextInput>
              <PasswordInput
                name="password"
                label="Password"
                autoComplete="current-password"
                enterKeyHint="done"
                required
                placeholder="Password"
                {...form.getInputProps("password")}
              ></PasswordInput>
              <Button className={styles.submit} fullWidth mt="sm" type="submit">
                Login
              </Button>
            </Stack>
          </form>
        </Stack>
      </section>
    </main>
  );
};

export default Authentication;

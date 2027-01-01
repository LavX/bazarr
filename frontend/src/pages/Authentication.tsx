import { FunctionComponent, useEffect, useRef, useState } from "react";
import {
  Alert,
  Button,
  Divider,
  PasswordInput,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import { useForm } from "@mantine/form";
import { faKey } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useSystem } from "@/apis/hooks";
import api from "@/apis/raw";
import { Environment } from "@/utilities";
import {
  getPasskeyCapabilities,
  isWebAuthnAvailable,
  parseRequestOptions,
  type PasskeyCapabilities,
  serializeCredential,
  signalUnknownCredential,
} from "@/utilities/passkeys";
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

interface UnknownCredentialPayload {
  code?: string;
  message?: string;
  credential_id?: string;
  rp_id?: string;
}

function extractPasskeyError(err: unknown): {
  status?: number;
  data?: UnknownCredentialPayload;
  message: string;
} {
  const axiosLike = err as {
    response?: { status?: number; data?: UnknownCredentialPayload };
    name?: string;
    message?: string;
  };
  const status = axiosLike?.response?.status;
  const data = axiosLike?.response?.data;
  if (typeof data?.message === "string" && data.message) {
    return { status, data, message: data.message };
  }
  if (axiosLike?.name === "NotAllowedError") {
    return {
      status,
      data,
      message: "Passkey sign-in was cancelled or timed out.",
    };
  }
  return {
    status,
    data,
    message: axiosLike?.message || "Passkey sign-in failed.",
  };
}

const Authentication: FunctionComponent = () => {
  const { login } = useSystem();

  const [backdrops, setBackdrops] = useState<string[]>([]);
  const [activeIndex, setActiveIndex] = useState(0);
  const rotateRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const conditionalAbortRef = useRef<AbortController | null>(null);

  const [passkeyCaps, setPasskeyCaps] = useState<PasskeyCapabilities>({
    supported: false,
    conditionalMediation: false,
    conditionalCreate: false,
  });
  const [passkeyBusy, setPasskeyBusy] = useState(false);
  const [passkeyError, setPasskeyError] = useState<string | null>(null);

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

  // Detect WebAuthn capabilities cleanly (degrades to password-only on plain HTTP LAN).
  useEffect(() => {
    if (!isWebAuthnAvailable()) {
      return;
    }
    let cancelled = false;
    void getPasskeyCapabilities().then((caps) => {
      if (!cancelled) {
        setPasskeyCaps(caps);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const verifyAssertionAndRedirect = async (credential: Credential | null) => {
    const payload = serializeCredential(credential);
    try {
      await api.passkeys.finishAuthentication(payload);
      window.location.assign(Environment.baseUrl || "/");
    } catch (err) {
      const parsed = extractPasskeyError(err);
      if (
        parsed.status === 404 &&
        parsed.data?.code === "unknown_credential" &&
        parsed.data.rp_id &&
        parsed.data.credential_id
      ) {
        await signalUnknownCredential(
          parsed.data.rp_id,
          parsed.data.credential_id,
        );
        setPasskeyError(
          "This passkey is no longer registered on this server. Sign in with your password or choose another passkey.",
        );
      } else {
        setPasskeyError(parsed.message);
      }
    }
  };

  // Conditional UI autofill passkey prompt when supported in a secure context.
  useEffect(() => {
    if (!passkeyCaps.conditionalMediation) {
      return;
    }
    let cancelled = false;
    let enteredBusy = false;
    const controller = new AbortController();
    conditionalAbortRef.current = controller;

    void (async () => {
      try {
        const optionsJson = await api.passkeys.beginAuthentication();
        if (cancelled || controller.signal.aborted) return;
        const publicKey = parseRequestOptions(optionsJson);
        const credential = await navigator.credentials.get({
          publicKey,
          mediation: "conditional",
          signal: controller.signal,
        });
        if (cancelled || !credential) return;
        enteredBusy = true;
        setPasskeyBusy(true);
        await verifyAssertionAndRedirect(credential);
      } catch (err) {
        const name = (err as { name?: string })?.name;
        if (!cancelled && name !== "AbortError" && name !== "NotAllowedError") {
          // Conditional UI failures stay silent so password sign-in is unaffected.
        }
      } finally {
        if (!cancelled && enteredBusy) {
          setPasskeyBusy(false);
        }
      }
    })();

    return () => {
      cancelled = true;
      controller.abort();
      if (conditionalAbortRef.current === controller) {
        conditionalAbortRef.current = null;
      }
    };
  }, [passkeyCaps.conditionalMediation]);

  const handlePasskeySignIn = async () => {
    if (passkeyBusy) return;
    setPasskeyError(null);
    setPasskeyBusy(true);
    conditionalAbortRef.current?.abort();
    try {
      const optionsJson = await api.passkeys.beginAuthentication();
      const publicKey = parseRequestOptions(optionsJson);
      const credential = await navigator.credentials.get({ publicKey });
      await verifyAssertionAndRedirect(credential);
    } catch (err) {
      const parsed = extractPasskeyError(err);
      setPasskeyError(parsed.message);
    } finally {
      setPasskeyBusy(false);
    }
  };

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
          {passkeyError && (
            <Alert color="red" role="alert">
              {passkeyError}
            </Alert>
          )}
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
                description={
                  passkeyCaps.supported
                    ? "Enter your username or pick a saved passkey."
                    : "Enter your Bazarr+ username."
                }
                autoComplete="username webauthn"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                enterKeyHint="next"
                autoFocus
                required
                {...form.getInputProps("username")}
              />
              <PasswordInput
                name="password"
                label="Password"
                placeholder="Password"
                autoComplete="current-password"
                enterKeyHint="done"
                required
                {...form.getInputProps("password")}
              />
              <Button className={styles.submit} fullWidth mt="sm" type="submit">
                Login
              </Button>
            </Stack>
          </form>
          {passkeyCaps.supported && (
            <>
              <Divider label="or" labelPosition="center" />
              <Button
                variant="default"
                fullWidth
                leftSection={<FontAwesomeIcon icon={faKey} />}
                loading={passkeyBusy}
                onClick={() => void handlePasskeySignIn()}
              >
                Sign in with passkey
              </Button>
            </>
          )}
        </Stack>
      </section>
    </main>
  );
};

export default Authentication;

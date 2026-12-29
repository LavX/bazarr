/* eslint-disable camelcase -- transport field names match API contract. */
import { FunctionComponent, useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import {
  Alert,
  Anchor,
  Button,
  Group,
  PasswordInput,
  Select,
  Stack,
  Text,
  Textarea,
  TextInput,
} from "@mantine/core";
import {
  readRefusal,
  useClearHarnessAuth,
  useHarnessStatus,
  useSaveHarnessConfig,
  useSaveHarnessToken,
  useStartHarnessDeviceAuth,
  useSubmitHarnessAuthCode,
} from "@/apis/hooks/translation";
import api from "@/apis/raw";
import { StatusBadge } from "@/components/hub/StatusBadge";
import type { HarnessName } from "@/types/translation";
import { safeHttpUrl } from "@/utilities/url";
import { HARNESS_LABELS, harnessAuthLabel } from "./model";

const MANAGED_SERVICES_GUIDE =
  "https://lavx.github.io/bazarr/guides/managed-services.html#ai-harness";

function messageOf(error: unknown, fallback: string): string {
  const refusal = readRefusal(error);
  if (refusal?.message) {
    return refusal.message;
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return fallback;
}

export interface HarnessAuthSectionProps {
  harness: HarnessName;
  onAuthChanged?: () => void;
}

/**
 * Interactive sign-in and harness endpoint controls mounted inside the schema-driven back-end form.
 */
const HarnessAuthSection: FunctionComponent<HarnessAuthSectionProps> = ({
  harness,
  onAuthChanged,
}) => {
  const { data: status, refetch: refetchStatus } = useHarnessStatus(true);
  const saveConfig = useSaveHarnessConfig();
  const saveToken = useSaveHarnessToken();
  const startAuth = useStartHarnessDeviceAuth();
  const submitCode = useSubmitHarnessAuthCode();
  const clearAuth = useClearHarnessAuth();

  const onAuthChangedRef = useRef(onAuthChanged);
  onAuthChangedRef.current = onAuthChanged;

  const [showEndpoint, setShowEndpoint] = useState(false);
  const [extUrl, setExtUrl] = useState("");
  const [extToken, setExtToken] = useState("");

  const [manualOpen, setManualOpen] = useState(false);
  const [claudeToken, setClaudeToken] = useState("");
  const [codexManual, setCodexManual] = useState("");
  const [opencodeKey, setOpencodeKey] = useState("");
  const [opencodeMode, setOpencodeMode] = useState<"zen" | "go" | "api_key">(
    "zen",
  );

  const [authSession, setAuthSession] = useState<{
    sessionId: string;
    url: string | null;
    code: string | null;
    needsCode: boolean;
    codeSubmitted?: boolean;
    state: "pending" | "awaiting_code" | "complete" | "failed" | "expired";
  } | null>(null);
  const [claudeOAuthCode, setClaudeOAuthCode] = useState("");

  const [notice, setNotice] = useState<{
    tone: "teal" | "red";
    text: string;
  } | null>(null);

  useEffect(() => {
    if (status?.external_url !== undefined) {
      setExtUrl(status.external_url);
    }
    if (status && !status.ready) {
      setShowEndpoint(true);
    }
  }, [status]);

  // Poll device-code login automatically for Codex and OpenCode (and Claude after code submit).
  useEffect(() => {
    if (
      !authSession ||
      authSession.state !== "pending" ||
      (authSession.needsCode && !authSession.codeSubmitted)
    ) {
      return;
    }
    const timer = window.setInterval(() => {
      void api.translation
        .pollHarnessDeviceAuth(harness, authSession.sessionId)
        .then((res) => {
          if (res.status === "complete") {
            setAuthSession({
              sessionId: res.session_id,
              url: res.verification_url,
              code: res.user_code,
              needsCode: Boolean(res.needs_code),
              codeSubmitted: false,
              state: "complete",
            });
            setNotice({
              tone: "teal",
              text: `${HARNESS_LABELS[harness]} sign-in completed and saved encrypted on Bazarr+.`,
            });
            void refetchStatus();
            onAuthChangedRef.current?.();
          } else if (res.status === "failed" || res.status === "expired") {
            setAuthSession((prev) =>
              prev ? { ...prev, state: res.status } : null,
            );
            setNotice({
              tone: "red",
              text:
                res.error ||
                `${HARNESS_LABELS[harness]} sign-in did not complete.`,
            });
          } else if (res.verification_url || res.user_code) {
            setAuthSession((prev) => ({
              sessionId: res.session_id,
              url: res.verification_url,
              code: res.user_code,
              needsCode: Boolean(res.needs_code),
              codeSubmitted: prev?.codeSubmitted ?? false,
              state: res.status,
            }));
          }
        })
        .catch(() => {
          // Transient poll errors retry on the next interval tick.
        });
    }, 2500);
    return () => window.clearInterval(timer);
  }, [authSession, harness, refetchStatus]);

  const entry = status?.harnesses[harness];

  const runStartInteractive = async () => {
    setNotice(null);
    setClaudeOAuthCode("");
    try {
      const res = await startAuth.mutateAsync(harness);
      setAuthSession({
        sessionId: res.session_id,
        url: res.verification_url,
        code: res.user_code,
        needsCode: Boolean(res.needs_code),
        codeSubmitted: false,
        state: res.status,
      });
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(
          err,
          `Could not start ${HARNESS_LABELS[harness]} sign-in.`,
        ),
      });
    }
  };

  const runSubmitClaudeCode = async () => {
    if (!authSession || !claudeOAuthCode.trim()) {
      return;
    }
    setNotice(null);
    try {
      const res = await submitCode.mutateAsync({
        harness: "claude",
        sessionId: authSession.sessionId,
        code: claudeOAuthCode.trim(),
      });
      if (res.status === "complete") {
        setAuthSession(null);
        setClaudeOAuthCode("");
        setNotice({
          tone: "teal",
          text: "Claude Code sign-in completed and saved encrypted on Bazarr+.",
        });
        void refetchStatus();
        onAuthChangedRef.current?.();
      } else if (res.status === "failed") {
        setAuthSession(null);
        setNotice({
          tone: "red",
          text: res.error || "Claude Code authorization failed.",
        });
      } else {
        setAuthSession((prev) =>
          prev
            ? {
                ...prev,
                state: res.status,
                needsCode: Boolean(res.needs_code),
                codeSubmitted: true,
              }
            : null,
        );
      }
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(err, "Could not complete Claude Code sign-in."),
      });
    }
  };

  const runSaveToken = async (
    payload: Record<string, unknown>,
    onDone: () => void,
    successMsg?: string,
  ) => {
    setNotice(null);
    try {
      await saveToken.mutateAsync({ harness, body: payload });
      onDone();
      setNotice({
        tone: "teal",
        text:
          successMsg ||
          `Saved encrypted ${HARNESS_LABELS[harness]} credentials.`,
      });
      onAuthChangedRef.current?.();
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(err, "Could not save credentials."),
      });
    }
  };

  const runClearAuth = async () => {
    setNotice(null);
    try {
      await clearAuth.mutateAsync(harness);
      setAuthSession(null);
      setNotice({
        tone: "teal",
        text: `Signed out of ${HARNESS_LABELS[harness]}.`,
      });
      onAuthChangedRef.current?.();
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(err, "Could not clear credentials."),
      });
    }
  };

  const runSaveExternal = async (clearToken = false) => {
    setNotice(null);
    try {
      await saveConfig.mutateAsync({
        external_url: extUrl,
        ...(clearToken
          ? { clear_token: true }
          : extToken.trim()
            ? { external_token: extToken.trim() }
            : {}),
      });
      setExtToken("");
      setNotice({
        tone: "teal",
        text: clearToken
          ? "Cleared saved AI Harness bearer token."
          : "AI Harness endpoint settings saved.",
      });
      onAuthChangedRef.current?.();
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(err, "Could not save AI Harness endpoint settings."),
      });
    }
  };

  const safeAuthUrl = safeHttpUrl(authSession?.url);

  const primaryLoginLabel =
    harness === "codex"
      ? "Sign in with ChatGPT"
      : harness === "opencode"
        ? "Sign in with OpenCode"
        : "Sign in with Claude";

  const manualToggleLabel =
    harness === "codex"
      ? "Use auth.json or API key instead"
      : harness === "opencode"
        ? "Use Zen or Go API key instead"
        : "Use setup-token or Anthropic API key instead";

  return (
    <Stack
      gap="sm"
      pb="sm"
      style={{
        borderBottom: "1px solid var(--mantine-color-default-border)",
      }}
    >
      <Group justify="space-between" align="center" wrap="wrap">
        <Group gap="xs" align="center">
          <StatusBadge
            tone={entry?.authenticated ? "success" : "neutral"}
            label={
              entry?.authenticated
                ? harnessAuthLabel(harness, entry.method)
                : "Not signed in"
            }
          />
          <StatusBadge
            tone={status?.ready ? "success" : "warning"}
            label={
              status?.external_url
                ? "External harness"
                : status?.managed_service_ready
                  ? "Managed harness ready"
                  : "Harness not configured"
            }
          />
        </Group>
        <Group gap="xs" align="center">
          {entry?.authenticated && (
            <Button
              size="xs"
              variant="subtle"
              color="red"
              loading={clearAuth.isPending}
              onClick={() => void runClearAuth()}
            >
              Sign out
            </Button>
          )}
          <Button
            size="xs"
            variant="subtle"
            onClick={() => setShowEndpoint((open) => !open)}
          >
            {showEndpoint ? "Hide harness endpoint" : "Harness endpoint"}
          </Button>
        </Group>
      </Group>

      {status && !status.ready && (
        <Alert color="blue" variant="light">
          {status.managed_containers_available ? (
            <>
              Install <strong>AI Harness</strong> in{" "}
              <Anchor component={Link} to="/plugin-hub?type=service">
                Plugin Hub
              </Anchor>{" "}
              or enter an External AI Harness URL below before signing in.
            </>
          ) : (
            <>
              Managed containers are unavailable (
              {status.managed_containers_reason || "Docker socket disabled"}).
              Run the harness container manually and set its URL below, or see
              the{" "}
              <Anchor
                href={MANAGED_SERVICES_GUIDE}
                target="_blank"
                rel="noopener noreferrer"
              >
                Managed Services guide
              </Anchor>
              .
            </>
          )}
        </Alert>
      )}

      {showEndpoint && (
        <Stack
          gap="xs"
          p="sm"
          style={{
            borderRadius: 8,
            background: "var(--mantine-color-default-hover)",
          }}
        >
          <Group align="flex-end" gap="xs" wrap="wrap">
            <TextInput
              label="External AI Harness URL"
              placeholder="http://ai-harness:8195"
              value={extUrl}
              onChange={(e) => setExtUrl(e.currentTarget.value)}
              style={{ flex: 2, minWidth: 200 }}
            />
            <PasswordInput
              label={
                status?.has_external_token
                  ? "Bearer token (saved)"
                  : "Bearer token (optional)"
              }
              placeholder="Leave blank to keep unchanged"
              value={extToken}
              onChange={(e) => setExtToken(e.currentTarget.value)}
              style={{ flex: 1, minWidth: 160 }}
            />
            <Button
              size="sm"
              loading={saveConfig.isPending}
              onClick={() => void runSaveExternal(false)}
            >
              Save URL
            </Button>
            {status?.has_external_token && (
              <Button
                size="sm"
                variant="subtle"
                color="red"
                loading={saveConfig.isPending}
                onClick={() => void runSaveExternal(true)}
              >
                Clear token
              </Button>
            )}
          </Group>
        </Stack>
      )}

      {notice && (
        <Alert
          color={notice.tone}
          withCloseButton
          onClose={() => setNotice(null)}
        >
          {notice.text}
        </Alert>
      )}

      <Group gap="xs" align="center" wrap="wrap">
        <Button
          size="sm"
          variant={entry?.authenticated ? "default" : "filled"}
          loading={startAuth.isPending}
          disabled={!status?.ready}
          onClick={() => void runStartInteractive()}
        >
          {primaryLoginLabel}
        </Button>
        {harness === "opencode" && (
          <Button
            size="sm"
            variant="default"
            loading={saveToken.isPending}
            onClick={() =>
              void runSaveToken(
                { mode: "free" },
                () => undefined,
                "OpenCode free models enabled (no sign-in required).",
              )
            }
          >
            Use free models
          </Button>
        )}
        <Button
          size="xs"
          variant="subtle"
          onClick={() => setManualOpen((open) => !open)}
        >
          {manualOpen ? "Hide manual key entry" : manualToggleLabel}
        </Button>
      </Group>

      {authSession &&
        (authSession.state === "pending" ||
          authSession.state === "awaiting_code") && (
          <Alert color="blue" variant="light">
            {authSession.needsCode ? (
              <Stack gap="xs">
                <Text size="sm">
                  1. Open{" "}
                  {safeAuthUrl ? (
                    <Anchor
                      href={safeAuthUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      Claude sign-in page
                    </Anchor>
                  ) : (
                    "the Claude verification link"
                  )}{" "}
                  and authorize access.
                </Text>
                <Group align="flex-end" gap="xs" wrap="wrap">
                  <TextInput
                    label="2. Paste the authorization code from Claude"
                    placeholder="Paste code shown after authorizing"
                    value={claudeOAuthCode}
                    onChange={(e) => setClaudeOAuthCode(e.currentTarget.value)}
                    style={{ flex: 1, minWidth: 220 }}
                  />
                  <Button
                    size="sm"
                    loading={submitCode.isPending}
                    disabled={!claudeOAuthCode.trim()}
                    onClick={() => void runSubmitClaudeCode()}
                  >
                    Complete sign-in
                  </Button>
                </Group>
                {authSession.codeSubmitted && (
                  <Text size="xs" c="dimmed">
                    Authorization code submitted. Waiting for Claude Code to
                    finish signing in...
                  </Text>
                )}
              </Stack>
            ) : (
              <Text size="sm">
                Open{" "}
                {safeAuthUrl ? (
                  <Anchor
                    href={safeAuthUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {safeAuthUrl}
                  </Anchor>
                ) : (
                  "the verification link"
                )}{" "}
                and enter code{" "}
                <strong>{authSession.code || "pending..."}</strong>. Waiting for
                confirmation.
              </Text>
            )}
          </Alert>
        )}

      {manualOpen && harness === "claude" && (
        <Group align="flex-end" gap="xs" wrap="wrap">
          <PasswordInput
            label="Claude setup-token or Anthropic API key"
            placeholder="sk-ant-oat01-... or sk-ant-api03-..."
            value={claudeToken}
            onChange={(e) => setClaudeToken(e.currentTarget.value)}
            style={{ flex: 1, minWidth: 220 }}
          />
          <Button
            size="sm"
            variant="default"
            loading={saveToken.isPending}
            disabled={!claudeToken.trim()}
            onClick={() =>
              void runSaveToken({ token: claudeToken.trim() }, () =>
                setClaudeToken(""),
              )
            }
          >
            Save key
          </Button>
        </Group>
      )}

      {manualOpen && harness === "codex" && (
        <Group align="flex-end" gap="xs" wrap="wrap">
          <Textarea
            label="Paste auth.json contents or CODEX_API_KEY"
            placeholder='{"OPENAI_API_KEY": "..."} or sk-...'
            minRows={2}
            value={codexManual}
            onChange={(e) => setCodexManual(e.currentTarget.value)}
            style={{ flex: 1, minWidth: 220 }}
          />
          <Button
            size="sm"
            variant="default"
            loading={saveToken.isPending}
            disabled={!codexManual.trim()}
            onClick={() => {
              const trimmed = codexManual.trim();
              const body = trimmed.startsWith("{")
                ? { auth_json: trimmed }
                : { api_key: trimmed };
              void runSaveToken(body, () => setCodexManual(""));
            }}
          >
            Save auth
          </Button>
        </Group>
      )}

      {manualOpen && harness === "opencode" && (
        <Group align="flex-end" gap="xs" wrap="wrap">
          <Select
            label="Key type"
            data={[
              { value: "zen", label: "OpenCode Zen (OPENCODE_API_KEY)" },
              { value: "go", label: "OpenCode Go (OPENCODE_GO_API_KEY)" },
              { value: "api_key", label: "Provider API key" },
            ]}
            value={opencodeMode}
            onChange={(val) =>
              val && setOpencodeMode(val as "zen" | "go" | "api_key")
            }
            style={{ minWidth: 210 }}
          />
          <PasswordInput
            label="API key"
            placeholder="Paste OpenCode key"
            value={opencodeKey}
            onChange={(e) => setOpencodeKey(e.currentTarget.value)}
            style={{ flex: 1, minWidth: 180 }}
          />
          <Button
            size="sm"
            variant="default"
            loading={saveToken.isPending}
            disabled={!opencodeKey.trim()}
            onClick={() =>
              void runSaveToken(
                { api_key: opencodeKey.trim(), mode: opencodeMode },
                () => setOpencodeKey(""),
              )
            }
          >
            Save key
          </Button>
        </Group>
      )}
    </Stack>
  );
};

export default HarnessAuthSection;

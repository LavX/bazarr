/* eslint-disable camelcase -- transport field names match API contract. */
import { FunctionComponent, useEffect, useState } from "react";
import { Link } from "react-router";
import {
  Alert,
  Anchor,
  Badge,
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
  useConnectHarnessBackend,
  useHarnessStatus,
  useSaveHarnessConfig,
  useSaveHarnessToken,
  useStartHarnessDeviceAuth,
} from "@/apis/hooks/translation";
import api from "@/apis/raw";
import type { HarnessName } from "@/types/translation";
import styles from "./Translation.module.scss";

const MANAGED_SERVICES_GUIDE =
  "https://lavx.github.io/bazarr/guides/managed-services.html#ai-harness";

const HARNESS_TITLES: Record<HarnessName, { label: string; summary: string }> =
  {
    claude: {
      label: "Claude Code (claude -p)",
      summary:
        "Runs Claude Code in print mode with tools disabled using a setup-token from claude setup-token or an Anthropic API key.",
    },
    codex: {
      label: "Codex CLI (codex exec)",
      summary:
        "Runs OpenAI Codex CLI in read-only structured mode using ChatGPT device-code sign-in, auth.json, or a Codex API key.",
    },
    opencode: {
      label: "OpenCode (opencode run)",
      summary:
        "Runs OpenCode with all tools and plugins denied using OpenCode Zen free models, OpenCode Go, or a provider API key.",
    },
  };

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

const HarnessPanel: FunctionComponent = () => {
  const { data: status, isLoading, error, refetch } = useHarnessStatus(true);
  const saveConfig = useSaveHarnessConfig();
  const saveToken = useSaveHarnessToken();
  const startDevice = useStartHarnessDeviceAuth();
  const clearAuth = useClearHarnessAuth();
  const connect = useConnectHarnessBackend();

  const [extOpen, setExtOpen] = useState(false);
  const [extUrl, setExtUrl] = useState("");
  const [extToken, setExtToken] = useState("");

  const [claudeToken, setClaudeToken] = useState("");
  const [claudeModel, setClaudeModel] = useState("claude/sonnet");

  const [codexMode, setCodexMode] = useState<"device" | "manual">("device");
  const [codexManual, setCodexManual] = useState("");
  const [codexModel, setCodexModel] = useState("codex/gpt-5.4");
  const [deviceSession, setDeviceSession] = useState<{
    sessionId: string;
    url: string | null;
    code: string | null;
    state: "pending" | "complete" | "failed" | "expired";
  } | null>(null);

  const [opencodeKey, setOpencodeKey] = useState("");
  const [opencodeMode, setOpencodeMode] = useState<"zen" | "go" | "api_key">(
    "zen",
  );
  const [opencodeModel, setOpencodeModel] = useState("opencode/big-pickle");

  const [notice, setNotice] = useState<{
    tone: "teal" | "red";
    text: string;
  } | null>(null);

  useEffect(() => {
    if (status?.external_url !== undefined) {
      setExtUrl(status.external_url);
    }
    if (status?.harnesses.claude.connection?.model) {
      setClaudeModel(status.harnesses.claude.connection.model);
    }
    if (status?.harnesses.codex.connection?.model) {
      setCodexModel(status.harnesses.codex.connection.model);
    }
    if (status?.harnesses.opencode.connection?.model) {
      setOpencodeModel(status.harnesses.opencode.connection.model);
    }
  }, [status]);

  useEffect(() => {
    if (!deviceSession || deviceSession.state !== "pending") {
      return;
    }
    const timer = window.setInterval(() => {
      void api.translation
        .pollHarnessDeviceAuth("codex", deviceSession.sessionId)
        .then((res) => {
          if (res.status === "complete") {
            setDeviceSession({
              sessionId: res.session_id,
              url: res.verification_url,
              code: res.user_code,
              state: "complete",
            });
            setNotice({
              tone: "teal",
              text: "Codex CLI sign-in completed and saved encrypted on Bazarr+.",
            });
            void refetch();
          } else if (res.status === "failed" || res.status === "expired") {
            setDeviceSession((prev) =>
              prev ? { ...prev, state: res.status } : null,
            );
            setNotice({
              tone: "red",
              text: res.error || "Codex CLI device sign-in did not complete.",
            });
          } else if (res.verification_url || res.user_code) {
            setDeviceSession({
              sessionId: res.session_id,
              url: res.verification_url,
              code: res.user_code,
              state: "pending",
            });
          }
        })
        .catch(() => {
          // Transient poll errors retry cleanly on the next tick.
        });
    }, 2500);
    return () => window.clearInterval(timer);
  }, [deviceSession, refetch]);

  if (isLoading || error || !status) {
    return null;
  }

  const runSaveExternal = async () => {
    setNotice(null);
    try {
      await saveConfig.mutateAsync({
        external_url: extUrl,
        ...(extToken.trim() ? { external_token: extToken.trim() } : {}),
      });
      setExtToken("");
      setNotice({ tone: "teal", text: "AI Harness endpoint settings saved." });
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(err, "Could not save external AI Harness settings."),
      });
    }
  };

  const runSaveToken = async (
    harness: HarnessName,
    payload: Record<string, unknown>,
    onDone: () => void,
  ) => {
    setNotice(null);
    try {
      await saveToken.mutateAsync({ harness, body: payload });
      onDone();
      setNotice({
        tone: "teal",
        text: `Saved encrypted ${HARNESS_TITLES[harness].label} credentials.`,
      });
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(err, "Could not save credentials."),
      });
    }
  };

  const runStartDevice = async () => {
    setNotice(null);
    try {
      const res = await startDevice.mutateAsync("codex");
      setDeviceSession({
        sessionId: res.session_id,
        url: res.verification_url,
        code: res.user_code,
        state: res.status,
      });
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(err, "Could not start Codex device sign-in."),
      });
    }
  };

  const runConnect = async (harness: HarnessName, model: string) => {
    setNotice(null);
    try {
      await connect.mutateAsync({ harness, model });
      setNotice({
        tone: "teal",
        text: `Added ${model} to AI Subtitle Translator back ends.`,
      });
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(err, "Could not connect harness back end."),
      });
    }
  };

  const runClear = async (harness: HarnessName) => {
    setNotice(null);
    try {
      await clearAuth.mutateAsync(harness);
      if (harness === "codex") {
        setDeviceSession(null);
      }
      setNotice({
        tone: "teal",
        text: `Cleared saved ${HARNESS_TITLES[harness].label} credentials.`,
      });
    } catch (err) {
      setNotice({
        tone: "red",
        text: messageOf(err, "Could not clear credentials."),
      });
    }
  };

  let runtimeBadge = (
    <Badge color="gray" variant="light">
      Managed service not installed
    </Badge>
  );
  if (status.external_url) {
    runtimeBadge = (
      <Badge color="teal" variant="light">
        External harness configured
      </Badge>
    );
  } else if (status.managed_service_ready) {
    runtimeBadge = (
      <Badge color="teal" variant="light">
        Managed AI Harness ready
      </Badge>
    );
  } else if (!status.managed_containers_available) {
    runtimeBadge = (
      <Badge color="yellow" variant="light">
        Managed containers unavailable
      </Badge>
    );
  }

  return (
    <section className={styles.section} aria-label="CLI AI harnesses">
      <div className={styles.sectionHead}>
        <div>
          <Group gap="xs" align="center">
            <h3 className={styles.sectionTitle}>CLI AI harnesses</h3>
            {runtimeBadge}
          </Group>
          <p className={styles.sectionHint}>
            Run Claude Code (<code>claude -p</code>), Codex CLI (
            <code>codex exec</code>), or OpenCode inside the isolated AI Harness
            container. Subscription harnesses share the same rolling usage
            limits as interactive CLI sessions.{" "}
            <Anchor
              href={MANAGED_SERVICES_GUIDE}
              target="_blank"
              rel="noopener noreferrer"
              size="sm"
            >
              Managed Services guide
            </Anchor>
          </p>
        </div>
        <Group gap="xs">
          <Button
            size="xs"
            variant="default"
            onClick={() => setExtOpen((open) => !open)}
          >
            {extOpen ? "Hide external URL" : "External URL"}
          </Button>
          {!status.external_url && !status.managed_service_ready && (
            <Button
              component={Link}
              to="/plugin-hub?type=service"
              size="xs"
              variant="light"
            >
              Open Plugin Hub
            </Button>
          )}
        </Group>
      </div>

      {!status.ready && (
        <Alert color="blue" variant="light" mb="sm">
          {status.managed_containers_available ? (
            <>
              Install <strong>AI Harness</strong> in{" "}
              <Anchor component={Link} to="/plugin-hub?type=service">
                Plugin Hub
              </Anchor>{" "}
              or enter an External AI Harness URL below before running a
              translation test.
            </>
          ) : (
            <>
              Managed containers are unavailable (
              {status.managed_containers_reason || "Docker socket not enabled"}
              ). Run the harness container manually and set its address under{" "}
              <strong>External URL</strong>, or see the{" "}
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

      {extOpen && (
        <Stack
          gap="xs"
          mb="md"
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
              style={{ flex: 2, minWidth: 220 }}
            />
            <PasswordInput
              label={
                status.has_external_token
                  ? "Bearer token (saved)"
                  : "Bearer token (optional)"
              }
              placeholder="Leave blank to keep unchanged"
              value={extToken}
              onChange={(e) => setExtToken(e.currentTarget.value)}
              style={{ flex: 1, minWidth: 180 }}
            />
            <Button
              size="sm"
              loading={saveConfig.isPending}
              onClick={() => void runSaveExternal()}
            >
              Save URL
            </Button>
            {status.has_external_token && (
              <Button
                size="sm"
                variant="subtle"
                color="red"
                loading={saveConfig.isPending}
                onClick={async () => {
                  setNotice(null);
                  try {
                    await saveConfig.mutateAsync({
                      external_url: extUrl,
                      clear_token: true,
                    });
                    setExtToken("");
                    setNotice({
                      tone: "teal",
                      text: "Cleared saved AI Harness bearer token.",
                    });
                  } catch (err) {
                    setNotice({
                      tone: "red",
                      text: messageOf(
                        err,
                        "Could not clear external bearer token.",
                      ),
                    });
                  }
                }}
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
          mb="sm"
          withCloseButton
          onClose={() => setNotice(null)}
        >
          {notice.text}
        </Alert>
      )}

      <Stack gap="md">
        {/* Claude Code */}
        <Stack
          gap="xs"
          p="sm"
          style={{
            borderTop: "1px solid var(--mantine-color-default-border)",
          }}
        >
          <Group justify="space-between" wrap="wrap">
            <div>
              <Group gap="xs">
                <Text fw={600} size="sm">
                  {HARNESS_TITLES.claude.label}
                </Text>
                <Badge
                  size="xs"
                  color={
                    status.harnesses.claude.authenticated ? "teal" : "gray"
                  }
                >
                  {status.harnesses.claude.authenticated
                    ? `Signed in (${status.harnesses.claude.method})`
                    : "Not signed in"}
                </Badge>
              </Group>
              <Text size="xs" c="dimmed">
                {HARNESS_TITLES.claude.summary}
              </Text>
            </div>
            {status.harnesses.claude.connection && (
              <Badge size="xs" variant="outline">
                Connected: {status.harnesses.claude.connection.model}
              </Badge>
            )}
          </Group>
          <Group align="flex-end" gap="xs" wrap="wrap">
            <PasswordInput
              label="Claude setup-token or Anthropic API key"
              placeholder="sk-ant-oat01-... or sk-ant-api03-..."
              value={claudeToken}
              onChange={(e) => setClaudeToken(e.currentTarget.value)}
              style={{ flex: 2, minWidth: 220 }}
            />
            <Select
              label="Model"
              data={status.harnesses.claude.models.map((m) => ({
                value: m.id,
                label: m.label,
              }))}
              value={claudeModel}
              onChange={(val) => val && setClaudeModel(val)}
              style={{ minWidth: 200 }}
            />
            <Button
              size="sm"
              variant="default"
              loading={saveToken.isPending}
              disabled={!claudeToken.trim()}
              onClick={() =>
                void runSaveToken("claude", { token: claudeToken.trim() }, () =>
                  setClaudeToken(""),
                )
              }
            >
              Save key
            </Button>
            <Button
              size="sm"
              loading={connect.isPending}
              disabled={!status.harnesses.claude.authenticated}
              onClick={() => void runConnect("claude", claudeModel)}
            >
              Add to back ends
            </Button>
            {status.harnesses.claude.authenticated && (
              <Button
                size="sm"
                variant="subtle"
                color="red"
                loading={clearAuth.isPending}
                onClick={() => void runClear("claude")}
              >
                Clear
              </Button>
            )}
          </Group>
        </Stack>

        {/* Codex CLI */}
        <Stack
          gap="xs"
          p="sm"
          style={{
            borderTop: "1px solid var(--mantine-color-default-border)",
          }}
        >
          <Group justify="space-between" wrap="wrap">
            <div>
              <Group gap="xs">
                <Text fw={600} size="sm">
                  {HARNESS_TITLES.codex.label}
                </Text>
                <Badge
                  size="xs"
                  color={status.harnesses.codex.authenticated ? "teal" : "gray"}
                >
                  {status.harnesses.codex.authenticated
                    ? `Signed in (${status.harnesses.codex.method})`
                    : "Not signed in"}
                </Badge>
              </Group>
              <Text size="xs" c="dimmed">
                {HARNESS_TITLES.codex.summary}
              </Text>
            </div>
            <Group gap="xs">
              {status.harnesses.codex.connection && (
                <Badge size="xs" variant="outline">
                  Connected: {status.harnesses.codex.connection.model}
                </Badge>
              )}
              <Button
                size="xs"
                variant="subtle"
                onClick={() =>
                  setCodexMode((m) => (m === "device" ? "manual" : "device"))
                }
              >
                {codexMode === "device"
                  ? "Paste auth.json / API key instead"
                  : "Use device sign-in instead"}
              </Button>
            </Group>
          </Group>

          {codexMode === "device" ? (
            <Group align="flex-end" gap="xs" wrap="wrap">
              <Button
                size="sm"
                variant="default"
                loading={startDevice.isPending}
                disabled={!status.ready}
                onClick={() => void runStartDevice()}
              >
                Sign in with ChatGPT
              </Button>
              <Select
                label="Model"
                data={status.harnesses.codex.models.map((m) => ({
                  value: m.id,
                  label: m.label,
                }))}
                value={codexModel}
                onChange={(val) => val && setCodexModel(val)}
                style={{ minWidth: 200 }}
              />
              <Button
                size="sm"
                loading={connect.isPending}
                disabled={!status.harnesses.codex.authenticated}
                onClick={() => void runConnect("codex", codexModel)}
              >
                Add to back ends
              </Button>
              {status.harnesses.codex.authenticated && (
                <Button
                  size="sm"
                  variant="subtle"
                  color="red"
                  loading={clearAuth.isPending}
                  onClick={() => void runClear("codex")}
                >
                  Clear
                </Button>
              )}
            </Group>
          ) : (
            <Group align="flex-end" gap="xs" wrap="wrap">
              <Textarea
                label="Paste auth.json contents or CODEX_API_KEY"
                placeholder='{"OPENAI_API_KEY": "..."} or sk-...'
                minRows={2}
                value={codexManual}
                onChange={(e) => setCodexManual(e.currentTarget.value)}
                style={{ flex: 2, minWidth: 220 }}
              />
              <Select
                label="Model"
                data={status.harnesses.codex.models.map((m) => ({
                  value: m.id,
                  label: m.label,
                }))}
                value={codexModel}
                onChange={(val) => val && setCodexModel(val)}
                style={{ minWidth: 200 }}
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
                  void runSaveToken("codex", body, () => setCodexManual(""));
                }}
              >
                Save auth
              </Button>
              <Button
                size="sm"
                loading={connect.isPending}
                disabled={!status.harnesses.codex.authenticated}
                onClick={() => void runConnect("codex", codexModel)}
              >
                Add to back ends
              </Button>
              {status.harnesses.codex.authenticated && (
                <Button
                  size="sm"
                  variant="subtle"
                  color="red"
                  loading={clearAuth.isPending}
                  onClick={() => void runClear("codex")}
                >
                  Clear
                </Button>
              )}
            </Group>
          )}

          {deviceSession && deviceSession.state === "pending" && (
            <Alert color="blue" variant="light">
              Open{" "}
              {deviceSession.url ? (
                <Anchor
                  href={deviceSession.url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {deviceSession.url}
                </Anchor>
              ) : (
                "the verification link"
              )}{" "}
              and enter code{" "}
              <strong>{deviceSession.code || "pending..."}</strong>. Waiting for
              confirmation.
            </Alert>
          )}
        </Stack>

        {/* OpenCode */}
        <Stack
          gap="xs"
          p="sm"
          style={{
            borderTop: "1px solid var(--mantine-color-default-border)",
          }}
        >
          <Group justify="space-between" wrap="wrap">
            <div>
              <Group gap="xs">
                <Text fw={600} size="sm">
                  {HARNESS_TITLES.opencode.label}
                </Text>
                <Badge
                  size="xs"
                  color={
                    status.harnesses.opencode.authenticated ? "teal" : "gray"
                  }
                >
                  {status.harnesses.opencode.authenticated
                    ? `Signed in (${status.harnesses.opencode.method})`
                    : "Not signed in"}
                </Badge>
              </Group>
              <Text size="xs" c="dimmed">
                {HARNESS_TITLES.opencode.summary}
              </Text>
            </div>
            {status.harnesses.opencode.connection && (
              <Badge size="xs" variant="outline">
                Connected: {status.harnesses.opencode.connection.model}
              </Badge>
            )}
          </Group>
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
              style={{ flex: 2, minWidth: 180 }}
            />
            <Select
              label="Model"
              data={status.harnesses.opencode.models.map((m) => ({
                value: m.id,
                label: m.label,
              }))}
              value={opencodeModel}
              onChange={(val) => val && setOpencodeModel(val)}
              style={{ minWidth: 200 }}
            />
            <Button
              size="sm"
              variant="default"
              loading={saveToken.isPending}
              disabled={!opencodeKey.trim()}
              onClick={() =>
                void runSaveToken(
                  "opencode",
                  { api_key: opencodeKey.trim(), mode: opencodeMode },
                  () => setOpencodeKey(""),
                )
              }
            >
              Save key
            </Button>
            <Button
              size="sm"
              loading={connect.isPending}
              disabled={!status.harnesses.opencode.authenticated}
              onClick={() => void runConnect("opencode", opencodeModel)}
            >
              Add to back ends
            </Button>
            {status.harnesses.opencode.authenticated && (
              <Button
                size="sm"
                variant="subtle"
                color="red"
                loading={clearAuth.isPending}
                onClick={() => void runClear("opencode")}
              >
                Clear
              </Button>
            )}
          </Group>
        </Stack>
      </Stack>
    </section>
  );
};

export default HarnessPanel;

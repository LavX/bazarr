/* eslint-disable camelcase -- transport field names match backend API. */
import {
  FunctionComponent,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react";
import { Link } from "react-router";
import {
  Alert,
  Anchor,
  Autocomplete,
  Badge,
  Button,
  Container,
  Group,
  LoadingOverlay,
  NumberInput,
  PasswordInput,
  Select,
  Stack,
  Switch,
  Text,
  Textarea,
  TextInput,
  Title,
} from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import {
  faFloppyDisk,
  faPlug,
  faRotate,
  faVial,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useAppTitle } from "@/apis/hooks/site";
import {
  useSaveWhisperSettings,
  useTestWhisperConnection,
  useWhisperModels,
  useWhisperSettings,
} from "@/apis/hooks/whisper";
import type {
  WhisperApiMode,
  WhisperAudioFormat,
  WhisperConfig,
  WhisperModelOption,
  WhisperSavePayload,
  WhisperTestResult,
} from "@/apis/raw/whisper";
import { Message, Section } from "@/pages/Settings/components";

const DEFAULT_CONFIG: WhisperConfig = {
  api_mode: "whisper_asr",
  endpoint: "http://127.0.0.1:9000",
  model: "",
  audio_format: "flac",
  vad_filter: false,
  word_timestamps: false,
  temperature: 0,
  initial_prompt: "",
  ffmpeg_path: "ffmpeg",
  response_timeout_seconds: 30,
  transcription_timeout_seconds: 3600,
  pass_video_name: false,
};

const API_MODE_OPTIONS = [
  {
    value: "whisper_asr",
    label: "Whisper ASR Webservice / Subgen",
  },
  {
    value: "openai_compatible",
    label:
      "OpenAI-Compatible Audio API (Speaches, faster-whisper-server, Groq, OpenAI)",
  },
];

const AUDIO_FORMAT_OPTIONS = [
  { value: "flac", label: "FLAC (lossless, compact)" },
  { value: "wav", label: "WAV (uncompressed PCM)" },
  { value: "mp3", label: "MP3 (64 kbps mono)" },
  { value: "ogg", label: "OGG Opus (48 kbps mono)" },
];

const PRESET_MODELS: WhisperModelOption[] = [
  { value: "whisper-1", label: "whisper-1" },
  { value: "whisper-large-v3-turbo", label: "whisper-large-v3-turbo" },
  { value: "whisper-large-v3", label: "whisper-large-v3" },
  {
    value: "Systran/faster-whisper-large-v3",
    label: "Systran/faster-whisper-large-v3",
  },
  {
    value: "Systran/faster-whisper-medium",
    label: "Systran/faster-whisper-medium",
  },
  {
    value: "Systran/faster-whisper-small",
    label: "Systran/faster-whisper-small",
  },
  { value: "large-v3-turbo", label: "large-v3-turbo" },
  { value: "large-v3", label: "large-v3" },
  { value: "medium", label: "medium" },
  { value: "small", label: "small" },
  { value: "base", label: "base" },
  { value: "tiny", label: "tiny" },
];

function extractErrorMessage(error: unknown, fallback: string): string {
  if (error && typeof error === "object") {
    const resp = (error as { response?: { data?: { message?: unknown } } })
      .response;
    if (typeof resp?.data?.message === "string" && resp.data.message.trim()) {
      return resp.data.message;
    }
    if (
      "message" in error &&
      typeof (error as { message?: unknown }).message === "string"
    ) {
      const msg = (error as { message: string }).message;
      if (msg.trim()) {
        return msg;
      }
    }
  }
  return fallback;
}

const SettingsWhisperAIView: FunctionComponent = () => {
  const appTitle = useAppTitle();
  useDocumentTitle(`WhisperAI - ${appTitle}`);

  const { data, isLoading, isError, refetch } = useWhisperSettings();
  const saveMutation = useSaveWhisperSettings();
  const testMutation = useTestWhisperConnection();
  const modelsMutation = useWhisperModels();

  const [config, setConfig] = useState<WhisperConfig>(DEFAULT_CONFIG);
  const [apiKey, setApiKey] = useState("");
  const [clearApiKey, setClearApiKey] = useState(false);
  const [useFallback, setUseFallback] = useState(false);
  const [useFallbackSeries, setUseFallbackSeries] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [modelOptions, setModelOptions] =
    useState<WhisperModelOption[]>(PRESET_MODELS);
  const [testResult, setTestResult] = useState<WhisperTestResult | null>(null);
  const [testError, setTestError] = useState<string | null>(null);

  useEffect(() => {
    if (data && !dirty) {
      setConfig({ ...DEFAULT_CONFIG, ...data.config });
      setUseFallback(Boolean(data.use_whisper_fallback));
      setUseFallbackSeries(Boolean(data.use_whisper_fallback_series));
      setApiKey("");
      setClearApiKey(false);
    }
  }, [data, dirty]);

  const updateField = useCallback(
    <K extends keyof WhisperConfig>(key: K, value: WhisperConfig[K]) => {
      setConfig((prev) => ({ ...prev, [key]: value }));
      setDirty(true);
    },
    [],
  );

  const buildDraftPayload = useCallback((): WhisperSavePayload => {
    const payload: WhisperSavePayload = {
      config,
      use_whisper_fallback: useFallback,
      use_whisper_fallback_series: useFallbackSeries,
    };
    if (clearApiKey) {
      payload.clear_api_key = true;
    } else if (apiKey.trim()) {
      payload.api_key = apiKey.trim();
    }
    return payload;
  }, [apiKey, clearApiKey, config, useFallback, useFallbackSeries]);

  const handleSave = useCallback(() => {
    saveMutation.mutate(buildDraftPayload(), {
      onSuccess: () => {
        setDirty(false);
        setApiKey("");
        setClearApiKey(false);
        notifications.show({
          title: "WhisperAI Settings Saved",
          message: "Updated WhisperAI plugin configuration.",
          color: "green",
        });
      },
      onError: (error: unknown) => {
        notifications.show({
          title: "Could Not Save Settings",
          message: extractErrorMessage(
            error,
            "Failed to save WhisperAI settings.",
          ),
          color: "red",
        });
      },
    });
  }, [buildDraftPayload, saveMutation]);

  const handleTest = useCallback(() => {
    setTestResult(null);
    setTestError(null);
    testMutation.mutate(buildDraftPayload(), {
      onSuccess: (result) => {
        setTestResult(result);
      },
      onError: (error: unknown) => {
        setTestError(
          extractErrorMessage(error, "Could not connect to WhisperAI server."),
        );
      },
    });
  }, [buildDraftPayload, testMutation]);

  const handleFetchModels = useCallback(() => {
    modelsMutation.mutate(buildDraftPayload(), {
      onSuccess: (models) => {
        if (models.length > 0) {
          setModelOptions(models);
          notifications.show({
            title: "Models Updated",
            message: `Loaded ${models.length} model options.`,
            color: "green",
          });
        } else {
          notifications.show({
            title: "No Live Models Returned",
            message:
              "Using default Whisper model list. You can also type any custom model name.",
            color: "blue",
          });
        }
      },
      onError: (error: unknown) => {
        notifications.show({
          title: "Model Lookup Failed",
          message: extractErrorMessage(
            error,
            "Could not fetch models from server.",
          ),
          color: "red",
        });
      },
    });
  }, [buildDraftPayload, modelsMutation]);

  const autocompleteData = useMemo(
    () => Array.from(new Set(modelOptions.map((item) => item.value))),
    [modelOptions],
  );

  const isOpenAiMode = config.api_mode === "openai_compatible";

  if (!isLoading && data && !data.installed) {
    return (
      <Container size="md" py="xl">
        <Stack gap="md">
          <Title order={2}>WhisperAI</Title>
          <Alert color="blue" title="WhisperAI Plugin Not Installed">
            <Stack gap="xs">
              <Text size="sm">
                WhisperAI is provided as a Plugin Hub transcriber plugin.
                Install it from Plugin Hub to configure transcription settings,
                models, and automatic fallback.
              </Text>
              <Group>
                <Button
                  component={Link}
                  to="/plugin-hub?type=transcriber"
                  leftSection={<FontAwesomeIcon icon={faPlug} />}
                >
                  Open Plugin Hub
                </Button>
              </Group>
            </Stack>
          </Alert>
        </Stack>
      </Container>
    );
  }

  return (
    <Container fluid px="lg" py="md" pos="relative">
      <LoadingOverlay visible={isLoading} />
      <Stack gap="md" maw={900}>
        <Group justify="space-between" align="center" wrap="wrap">
          <Group gap="sm" align="center">
            <Title order={2}>WhisperAI</Title>
            {data?.version && (
              <Badge variant="light" color="blue">
                v{data.version}
              </Badge>
            )}
            {data && (
              <Badge
                variant="light"
                color={
                  data.available ? "green" : data.enabled ? "yellow" : "gray"
                }
              >
                {data.available
                  ? "Ready"
                  : data.enabled
                    ? "Needs Configuration"
                    : "Disabled"}
              </Badge>
            )}
          </Group>
          <Group gap="sm">
            <Anchor
              component={Link}
              to="/plugin-hub?type=transcriber"
              size="sm"
            >
              Manage in Plugin Hub
            </Anchor>
            <Button
              leftSection={<FontAwesomeIcon icon={faFloppyDisk} />}
              onClick={handleSave}
              loading={saveMutation.isPending}
              disabled={!dirty || saveMutation.isPending}
            >
              Save
            </Button>
          </Group>
        </Group>

        {isError && (
          <Alert color="red" title="Could Not Load WhisperAI Settings">
            <Group justify="space-between">
              <Text size="sm">Failed to load WhisperAI configuration.</Text>
              <Button size="xs" variant="light" onClick={() => void refetch()}>
                Retry
              </Button>
            </Group>
          </Alert>
        )}

        {data && !data.enabled && (
          <Alert color="yellow" title="Plugin Disabled">
            <Text size="sm">
              The WhisperAI plugin is currently switched off in Plugin Hub.
              Enable it there to run automatic fallback or on-demand
              transcriptions.
            </Text>
          </Alert>
        )}

        <Section header="Connection">
          <Select
            label="API Mode"
            data={API_MODE_OPTIONS}
            value={config.api_mode}
            onChange={(value) => {
              if (value === "whisper_asr" || value === "openai_compatible") {
                updateField("api_mode", value as WhisperApiMode);
              }
            }}
            allowDeselect={false}
          />
          <Message>
            Choose Whisper ASR Webservice / Subgen for servers exposing /asr and
            /detect-language, or OpenAI-Compatible Audio API for Speaches,
            faster-whisper-server, whisper.cpp, Groq, or OpenAI.
          </Message>

          <Group align="flex-end" gap="sm" wrap="nowrap">
            <TextInput
              style={{ flex: 1 }}
              label="Endpoint URL"
              placeholder={
                isOpenAiMode
                  ? "http://127.0.0.1:8000/v1"
                  : "http://127.0.0.1:9000"
              }
              value={config.endpoint}
              onChange={(event) =>
                updateField("endpoint", event.currentTarget.value)
              }
              required
            />
            <Button
              variant="default"
              leftSection={<FontAwesomeIcon icon={faVial} />}
              onClick={handleTest}
              loading={testMutation.isPending}
              disabled={!config.endpoint.trim()}
            >
              Test Connection
            </Button>
          </Group>
          <Message>
            Include the scheme and any reverse-proxy base path (for example
            http://127.0.0.1:9000 or https://whisper.example.com/v1).
          </Message>

          {testResult && (
            <Alert color="green" title={testResult.server}>
              <Stack gap={4}>
                <Text size="sm">{testResult.message}</Text>
                <Text size="xs" c="dimmed">
                  Latency: {testResult.latency_ms} ms
                  {testResult.ffmpeg_available
                    ? `, ffmpeg: ${testResult.ffmpeg_version ?? "available"}`
                    : ", ffmpeg: not found at configured path"}
                  {testResult.capabilities && testResult.capabilities.length > 0
                    ? `, detected params: ${testResult.capabilities.join(", ")}`
                    : ""}
                </Text>
              </Stack>
            </Alert>
          )}
          {testError && (
            <Alert color="red" title="Connection Test Failed">
              <Text size="sm">{testError}</Text>
            </Alert>
          )}

          <Group align="flex-end" gap="sm" wrap="nowrap">
            <PasswordInput
              style={{ flex: 1 }}
              label="API Key (Optional)"
              placeholder={
                data?.api_key_configured && !clearApiKey
                  ? "Stored securely (enter a new key to replace)"
                  : "Optional Bearer token"
              }
              value={apiKey}
              onChange={(event) => {
                setApiKey(event.currentTarget.value);
                setClearApiKey(false);
                setDirty(true);
              }}
            />
            {data?.api_key_configured && !clearApiKey && (
              <Button
                variant="default"
                onClick={() => {
                  setApiKey("");
                  setClearApiKey(true);
                  setDirty(true);
                }}
              >
                Clear Key
              </Button>
            )}
          </Group>
          <Message>
            {clearApiKey
              ? "Stored API key will be removed when you save."
              : "Encrypted at rest in Bazarr+. Sent as an Authorization Bearer header when configured."}
          </Message>
        </Section>

        <Section header="Model and Transcription">
          <Group align="flex-end" gap="sm" wrap="nowrap">
            <Autocomplete
              style={{ flex: 1 }}
              label="Model"
              placeholder={
                isOpenAiMode
                  ? "whisper-1 or Systran/faster-whisper-large-v3"
                  : "Leave blank for server default"
              }
              data={autocompleteData}
              value={config.model}
              onChange={(value) => updateField("model", value)}
            />
            <Button
              variant="default"
              leftSection={<FontAwesomeIcon icon={faRotate} />}
              onClick={handleFetchModels}
              loading={modelsMutation.isPending}
              disabled={!config.endpoint.trim()}
            >
              Fetch Models
            </Button>
          </Group>
          <Message>
            Pick a model reported by your server, choose a preset, or type any
            model identifier. Leave blank in Whisper ASR mode to let the server
            use its configured model.
          </Message>

          {isOpenAiMode && (
            <>
              <Select
                label="Audio Format"
                data={AUDIO_FORMAT_OPTIONS}
                value={config.audio_format}
                onChange={(value) => {
                  if (
                    value === "flac" ||
                    value === "wav" ||
                    value === "mp3" ||
                    value === "ogg"
                  ) {
                    updateField("audio_format", value as WhisperAudioFormat);
                  }
                }}
                allowDeselect={false}
              />
              <Message>
                FLAC is lossless and compact, keeping audio uploads well below
                cloud API size limits.
              </Message>

              <NumberInput
                label="Temperature"
                min={0}
                max={1}
                step={0.1}
                decimalScale={2}
                value={config.temperature}
                onChange={(value) =>
                  updateField(
                    "temperature",
                    typeof value === "number" ? value : 0,
                  )
                }
              />
              <Message>
                Lower values (0.0) produce the most deterministic timestamps and
                reduce hallucinations.
              </Message>
            </>
          )}

          {!isOpenAiMode && (
            <>
              <Switch
                label="Enable VAD Filter"
                checked={config.vad_filter}
                onChange={(event) =>
                  updateField("vad_filter", event.currentTarget.checked)
                }
              />
              <Message>
                Voice Activity Detection skips silence and music segments on
                faster-whisper / Whisper ASR servers to prevent repeated filler
                subtitles.
              </Message>

              <Switch
                label="Request Word Timestamps"
                checked={config.word_timestamps}
                onChange={(event) =>
                  updateField("word_timestamps", event.currentTarget.checked)
                }
              />
              <Message>
                Ask Whisper ASR for word-level timestamp refinement when the
                server supports it.
              </Message>
            </>
          )}

          <Textarea
            label="Initial Prompt (Optional)"
            placeholder="Optional glossary, character names, or punctuation style"
            rows={3}
            value={config.initial_prompt}
            onChange={(event) =>
              updateField("initial_prompt", event.currentTarget.value)
            }
          />
          <Message>
            Passed to Whisper as initial_prompt (Whisper ASR) or prompt
            (OpenAI-compatible) to guide spelling and terminology.
          </Message>
        </Section>

        <Section header="Audio Extraction and Timeouts">
          <TextInput
            label="ffmpeg Path"
            value={config.ffmpeg_path}
            onChange={(event) =>
              updateField("ffmpeg_path", event.currentTarget.value)
            }
            required
          />
          <Message>
            Executable name on PATH (default: ffmpeg) or full path to ffmpeg.
          </Message>

          <Group grow align="flex-start">
            <NumberInput
              label="Response Timeout (seconds)"
              min={1}
              max={3600}
              value={config.response_timeout_seconds}
              onChange={(value) =>
                updateField(
                  "response_timeout_seconds",
                  typeof value === "number" ? value : 30,
                )
              }
            />
            <NumberInput
              label="Transcription Timeout (seconds)"
              min={1}
              max={86400}
              value={config.transcription_timeout_seconds}
              onChange={(value) =>
                updateField(
                  "transcription_timeout_seconds",
                  typeof value === "number" ? value : 3600,
                )
              }
            />
          </Group>
          <Message>
            Response timeout applies to health checks and language detection;
            transcription timeout covers full audio extraction and decoding.
          </Message>

          {!isOpenAiMode && (
            <>
              <Switch
                label="Pass Video Filename to Whisper (for logging)"
                checked={config.pass_video_name}
                onChange={(event) =>
                  updateField("pass_video_name", event.currentTarget.checked)
                }
              />
              <Message>
                Sends the media file path as video_file to Subgen or Whisper ASR
                for server-side logging.
              </Message>
            </>
          )}
        </Section>

        <Section header="Automatic Fallback">
          <Switch
            label="Use WhisperAI as Fallback for Automated Searches"
            checked={useFallback}
            onChange={(event) => {
              setUseFallback(event.currentTarget.checked);
              setDirty(true);
            }}
          />
          <Message>
            When enabled, Bazarr+ falls back to WhisperAI transcription during
            automated missing-subtitle searches when no subtitle provider meets
            your minimum score. You can override this per series, episode,
            movie, or sports event, or trigger transcription on demand from any
            item page.
          </Message>

          {useFallback && (
            <>
              <Switch
                label="Use WhisperAI as Fallback for Single Series Searches"
                checked={useFallbackSeries}
                onChange={(event) => {
                  setUseFallbackSeries(event.currentTarget.checked);
                  setDirty(true);
                }}
              />
              <Message>
                Also allow WhisperAI fallback when running a search for a single
                series.
              </Message>
            </>
          )}
        </Section>
      </Stack>
    </Container>
  );
};

export default SettingsWhisperAIView;

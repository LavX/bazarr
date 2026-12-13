/* eslint-disable camelcase -- transport field names match backend API. */
import {
  FunctionComponent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link } from "react-router";
import {
  Alert,
  Anchor,
  Autocomplete,
  Badge,
  Button,
  Code,
  Container,
  CopyButton,
  Group,
  LoadingOverlay,
  NumberInput,
  PasswordInput,
  Progress,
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
  faCheck,
  faCopy,
  faDownload,
  faFloppyDisk,
  faPlug,
  faRotate,
  faTrash,
  faVial,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useAppTitle } from "@/apis/hooks/site";
import {
  useDeleteWhisperModel,
  useDownloadWhisperModel,
  usePrepareWhisperGpu,
  useSaveWhisperSettings,
  useTestWhisperConnection,
  useWhisperGpuStatus,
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
  api_mode: "local",
  endpoint: "",
  gpu_service_id: "",
  model: "large-v3-turbo-q5_0",
  custom_model_path: "",
  threads: 0,
  beam_size: 5,
  audio_format: "flac",
  vad_filter: true,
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
    value: "local",
    label: "Built-in Local Whisper (whisper.cpp, 99 languages)",
  },
  {
    value: "local_parakeet",
    label:
      "Built-in Parakeet TDT v3 (sherpa-onnx, Fastest CPU, 25 European languages)",
  },
  {
    value: "managed_gpu",
    label:
      "Managed GPU Container (NVIDIA CUDA / AMD & Intel Vulkan via Plugin Hub)",
  },
  {
    value: "whisper_asr",
    label: "External Whisper ASR Webservice / Subgen (GPU / Remote)",
  },
  {
    value: "openai_compatible",
    label:
      "External OpenAI-Compatible Audio API (Speaches, vLLM, Groq, OpenAI)",
  },
];

const CUDA_DEFAULT_MODEL = "deepdml/faster-whisper-large-v3-turbo-ct2";
const VULKAN_DEFAULT_MODEL = "handy-computer/whisper-large-v3-turbo-gguf";

const GPU_SERVICE_OPTIONS = [
  { value: "", label: "Automatic (use active GPU service plugin)" },
  {
    value: "whisper_gpu_cuda",
    label: "Whisper GPU (NVIDIA CUDA: Faster-Whisper Large-v3 / Turbo)",
  },
  {
    value: "whisper_gpu_vulkan",
    label: "Whisper GPU (AMD / Intel Vulkan: Whisper Turbo & Parakeet TDT v3)",
  },
];

const CUDA_GPU_PRESET_MODELS: WhisperModelOption[] = [
  {
    value: "deepdml/faster-whisper-large-v3-turbo-ct2",
    label:
      "deepdml/faster-whisper-large-v3-turbo-ct2 (Fast Turbo, transcribe only)",
  },
  {
    value: "Systran/faster-whisper-large-v3",
    label:
      "Systran/faster-whisper-large-v3 (Maximum accuracy, supports translate)",
  },
];

const VULKAN_GPU_PRESET_MODELS: WhisperModelOption[] = [
  {
    value: "handy-computer/whisper-large-v3-turbo-gguf",
    label:
      "handy-computer/whisper-large-v3-turbo-gguf (Whisper Large-v3-Turbo GGUF via transcribe.cpp Vulkan)",
  },
  {
    value: "handy-computer/parakeet-tdt-0.6b-v3-gguf",
    label:
      "handy-computer/parakeet-tdt-0.6b-v3-gguf (NVIDIA Parakeet TDT v3 GGUF, 25 European languages via transcribe.cpp Vulkan)",
  },
];

const CUDA_MODEL_IDS = new Set(CUDA_GPU_PRESET_MODELS.map((m) => m.value));
const VULKAN_MODEL_IDS = new Set(VULKAN_GPU_PRESET_MODELS.map((m) => m.value));

const AUDIO_FORMAT_OPTIONS = [
  { value: "flac", label: "FLAC (lossless, compact)" },
  { value: "wav", label: "WAV (uncompressed PCM)" },
  { value: "mp3", label: "MP3 (64 kbps mono)" },
  { value: "ogg", label: "OGG Opus (48 kbps mono)" },
];

const LOCAL_MODEL_FALLBACKS: WhisperModelOption[] = [
  {
    value: "large-v3-turbo-q5_0",
    label:
      "large-v3-turbo-q5_0 (~574 MB) - Recommended default: fast, near large-v3 accuracy (99 languages, transcribe only)",
  },
  {
    value: "large-v3-turbo-q8_0",
    label:
      "large-v3-turbo-q8_0 (~874 MB) - Near-lossless quantized Turbo (99 languages, transcribe only)",
  },
  {
    value: "large-v3-q5_0",
    label:
      "large-v3-q5_0 (~1.1 GB) - Maximum Whisper accuracy + supports audio-to-English translation",
  },
  {
    value: "medium-q5_0",
    label:
      "medium-q5_0 (~539 MB) - Compact option with audio-to-English translation",
  },
  {
    value: "small-q5_1",
    label: "small-q5_1 (~190 MB) - Low-RAM / weak CPU fallback",
  },
];

const PARAKEET_MODEL_FALLBACKS: WhisperModelOption[] = [
  {
    value: "parakeet-tdt-0.6b-v3-int8",
    label:
      "parakeet-tdt-0.6b-v3-int8 (~670 MB) - Fastest CPU (25 European languages, native word timestamps)",
  },
];

const REMOTE_PRESET_MODELS: WhisperModelOption[] = [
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

const LOCAL_FALLBACK_IDS = new Set(LOCAL_MODEL_FALLBACKS.map((m) => m.value));
const PARAKEET_FALLBACK_IDS = new Set(
  PARAKEET_MODEL_FALLBACKS.map((m) => m.value),
);
const REMOTE_PRESET_IDS = new Set(REMOTE_PRESET_MODELS.map((m) => m.value));

const MANAGED_GPU_GUIDE_URL =
  "https://lavx.github.io/bazarr/guides/managed-services.html#whisper-gpu";

const NVIDIA_CTK_FIX_COMMAND =
  "sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker";

const VULKAN_DRI_CHECK_COMMAND = "ls -l /dev/dri";

function GpuFixTip({ errorText }: { errorText: string }) {
  const isNvidiaToolkitError =
    /nvidia container toolkit|device driver.*nvidia|unknown runtime.*nvidia|nvidia-container-toolkit/i.test(
      errorText,
    );
  const isVulkanDriError =
    !isNvidiaToolkitError && /\/dev\/dri|vulkan/i.test(errorText);

  const command = isNvidiaToolkitError
    ? NVIDIA_CTK_FIX_COMMAND
    : isVulkanDriError
      ? VULKAN_DRI_CHECK_COMMAND
      : null;

  return (
    <Stack gap={6}>
      {isNvidiaToolkitError && (
        <Text size="xs">
          Fix on the Docker host (after installing{" "}
          <Code>nvidia-container-toolkit</Code>):
        </Text>
      )}
      {isVulkanDriError && (
        <Text size="xs">
          Verify DRM render nodes exist on the Docker host and ensure host Mesa
          Vulkan drivers are installed:
        </Text>
      )}
      {command && (
        <Group gap="xs" align="center" wrap="nowrap">
          <Code
            block
            style={{
              flex: 1,
              minWidth: 0,
              overflowX: "auto",
              whiteSpace: "pre",
            }}
          >
            {command}
          </Code>
          <CopyButton value={command} timeout={2000}>
            {({ copied, copy }) => (
              <Button
                size="xs"
                variant="default"
                onClick={copy}
                leftSection={
                  <FontAwesomeIcon icon={copied ? faCheck : faCopy} />
                }
              >
                {copied ? "Copied" : "Copy"}
              </Button>
            )}
          </CopyButton>
        </Group>
      )}
      <Group gap="md" wrap="wrap">
        <Anchor
          href={MANAGED_GPU_GUIDE_URL}
          target="_blank"
          rel="noopener noreferrer"
          size="xs"
        >
          GPU container setup guide
        </Anchor>
        {isNvidiaToolkitError && (
          <Anchor component={Link} to="/plugin-hub?type=service" size="xs">
            Install Whisper GPU (AMD / Intel Vulkan) in Plugin Hub
          </Anchor>
        )}
      </Group>
    </Stack>
  );
}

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

function formatModelSize(bytes: number | null | undefined): string {
  if (!bytes || bytes <= 0) {
    return "";
  }
  const mb = bytes / (1024 * 1024);
  if (mb >= 1024) {
    return `${(mb / 1024).toFixed(2)} GB`;
  }
  return `${Math.round(mb)} MB`;
}

const SettingsWhisperAIView: FunctionComponent = () => {
  const appTitle = useAppTitle();
  useDocumentTitle(`WhisperAI - ${appTitle}`);

  const { data, isLoading, isError, refetch } = useWhisperSettings();
  const saveMutation = useSaveWhisperSettings();
  const testMutation = useTestWhisperConnection();
  const modelsMutation = useWhisperModels();
  const downloadMutation = useDownloadWhisperModel();
  const deleteMutation = useDeleteWhisperModel();
  const prepareGpuMutation = usePrepareWhisperGpu();

  const [config, setConfig] = useState<WhisperConfig>(DEFAULT_CONFIG);
  const [apiKey, setApiKey] = useState("");
  const [clearApiKey, setClearApiKey] = useState(false);
  const [customModelUrl, setCustomModelUrl] = useState("");
  const [customModelName, setCustomModelName] = useState("");
  const [useFallback, setUseFallback] = useState(false);
  const [useFallbackSeries, setUseFallbackSeries] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [localModels, setLocalModels] = useState<WhisperModelOption[]>(
    LOCAL_MODEL_FALLBACKS,
  );
  const [parakeetModels, setParakeetModels] = useState<WhisperModelOption[]>(
    PARAKEET_MODEL_FALLBACKS,
  );
  const [remoteModels, setRemoteModels] =
    useState<WhisperModelOption[]>(REMOTE_PRESET_MODELS);
  const [gpuFetchedModels, setGpuFetchedModels] = useState<
    Record<string, WhisperModelOption[]>
  >({});
  const [testResult, setTestResult] = useState<WhisperTestResult | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [gpuPolling, setGpuPolling] = useState(false);
  const [downloadingTarget, setDownloadingTarget] = useState<
    "model" | "vad" | "custom" | null
  >(null);
  const loadedLocalModelsRef = useRef(false);
  const loadedParakeetModelsRef = useRef(false);
  const prevGpuPhaseRef = useRef<{ serviceId: string; phase: string }>({
    serviceId: "",
    phase: "idle",
  });

  useEffect(() => {
    if (data && !dirty) {
      setConfig({ ...DEFAULT_CONFIG, ...data.config });
      setUseFallback(Boolean(data.use_whisper_fallback));
      setUseFallbackSeries(Boolean(data.use_whisper_fallback_series));
      setApiKey("");
      setClearApiKey(false);
    }
  }, [data, dirty]);

  const isLocalWhisperMode = config.api_mode === "local";
  const isLocalParakeetMode = config.api_mode === "local_parakeet";
  const isLocalMode = isLocalWhisperMode || isLocalParakeetMode;
  const isManagedGpuMode = config.api_mode === "managed_gpu";
  const isOpenAiMode = config.api_mode === "openai_compatible";
  const transcriberInstalled = data?.transcriber_plugin_installed !== false;
  const nonGpuBlocked = !transcriberInstalled;

  const { data: liveGpuStatus } = useWhisperGpuStatus(
    config.gpu_service_id || undefined,
    Boolean(data?.installed && isManagedGpuMode),
    gpuPolling,
  );

  const gpuServices = useMemo(
    () => liveGpuStatus?.gpu_services ?? data?.gpu_services ?? [],
    [data?.gpu_services, liveGpuStatus?.gpu_services],
  );
  const managedContainersAvailable =
    liveGpuStatus?.managed_containers_available ??
    data?.managed_containers_available;
  const managedContainersReason =
    liveGpuStatus?.managed_containers_reason ??
    data?.managed_containers_reason ??
    "";

  const activeGpuService = useMemo(
    () =>
      gpuServices.find(
        (svc) =>
          svc.installed &&
          svc.enabled &&
          svc.active &&
          (!config.gpu_service_id || svc.id === config.gpu_service_id),
      ),
    [config.gpu_service_id, gpuServices],
  );
  const activeGpuServiceId = activeGpuService?.id ?? "";
  const effectiveGpuServiceId = config.gpu_service_id || activeGpuServiceId;
  const isVulkanGpu = effectiveGpuServiceId === "whisper_gpu_vulkan";
  const activeGpuPrepare = activeGpuService?.prepare;
  const activeGpuPhase = activeGpuPrepare?.phase ?? "idle";
  const isGpuBusy =
    activeGpuPhase === "pulling" ||
    activeGpuPhase === "starting" ||
    prepareGpuMutation.isPending;
  const gpuImageMissing =
    activeGpuService !== undefined &&
    activeGpuService.image_present === false &&
    activeGpuPhase !== "ready";

  const refreshLocalModels = useCallback(
    (targetMode: "local" | "local_parakeet" = "local") => {
      modelsMutation.mutate(
        { config: { ...config, api_mode: targetMode } },
        {
          onSuccess: (models) => {
            if (models.length > 0) {
              if (targetMode === "local_parakeet") {
                setParakeetModels(models);
              } else {
                setLocalModels(models);
              }
            }
          },
        },
      );
    },
    [config, modelsMutation],
  );

  useEffect(() => {
    if (
      data?.installed &&
      data?.active &&
      transcriberInstalled &&
      isLocalWhisperMode &&
      (dirty || data.config.api_mode === "local") &&
      !loadedLocalModelsRef.current
    ) {
      loadedLocalModelsRef.current = true;
      refreshLocalModels("local");
    }
  }, [
    data?.active,
    data?.config.api_mode,
    data?.installed,
    dirty,
    isLocalWhisperMode,
    refreshLocalModels,
    transcriberInstalled,
  ]);

  useEffect(() => {
    if (
      data?.installed &&
      data?.active &&
      transcriberInstalled &&
      isLocalParakeetMode &&
      (dirty || data.config.api_mode === "local_parakeet") &&
      !loadedParakeetModelsRef.current
    ) {
      loadedParakeetModelsRef.current = true;
      refreshLocalModels("local_parakeet");
    }
  }, [
    data?.active,
    data?.config.api_mode,
    data?.installed,
    dirty,
    isLocalParakeetMode,
    refreshLocalModels,
    transcriberInstalled,
  ]);

  const updateField = useCallback(
    <K extends keyof WhisperConfig>(key: K, value: WhisperConfig[K]) => {
      setConfig((prev) => ({ ...prev, [key]: value }));
      setDirty(true);
    },
    [],
  );

  const handleModeChange = useCallback(
    (value: string | null) => {
      if (
        value === "local" ||
        value === "local_parakeet" ||
        value === "managed_gpu" ||
        value === "whisper_asr" ||
        value === "openai_compatible"
      ) {
        const localModelIds = new Set([
          ...LOCAL_FALLBACK_IDS,
          ...localModels.map((m) => m.value),
        ]);
        const parakeetModelIds = new Set([
          ...PARAKEET_FALLBACK_IDS,
          ...parakeetModels.map((m) => m.value),
        ]);
        const firstActiveGpuId =
          gpuServices.find((svc) => svc.installed && svc.enabled && svc.active)
            ?.id ?? "";
        setConfig((prev) => {
          let nextModel = prev.model;
          const current = prev.model.trim();
          if (value === "local_parakeet") {
            if (!parakeetModelIds.has(current)) {
              nextModel = "parakeet-tdt-0.6b-v3-int8";
            }
          } else if (value === "local") {
            if (
              !current ||
              (!current.startsWith("custom/") && !localModelIds.has(current))
            ) {
              nextModel = "large-v3-turbo-q5_0";
            }
          } else if (value === "managed_gpu") {
            const targetGpuId = prev.gpu_service_id || firstActiveGpuId;
            const targetIsVulkan = targetGpuId === "whisper_gpu_vulkan";
            const fetchedForTarget = new Set(
              (gpuFetchedModels[targetGpuId] ?? []).map((m) => m.value),
            );
            const validGpuSet = targetIsVulkan
              ? new Set([...VULKAN_MODEL_IDS, ...fetchedForTarget])
              : new Set([...CUDA_MODEL_IDS, ...fetchedForTarget]);
            if (!validGpuSet.has(current)) {
              nextModel = targetIsVulkan
                ? VULKAN_DEFAULT_MODEL
                : CUDA_DEFAULT_MODEL;
            }
          } else if (
            !current ||
            current.startsWith("custom/") ||
            localModelIds.has(current) ||
            parakeetModelIds.has(current) ||
            VULKAN_MODEL_IDS.has(current) ||
            current.startsWith("handy-computer/")
          ) {
            nextModel = value === "openai_compatible" ? "whisper-1" : "";
          }
          return {
            ...prev,
            api_mode: value as WhisperApiMode,
            model: nextModel,
          };
        });
        setTestResult(null);
        setTestError(null);
        setGpuPolling(false);
        setDirty(true);
      }
    },
    [gpuFetchedModels, gpuServices, localModels, parakeetModels],
  );

  const handleGpuServiceChange = useCallback(
    (value: string | null) => {
      const nextServiceId = value ?? "";
      const resolvedServiceId =
        nextServiceId ||
        gpuServices.find((svc) => svc.installed && svc.enabled && svc.active)
          ?.id ||
        "";
      const targetIsVulkan = resolvedServiceId === "whisper_gpu_vulkan";
      const localModelIds = new Set([
        ...LOCAL_FALLBACK_IDS,
        ...localModels.map((m) => m.value),
      ]);
      const parakeetModelIds = new Set([
        ...PARAKEET_FALLBACK_IDS,
        ...parakeetModels.map((m) => m.value),
      ]);
      setConfig((prev) => {
        let nextModel = prev.model;
        const current = prev.model.trim();
        if (!current) {
          nextModel = targetIsVulkan
            ? VULKAN_DEFAULT_MODEL
            : CUDA_DEFAULT_MODEL;
        } else if (targetIsVulkan) {
          if (
            CUDA_MODEL_IDS.has(current) ||
            current.startsWith("deepdml/") ||
            current.startsWith("Systran/") ||
            current.startsWith("custom/") ||
            localModelIds.has(current) ||
            parakeetModelIds.has(current) ||
            (!VULKAN_MODEL_IDS.has(current) && REMOTE_PRESET_IDS.has(current))
          ) {
            nextModel = VULKAN_DEFAULT_MODEL;
          }
        } else if (
          VULKAN_MODEL_IDS.has(current) ||
          current.startsWith("handy-computer/") ||
          current.startsWith("custom/") ||
          localModelIds.has(current) ||
          parakeetModelIds.has(current) ||
          (!CUDA_MODEL_IDS.has(current) && REMOTE_PRESET_IDS.has(current))
        ) {
          nextModel = CUDA_DEFAULT_MODEL;
        }
        return {
          ...prev,
          gpu_service_id: nextServiceId,
          model: nextModel,
        };
      });
      setTestResult(null);
      setTestError(null);
      setGpuPolling(false);
      setDirty(true);
    },
    [gpuServices, localModels, parakeetModels],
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
        if (result.pending) {
          setGpuPolling(true);
          return;
        }
        setTestResult(result);
      },
      onError: (error: unknown) => {
        setTestError(
          extractErrorMessage(error, "WhisperAI verification failed."),
        );
      },
    });
  }, [buildDraftPayload, testMutation]);

  const handlePrepareGpu = useCallback(() => {
    if (!activeGpuService) {
      return;
    }
    setTestResult(null);
    setTestError(null);
    setGpuPolling(true);
    prepareGpuMutation.mutate(activeGpuService.id, {
      onError: (error: unknown) => {
        setGpuPolling(false);
        setTestError(
          extractErrorMessage(error, "Could not start GPU container setup."),
        );
      },
    });
  }, [activeGpuService, prepareGpuMutation]);

  useEffect(() => {
    const prev = prevGpuPhaseRef.current;
    prevGpuPhaseRef.current = {
      serviceId: activeGpuServiceId,
      phase: activeGpuPhase,
    };
    const sameService =
      prev.serviceId !== "" && prev.serviceId === activeGpuServiceId;
    if (
      sameService &&
      (prev.phase === "pulling" || prev.phase === "starting") &&
      activeGpuPhase === "ready"
    ) {
      setGpuPolling(false);
      handleTest();
    } else if (!isGpuBusy) {
      setGpuPolling(false);
    }
  }, [activeGpuPhase, activeGpuServiceId, handleTest, isGpuBusy]);

  const handleFetchRemoteModels = useCallback(() => {
    modelsMutation.mutate(buildDraftPayload(), {
      onSuccess: (models) => {
        if (models.length > 0) {
          if (isManagedGpuMode) {
            setGpuFetchedModels((prev) => ({
              ...prev,
              [effectiveGpuServiceId]: models,
            }));
          } else {
            setRemoteModels(models);
          }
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
  }, [
    buildDraftPayload,
    effectiveGpuServiceId,
    isManagedGpuMode,
    modelsMutation,
  ]);

  const handleDownloadModel = useCallback(() => {
    const targetModel = isLocalParakeetMode
      ? config.model || "parakeet-tdt-0.6b-v3-int8"
      : config.model || "large-v3-turbo-q5_0";
    const refreshTarget = isLocalParakeetMode ? "local_parakeet" : "local";
    setDownloadingTarget("model");
    downloadMutation.mutate(
      { model: targetModel, draft: buildDraftPayload() },
      {
        onSuccess: (res) => {
          notifications.show({
            title: "Model Downloaded",
            message: `Model "${res.model}" is ready${res.size_bytes ? ` (${formatModelSize(res.size_bytes)})` : ""}.`,
            color: "green",
          });
          refreshLocalModels(refreshTarget);
        },
        onError: (error: unknown) => {
          notifications.show({
            title: "Model Download Failed",
            message: extractErrorMessage(
              error,
              `Could not download model "${targetModel}".`,
            ),
            color: "red",
          });
        },
        onSettled: () => {
          setDownloadingTarget(null);
        },
      },
    );
  }, [
    buildDraftPayload,
    config.model,
    downloadMutation,
    isLocalParakeetMode,
    refreshLocalModels,
  ]);

  const handleDownloadCustomModel = useCallback(() => {
    const url = customModelUrl.trim();
    if (!url) {
      return;
    }
    setDownloadingTarget("custom");
    downloadMutation.mutate(
      {
        model: url,
        draft: buildDraftPayload(),
        customModelName: customModelName.trim() || undefined,
      },
      {
        onSuccess: (res) => {
          setCustomModelUrl("");
          setCustomModelName("");
          updateField("model", res.model);
          notifications.show({
            title: "Custom GGML Model Downloaded",
            message: `Downloaded "${res.model}"${res.size_bytes ? ` (${formatModelSize(res.size_bytes)})` : ""}. Save settings to activate it.`,
            color: "green",
          });
          refreshLocalModels();
        },
        onError: (error: unknown) => {
          notifications.show({
            title: "Custom Model Download Failed",
            message: extractErrorMessage(
              error,
              "Could not download custom GGML model from that URL.",
            ),
            color: "red",
          });
        },
        onSettled: () => {
          setDownloadingTarget(null);
        },
      },
    );
  }, [
    buildDraftPayload,
    customModelName,
    customModelUrl,
    downloadMutation,
    refreshLocalModels,
    updateField,
  ]);

  const handleDownloadVadModel = useCallback(() => {
    const vadModelId = isLocalParakeetMode ? "silero-vad-onnx" : "silero-vad";
    setDownloadingTarget("vad");
    downloadMutation.mutate(
      { model: vadModelId, draft: buildDraftPayload() },
      {
        onSuccess: (res) => {
          notifications.show({
            title: "Silero VAD Ready",
            message: `Downloaded Silero VAD model${res.size_bytes ? ` (${Math.round(res.size_bytes / 1024)} KB)` : ""}.`,
            color: "green",
          });
        },
        onError: (error: unknown) => {
          notifications.show({
            title: "Silero VAD Download Failed",
            message: extractErrorMessage(
              error,
              "Could not download Silero VAD model.",
            ),
            color: "red",
          });
        },
        onSettled: () => {
          setDownloadingTarget(null);
        },
      },
    );
  }, [buildDraftPayload, downloadMutation, isLocalParakeetMode]);

  const handleDeleteModel = useCallback(() => {
    const targetModel = isLocalParakeetMode
      ? config.model || "parakeet-tdt-0.6b-v3-int8"
      : config.model || "large-v3-turbo-q5_0";
    const refreshTarget = isLocalParakeetMode ? "local_parakeet" : "local";
    deleteMutation.mutate(
      { model: targetModel, draft: buildDraftPayload() },
      {
        onSuccess: () => {
          notifications.show({
            title: "Model Deleted",
            message: `Removed downloaded model "${targetModel}".`,
            color: "blue",
          });
          refreshLocalModels(refreshTarget);
        },
        onError: (error: unknown) => {
          notifications.show({
            title: "Could Not Delete Model",
            message: extractErrorMessage(
              error,
              `Could not delete model "${targetModel}".`,
            ),
            color: "red",
          });
        },
      },
    );
  }, [
    buildDraftPayload,
    config.model,
    deleteMutation,
    isLocalParakeetMode,
    refreshLocalModels,
  ]);

  const activeLocalModels = isLocalParakeetMode ? parakeetModels : localModels;
  const activeLocalModelValue = isLocalParakeetMode
    ? config.model || "parakeet-tdt-0.6b-v3-int8"
    : config.model || "large-v3-turbo-q5_0";

  const selectedLocalModel = useMemo(
    () => activeLocalModels.find((m) => m.value === activeLocalModelValue),
    [activeLocalModelValue, activeLocalModels],
  );

  const localSelectData = useMemo(
    () =>
      activeLocalModels.map((item) => ({
        value: item.value,
        label: item.label,
      })),
    [activeLocalModels],
  );

  const remoteAutocompleteData = useMemo(() => {
    if (!isManagedGpuMode) {
      return Array.from(new Set(remoteModels.map((item) => item.value)));
    }
    const presetModels =
      effectiveGpuServiceId === "whisper_gpu_vulkan"
        ? VULKAN_GPU_PRESET_MODELS
        : effectiveGpuServiceId === "whisper_gpu_cuda"
          ? CUDA_GPU_PRESET_MODELS
          : [...CUDA_GPU_PRESET_MODELS, ...VULKAN_GPU_PRESET_MODELS];
    const fetchedModels = gpuFetchedModels[effectiveGpuServiceId] ?? [];
    return Array.from(
      new Set([...presetModels, ...fetchedModels].map((item) => item.value)),
    );
  }, [effectiveGpuServiceId, gpuFetchedModels, isManagedGpuMode, remoteModels]);

  if (!isLoading && data && !data.installed) {
    return (
      <Container size="md" py="xl">
        <Stack gap="md">
          <Title order={2}>WhisperAI</Title>
          <Alert color="blue" title="WhisperAI Plugin Not Installed">
            <Stack gap="xs">
              <Text size="sm">
                Install the <strong>WhisperAI</strong> transcriber plugin from
                Plugin Hub to run Whisper or Parakeet locally inside Bazarr+ or
                connect to an external server, or install a standalone{" "}
                <strong>Whisper GPU</strong> service plugin (NVIDIA CUDA or AMD
                / Intel Vulkan) for GPU-accelerated container transcription.
              </Text>
              <Group gap="md" align="center" wrap="wrap">
                <Button
                  component={Link}
                  to="/plugin-hub?type=transcriber"
                  leftSection={<FontAwesomeIcon icon={faPlug} />}
                >
                  Open Plugin Hub
                </Button>
                <Anchor
                  component={Link}
                  to="/plugin-hub?type=service"
                  size="sm"
                >
                  Browse GPU service plugins
                </Anchor>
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
              to={
                transcriberInstalled
                  ? "/plugin-hub?tab=installed&type=transcriber"
                  : "/plugin-hub?tab=installed&type=service"
              }
              size="sm"
            >
              Manage in Plugin Hub
            </Anchor>
            <Button
              leftSection={<FontAwesomeIcon icon={faFloppyDisk} />}
              onClick={handleSave}
              loading={saveMutation.isPending}
              disabled={!dirty || saveMutation.isPending || nonGpuBlocked}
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
              {transcriberInstalled
                ? "The WhisperAI plugin is currently switched off in Plugin Hub. Enable it there to run automatic fallback or on-demand transcriptions."
                : "Your installed Whisper GPU service plugin is currently switched off in Plugin Hub. Enable it there to run automatic fallback or on-demand transcriptions."}
            </Text>
          </Alert>
        )}

        <Section header="Engine">
          <Group align="flex-end" gap="sm" wrap="nowrap">
            <Select
              style={{ flex: 1, minWidth: 0 }}
              label="Engine Mode"
              data={API_MODE_OPTIONS}
              value={config.api_mode}
              onChange={handleModeChange}
              allowDeselect={false}
            />
            {isLocalMode && (
              <Button
                variant="default"
                leftSection={<FontAwesomeIcon icon={faVial} />}
                onClick={handleTest}
                loading={testMutation.isPending}
                disabled={nonGpuBlocked || testMutation.isPending}
              >
                Test Local Engine
              </Button>
            )}
          </Group>
          <Message>
            {isLocalParakeetMode
              ? "Bazarr+ runs NVIDIA Parakeet TDT 0.6B v3 locally via sherpa-onnx (5x to 18x real-time on CPU, 25 European languages, native word timestamps). No separate container or endpoint is needed."
              : isLocalWhisperMode
                ? "Bazarr+ runs whisper.cpp locally inside the WhisperAI plugin worker (99 languages) and manages model downloads automatically. No separate container or endpoint is needed."
                : isManagedGpuMode
                  ? "Bazarr+ launches a GPU-accelerated managed container on demand via Plugin Hub (NVIDIA CUDA or AMD/Intel Vulkan) and automatically shuts it down when idle to free VRAM."
                  : "Connect to a remote GPU server (NVIDIA CUDA via speaches:latest-cuda or whisper-asr-webservice:latest-gpu, AMD/Intel via whisper.cpp Vulkan/ROCm/OpenVINO, or cloud APIs like Groq/OpenAI)."}
          </Message>

          {!transcriberInstalled && (
            <Alert color="blue" title="WhisperAI Plugin Required">
              <Stack gap="xs">
                <Text size="sm">
                  Install the WhisperAI plugin from Plugin Hub to run
                  transcription (including Managed GPU Container mode, local CPU
                  engines, and external Whisper servers).
                </Text>
                <Group>
                  <Button
                    size="xs"
                    variant="default"
                    component={Link}
                    to="/plugin-hub?type=transcriber"
                    leftSection={<FontAwesomeIcon icon={faPlug} />}
                  >
                    Open Plugin Hub
                  </Button>
                </Group>
              </Stack>
            </Alert>
          )}

          {isManagedGpuMode && (
            <>
              <Group align="flex-end" gap="sm" wrap="nowrap">
                <Select
                  style={{ flex: 1, minWidth: 0 }}
                  label="GPU Container Service"
                  data={GPU_SERVICE_OPTIONS}
                  value={config.gpu_service_id}
                  onChange={handleGpuServiceChange}
                  allowDeselect={false}
                />
                {gpuImageMissing || isGpuBusy ? (
                  <Button
                    variant="default"
                    leftSection={<FontAwesomeIcon icon={faDownload} />}
                    onClick={handlePrepareGpu}
                    loading={isGpuBusy}
                    disabled={
                      !activeGpuService ||
                      isGpuBusy ||
                      managedContainersAvailable === false
                    }
                  >
                    {activeGpuPhase === "pulling"
                      ? "Pulling Image..."
                      : activeGpuPhase === "starting"
                        ? "Starting Container..."
                        : "Pull & Start GPU Container"}
                  </Button>
                ) : (
                  <Button
                    variant="default"
                    leftSection={<FontAwesomeIcon icon={faVial} />}
                    onClick={handleTest}
                    loading={testMutation.isPending}
                    disabled={
                      nonGpuBlocked ||
                      testMutation.isPending ||
                      !activeGpuService ||
                      managedContainersAvailable === false
                    }
                  >
                    Test GPU Container
                  </Button>
                )}
              </Group>
              <Message>
                Select NVIDIA CUDA (Speaches with Faster-Whisper Large-v3 /
                Turbo) or AMD / Intel Vulkan (transcribe.cpp GGUF Whisper Turbo
                and Parakeet TDT v3 via /dev/dri).
              </Message>

              {managedContainersAvailable === false && (
                <Alert color="yellow" title="Managed Containers Unavailable">
                  <Stack gap="xs">
                    <Text size="sm">
                      {managedContainersReason ||
                        "Managed Docker containers are not available on this host. Enable BAZARR_MANAGED_CONTAINERS=true with Docker access to run GPU transcription containers."}
                    </Text>
                    <Group gap="md" align="center" wrap="wrap">
                      <Anchor
                        href={MANAGED_GPU_GUIDE_URL}
                        target="_blank"
                        rel="noopener noreferrer"
                        size="xs"
                      >
                        GPU container setup guide
                      </Anchor>
                    </Group>
                  </Stack>
                </Alert>
              )}

              {activeGpuService && (
                <Stack gap="xs">
                  <Group gap="xs" align="center" wrap="wrap">
                    <Text size="sm" fw={500}>
                      {activeGpuService.name}
                    </Text>
                    {activeGpuService.version && (
                      <Badge size="xs" variant="light" color="gray">
                        v{activeGpuService.version}
                      </Badge>
                    )}
                    <Badge
                      size="xs"
                      variant="light"
                      color={
                        managedContainersAvailable === false
                          ? "gray"
                          : activeGpuPhase === "ready"
                            ? "green"
                            : activeGpuPhase === "error"
                              ? "red"
                              : isGpuBusy
                                ? "blue"
                                : activeGpuService.image_present === true
                                  ? "teal"
                                  : activeGpuService.image_present === false
                                    ? "yellow"
                                    : "gray"
                      }
                    >
                      {managedContainersAvailable === false
                        ? "Host Unavailable"
                        : activeGpuPhase === "ready"
                          ? "Running and Ready"
                          : activeGpuPhase === "pulling"
                            ? "Pulling Image"
                            : activeGpuPhase === "starting"
                              ? "Starting Container"
                              : activeGpuPhase === "error"
                                ? "Setup Failed"
                                : activeGpuService.image_present === true
                                  ? "Image Cached"
                                  : activeGpuService.image_present === false
                                    ? "Image Not Pulled"
                                    : "Status Unknown"}
                    </Badge>
                  </Group>

                  {isGpuBusy && (
                    <Stack gap={4}>
                      <Progress.Root size="md">
                        <Progress.Section
                          value={
                            typeof activeGpuPrepare?.percent === "number" &&
                            activeGpuPrepare.percent > 0
                              ? activeGpuPrepare.percent
                              : 15
                          }
                          animated
                          striped
                          color="blue"
                          withAria={false}
                          role="progressbar"
                          aria-label="GPU container image download progress"
                          aria-valuemin={0}
                          aria-valuemax={100}
                          aria-valuenow={
                            typeof activeGpuPrepare?.percent === "number" &&
                            activeGpuPrepare.percent > 0
                              ? activeGpuPrepare.percent
                              : undefined
                          }
                          aria-valuetext={
                            activeGpuPrepare?.message ||
                            "Preparing GPU container"
                          }
                        />
                      </Progress.Root>
                      <Group
                        justify="space-between"
                        gap="xs"
                        role="status"
                        aria-live="polite"
                      >
                        <Text size="xs" c="dimmed">
                          {activeGpuPrepare?.message ||
                            "Pulling GPU container image (first-time download can take several minutes)..."}
                        </Text>
                        {activeGpuPrepare &&
                          activeGpuPrepare.layers_total > 0 && (
                            <Text size="xs" c="dimmed">
                              Layers: {activeGpuPrepare.layers_done}/
                              {activeGpuPrepare.layers_total}
                            </Text>
                          )}
                      </Group>
                    </Stack>
                  )}

                  {!isGpuBusy &&
                    gpuImageMissing &&
                    managedContainersAvailable !== false &&
                    activeGpuPhase !== "error" && (
                      <Text size="xs" c="dimmed">
                        The container image has not been downloaded to Docker
                        yet (~8.6 GB for NVIDIA CUDA, ~14.5 GB for Vulkan).
                        Click Pull &amp; Start GPU Container once to download
                        and start it with live progress.
                      </Text>
                    )}

                  {activeGpuPhase === "error" &&
                    activeGpuPrepare?.error &&
                    !testError &&
                    !testResult && (
                      <Alert color="red" title="GPU Container Setup Failed">
                        <Stack gap="xs">
                          <Text size="sm">{activeGpuPrepare.error}</Text>
                          <GpuFixTip errorText={activeGpuPrepare.error} />
                        </Stack>
                      </Alert>
                    )}
                </Stack>
              )}

              {!activeGpuService && (
                <Alert
                  color="yellow"
                  title="GPU Container Service Plugin Required"
                >
                  <Stack gap="xs">
                    <Text size="sm">
                      Install either Whisper GPU (NVIDIA CUDA) or Whisper GPU
                      (AMD / Intel Vulkan) from Plugin Hub to run managed GPU
                      transcription.
                    </Text>
                    <Group gap="md" align="center" wrap="wrap">
                      <Button
                        size="xs"
                        variant="default"
                        component={Link}
                        to="/plugin-hub?type=service"
                        leftSection={<FontAwesomeIcon icon={faPlug} />}
                      >
                        Open Plugin Hub Services
                      </Button>
                      <Anchor
                        href={MANAGED_GPU_GUIDE_URL}
                        target="_blank"
                        rel="noopener noreferrer"
                        size="xs"
                      >
                        GPU container setup guide
                      </Anchor>
                    </Group>
                  </Stack>
                </Alert>
              )}
            </>
          )}

          {!isLocalMode && !isManagedGpuMode && (
            <>
              <Group align="flex-end" gap="sm" wrap="nowrap">
                <TextInput
                  style={{ flex: 1, minWidth: 0 }}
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
                  disabled={nonGpuBlocked || !config.endpoint.trim()}
                >
                  Test Connection
                </Button>
              </Group>
              <Message>
                Include the scheme and any reverse-proxy base path (for example
                http://192.168.1.50:9000 or https://whisper.example.com/v1).
              </Message>

              <Group align="flex-end" gap="sm" wrap="nowrap">
                <PasswordInput
                  style={{ flex: 1, minWidth: 0 }}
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
            </>
          )}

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
            <Alert
              color="red"
              title={
                isLocalMode
                  ? "Local Engine Check Failed"
                  : isManagedGpuMode
                    ? "GPU Container Check Failed"
                    : "Connection Test Failed"
              }
            >
              <Stack gap="xs">
                <Text size="sm">{testError}</Text>
                {isManagedGpuMode && <GpuFixTip errorText={testError} />}
              </Stack>
            </Alert>
          )}
        </Section>

        <Section header="Model and Transcription">
          {isLocalMode ? (
            <>
              <Group align="flex-end" gap="sm" wrap="nowrap">
                <Select
                  style={{ flex: 1, minWidth: 0 }}
                  label={
                    isLocalParakeetMode ? "Parakeet Model" : "Whisper Model"
                  }
                  data={localSelectData}
                  value={activeLocalModelValue}
                  onChange={(value) => {
                    if (value) {
                      updateField("model", value);
                    }
                  }}
                  searchable
                  allowDeselect={false}
                />
                {selectedLocalModel?.downloaded ? (
                  <Button
                    variant="default"
                    color="red"
                    leftSection={<FontAwesomeIcon icon={faTrash} />}
                    onClick={handleDeleteModel}
                    loading={deleteMutation.isPending}
                    disabled={nonGpuBlocked || deleteMutation.isPending}
                  >
                    Delete Model
                  </Button>
                ) : (
                  <Button
                    variant="default"
                    leftSection={<FontAwesomeIcon icon={faDownload} />}
                    onClick={handleDownloadModel}
                    loading={
                      downloadMutation.isPending &&
                      downloadingTarget === "model"
                    }
                    disabled={nonGpuBlocked || downloadMutation.isPending}
                  >
                    Download Model
                  </Button>
                )}
              </Group>
              <Message>
                {selectedLocalModel?.downloaded
                  ? `Model "${selectedLocalModel.value}" is downloaded locally (${formatModelSize(selectedLocalModel.size_bytes)}) and ready for offline transcription.`
                  : "Models are stored persistently inside Bazarr+'s plugin folder. Click Download Model now or let Bazarr+ download it automatically on first transcription."}
              </Message>

              {isLocalWhisperMode &&
                activeLocalModelValue.startsWith("large-v3-turbo") &&
                !config.custom_model_path && (
                  <Message>
                    Note: large-v3-turbo is optimized for same-language
                    transcription and does not support direct audio-to-English
                    translation. Choose large-v3-q5_0 or medium-q5_0 if you need
                    direct translation, or pair Turbo with the AI Subtitle
                    Translator plugin.
                  </Message>
                )}

              {isLocalParakeetMode ? (
                <>
                  <NumberInput
                    label="CPU Threads (0 = Auto)"
                    min={0}
                    max={64}
                    value={config.threads}
                    onChange={(value) =>
                      updateField(
                        "threads",
                        typeof value === "number" ? value : 0,
                      )
                    }
                  />
                  <Message>
                    Supports 25 European languages (Bulgarian, Croatian, Czech,
                    Danish, Dutch, English, Estonian, Finnish, French, German,
                    Greek, Hungarian, Italian, Latvian, Lithuanian, Maltese,
                    Polish, Portuguese, Romanian, Russian, Slovak, Slovenian,
                    Spanish, Swedish, Ukrainian) with automatic language
                    detection and native word timestamps.
                  </Message>

                  <Switch
                    label="Enable Local Silero VAD"
                    checked={config.vad_filter}
                    onChange={(event) =>
                      updateField("vad_filter", event.currentTarget.checked)
                    }
                  />
                  <Message>
                    Segments long movies into clean speech chunks using Silero
                    VAD ONNX (silero_vad.onnx, ~644 KB, downloaded automatically
                    on first use) to skip music and silence while keeping RAM
                    usage low.
                  </Message>
                  {config.vad_filter && (
                    <Group>
                      <Button
                        size="xs"
                        variant="default"
                        leftSection={<FontAwesomeIcon icon={faDownload} />}
                        onClick={handleDownloadVadModel}
                        loading={
                          downloadMutation.isPending &&
                          downloadingTarget === "vad"
                        }
                        disabled={nonGpuBlocked || downloadMutation.isPending}
                      >
                        Pre-download Silero VAD ONNX (~644 KB)
                      </Button>
                    </Group>
                  )}
                </>
              ) : (
                <>
                  <Group grow align="flex-start">
                    <NumberInput
                      label="CPU Threads (0 = Auto)"
                      min={0}
                      max={64}
                      value={config.threads}
                      onChange={(value) =>
                        updateField(
                          "threads",
                          typeof value === "number" ? value : 0,
                        )
                      }
                    />
                    <NumberInput
                      label="Beam Size"
                      min={1}
                      max={10}
                      value={config.beam_size}
                      onChange={(value) =>
                        updateField(
                          "beam_size",
                          typeof value === "number" ? value : 5,
                        )
                      }
                    />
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
                  </Group>
                  <Message>
                    Leave CPU Threads at 0 for automatic sizing (up to 8
                    threads). Lower temperature (0.0) gives the most consistent
                    timestamps.
                  </Message>

                  <Switch
                    label="Enable Local Silero VAD"
                    checked={config.vad_filter}
                    onChange={(event) =>
                      updateField("vad_filter", event.currentTarget.checked)
                    }
                  />
                  <Message>
                    Uses whisper.cpp native Silero Voice Activity Detection
                    (ggml-silero-v5.1.2.bin, ~885 KB, downloaded automatically
                    on first use) to skip music and silence and prevent repeated
                    filler subtitles.
                  </Message>
                  {config.vad_filter && (
                    <Group>
                      <Button
                        size="xs"
                        variant="default"
                        leftSection={<FontAwesomeIcon icon={faDownload} />}
                        onClick={handleDownloadVadModel}
                        loading={
                          downloadMutation.isPending &&
                          downloadingTarget === "vad"
                        }
                        disabled={nonGpuBlocked || downloadMutation.isPending}
                      >
                        Pre-download Silero VAD (~885 KB)
                      </Button>
                    </Group>
                  )}

                  <Switch
                    label="Enable Token-Level Timestamps"
                    checked={config.word_timestamps}
                    onChange={(event) =>
                      updateField(
                        "word_timestamps",
                        event.currentTarget.checked,
                      )
                    }
                  />

                  <Group align="flex-end" gap="sm" wrap="nowrap">
                    <TextInput
                      style={{ flex: 2, minWidth: 0 }}
                      label="Download Custom GGML Model URL (Optional)"
                      placeholder="https://huggingface.co/.../resolve/main/ggml-distil-large-v3.bin"
                      value={customModelUrl}
                      onChange={(event) =>
                        setCustomModelUrl(event.currentTarget.value)
                      }
                    />
                    <TextInput
                      style={{ flex: 1, minWidth: 0 }}
                      label="Custom Name (Optional)"
                      placeholder="distil-large-v3"
                      value={customModelName}
                      onChange={(event) =>
                        setCustomModelName(event.currentTarget.value)
                      }
                    />
                    <Button
                      variant="default"
                      leftSection={<FontAwesomeIcon icon={faDownload} />}
                      onClick={handleDownloadCustomModel}
                      loading={
                        downloadMutation.isPending &&
                        downloadingTarget === "custom"
                      }
                      disabled={
                        nonGpuBlocked ||
                        downloadMutation.isPending ||
                        !customModelUrl.trim().startsWith("https://")
                      }
                    >
                      Download Custom
                    </Button>
                  </Group>
                  <Message>
                    Download any whisper.cpp GGML .bin model (such as
                    Distil-Whisper, Kotoba-Whisper, or community language
                    fine-tunes) directly into Bazarr+&apos;s plugin folder.
                    Downloaded custom models appear in the Whisper Model list
                    above.
                  </Message>

                  <TextInput
                    label="Custom Local GGML Model Path (Optional)"
                    placeholder="/path/to/ggml-custom-model.bin"
                    value={config.custom_model_path}
                    onChange={(event) =>
                      updateField(
                        "custom_model_path",
                        event.currentTarget.value,
                      )
                    }
                  />
                  <Message>
                    Optional path to an existing GGML .bin model file on disk.
                    When set, this overrides the Whisper Model selector above.
                  </Message>
                </>
              )}
            </>
          ) : (
            <>
              <Group align="flex-end" gap="sm" wrap="nowrap">
                <Autocomplete
                  style={{ flex: 1, minWidth: 0 }}
                  label="Model"
                  placeholder={
                    isManagedGpuMode
                      ? isVulkanGpu
                        ? "handy-computer/whisper-large-v3-turbo-gguf or handy-computer/parakeet-tdt-0.6b-v3-gguf"
                        : effectiveGpuServiceId === "whisper_gpu_cuda"
                          ? "deepdml/faster-whisper-large-v3-turbo-ct2 or Systran/faster-whisper-large-v3"
                          : "deepdml/faster-whisper-large-v3-turbo-ct2 or handy-computer/whisper-large-v3-turbo-gguf"
                      : isOpenAiMode
                        ? "whisper-1 or Systran/faster-whisper-large-v3"
                        : "Leave blank for server default"
                  }
                  data={remoteAutocompleteData}
                  value={config.model}
                  onChange={(value) => updateField("model", value)}
                />
                <Button
                  variant="default"
                  leftSection={<FontAwesomeIcon icon={faRotate} />}
                  onClick={handleFetchRemoteModels}
                  loading={modelsMutation.isPending}
                  disabled={
                    isManagedGpuMode
                      ? nonGpuBlocked ||
                        !activeGpuService ||
                        gpuImageMissing ||
                        isGpuBusy ||
                        managedContainersAvailable === false
                      : nonGpuBlocked || !config.endpoint.trim()
                  }
                >
                  Fetch Models
                </Button>
              </Group>
              <Message>
                {isManagedGpuMode
                  ? "Choose a GPU model preset or click Fetch Models to list models from your managed GPU container. NVIDIA CUDA runs Faster-Whisper Large-v3 / Turbo; AMD / Intel Vulkan runs transcribe.cpp GGUF Whisper Turbo and Parakeet TDT v3. Selected models download automatically on first use into a persistent cache volume."
                  : "Pick a model reported by your server, choose a preset, or type any model identifier. Leave blank in Whisper ASR mode to let the server use its configured model."}
              </Message>

              {(isOpenAiMode || isManagedGpuMode) && (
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
                        updateField(
                          "audio_format",
                          value as WhisperAudioFormat,
                        );
                      }
                    }}
                    allowDeselect={false}
                  />
                  <Message>
                    FLAC is lossless and compact, keeping audio uploads well
                    below cloud API size limits.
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

                  {isManagedGpuMode && (
                    <>
                      <Switch
                        label={
                          isVulkanGpu
                            ? "Enable Silero VAD Filter (Always On for Vulkan)"
                            : "Enable Silero VAD Filter"
                        }
                        checked={isVulkanGpu ? true : config.vad_filter}
                        disabled={isVulkanGpu}
                        onChange={(event) =>
                          updateField("vad_filter", event.currentTarget.checked)
                        }
                      />
                      <Message>
                        {isVulkanGpu
                          ? "The AMD / Intel Vulkan container (speaches-reloaded) always runs built-in Silero VAD v5 unconditionally to skip silence and music segments."
                          : "Uses the NVIDIA CUDA container's built-in Silero VAD (vad_filter) to skip silence and music segments, speeding up transcription and preventing repeated filler subtitles."}
                      </Message>
                    </>
                  )}
                </>
              )}

              {!isOpenAiMode && !isManagedGpuMode && (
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
                    faster-whisper / Whisper ASR servers to prevent repeated
                    filler subtitles.
                  </Message>

                  <Switch
                    label="Request Word Timestamps"
                    checked={config.word_timestamps}
                    onChange={(event) =>
                      updateField(
                        "word_timestamps",
                        event.currentTarget.checked,
                      )
                    }
                  />
                </>
              )}
            </>
          )}

          {!isLocalParakeetMode && (
            <>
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
                Guides Whisper spelling, terminology, and punctuation across
                local and external engines.
              </Message>
            </>
          )}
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

          {config.api_mode === "whisper_asr" && (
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

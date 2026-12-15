import { FunctionComponent, ReactNode, useState } from "react";
import { Link } from "react-router";
import {
  Alert,
  Anchor,
  Badge,
  Button,
  Code,
  CopyButton,
  Group,
  Progress,
  Select,
  Stack,
  Text,
} from "@mantine/core";
import {
  faCheck,
  faChevronDown,
  faChevronUp,
  faCopy,
  faDownload,
  faPlug,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import type {
  LinkedServiceInfo,
  LinkedServices,
  PluginFieldValue,
  PluginSettingsField,
} from "@/apis/raw/pluginSettings";
import { Message } from "@/pages/Settings/components";

interface ServicePickerFieldProps {
  field: PluginSettingsField;
  value: PluginFieldValue | undefined;
  onChange: (value: string) => void;
  linked: LinkedServices | undefined;
  activeService: LinkedServiceInfo | undefined;
  onPrepare: () => void;
  preparing: boolean;
  /** A test outcome is on screen, so an older setup error would only confuse. */
  suppressSetupError: boolean;
}

export function servicePhase(service: LinkedServiceInfo | undefined) {
  return service?.prepare?.phase ?? "idle";
}

export function isServiceBusy(service: LinkedServiceInfo | undefined) {
  const phase = servicePhase(service);
  return phase === "pulling" || phase === "starting";
}

export function isServiceImageMissing(service: LinkedServiceInfo | undefined) {
  return (
    service !== undefined &&
    service.image_present === false &&
    servicePhase(service) !== "ready"
  );
}

/** Renders a help tip, turning `backtick` spans into copyable code. */
export const HelpTip: FunctionComponent<{
  text: string;
  url?: string;
}> = ({ text, url }) => {
  const parts = text.split("`");
  const commands = parts.filter((_, idx) => idx % 2 === 1 && parts[idx]);
  const prose = parts
    .map((part, idx) => (idx % 2 === 1 ? null : part))
    .filter((part): part is string => part !== null)
    .join(" ")
    .replace(/\s+/g, " ")
    .trim();
  return (
    <Stack gap={6}>
      {prose && <Text size="xs">{prose}</Text>}
      {commands.map((command, idx) => (
        <Group key={`${idx}-${command}`} gap="xs" align="center" wrap="nowrap">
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
      ))}
      {url && <SetupGuideLink url={url} />}
    </Stack>
  );
};

const SetupGuideLink: FunctionComponent<{ url: string }> = ({ url }) => {
  // Only absolute http(s) links leave the app; anything else is not rendered as a link.
  if (!/^https?:\/\//i.test(url)) {
    return null;
  }
  return (
    <Anchor href={url} target="_blank" rel="noopener noreferrer" size="xs">
      Setup guide
    </Anchor>
  );
};

function statusBadge(
  service: LinkedServiceInfo,
  hostAvailable: boolean,
): { color: string; label: string } {
  const phase = servicePhase(service);
  if (!hostAvailable) {
    return { color: "gray", label: "Host Unavailable" };
  }
  switch (phase) {
    case "ready":
      return { color: "green", label: "Running and Ready" };
    case "pulling":
      return { color: "blue", label: "Pulling Image" };
    case "starting":
      return { color: "blue", label: "Starting Container" };
    case "error":
      return { color: "red", label: "Setup Failed" };
    default:
      break;
  }
  if (service.image_present === true) {
    return { color: "teal", label: "Image Cached" };
  }
  if (service.image_present === false) {
    return { color: "yellow", label: "Image Not Pulled" };
  }
  return { color: "gray", label: "Status Unknown" };
}

export const ServicePickerField: FunctionComponent<ServicePickerFieldProps> = ({
  field,
  value,
  onChange,
  linked,
  activeService,
  onPrepare,
  preparing,
  suppressSetupError,
}) => {
  const services = linked?.services ?? [];
  const hostAvailable = linked?.managed_containers_available !== false;
  const phase = servicePhase(activeService);
  const busy = isServiceBusy(activeService) || preparing;
  const imageMissing = isServiceImageMissing(activeService);
  const prepare = activeService?.prepare;
  const [helpOpen, setHelpOpen] = useState(false);

  const data: Array<{ value: string; label: string }> = [];
  const seen = new Set<string>();
  const push = (entry: { value: string; label: string }) => {
    if (!seen.has(entry.value)) {
      seen.add(entry.value);
      data.push(entry);
    }
  };
  if (!field.required) {
    push({ value: "", label: "Automatic (use the active service)" });
  }
  (field.options ?? []).forEach((option) =>
    push({ value: option.value, label: option.label }),
  );
  services.forEach((svc) => push({ value: svc.id, label: svc.name || svc.id }));

  const percent =
    typeof prepare?.percent === "number" && prepare.percent > 0
      ? prepare.percent
      : undefined;

  let progressNote: ReactNode = null;
  if (busy) {
    progressNote = (
      <Stack gap={4}>
        <Progress.Root size="md">
          <Progress.Section
            value={percent ?? 15}
            animated
            striped
            color="blue"
            withAria={false}
            role="progressbar"
            aria-label="Service image download progress"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={percent}
            aria-valuetext={prepare?.message || "Preparing service"}
          />
        </Progress.Root>
        <Group
          justify="space-between"
          gap="xs"
          role="status"
          aria-live="polite"
        >
          <Text size="xs" c="dimmed">
            {prepare?.message ||
              "Pulling the service image. The first download can take several minutes."}
          </Text>
          {prepare && prepare.layers_total > 0 && (
            <Text size="xs" c="dimmed">
              Layers: {prepare.layers_done}/{prepare.layers_total}
            </Text>
          )}
        </Group>
      </Stack>
    );
  }

  return (
    <Stack gap="xs">
      <Group align="flex-end" gap="sm" wrap="nowrap">
        <Select
          style={{ flex: 1, minWidth: 0 }}
          label={field.label}
          placeholder={field.placeholder}
          required={field.required}
          data={data}
          value={typeof value === "string" ? value : ""}
          onChange={(next) => onChange(next ?? "")}
          allowDeselect={false}
        />
        {(imageMissing || busy) && (
          <Button
            variant="default"
            leftSection={<FontAwesomeIcon icon={faDownload} />}
            onClick={onPrepare}
            loading={busy}
            disabled={!activeService || busy || !hostAvailable}
          >
            {phase === "pulling"
              ? "Pulling Image..."
              : phase === "starting"
                ? "Starting Container..."
                : "Pull and Start"}
          </Button>
        )}
      </Group>
      {field.description && <Message>{field.description}</Message>}

      {!hostAvailable && (
        <Alert color="yellow" title="Managed Containers Unavailable">
          <Stack gap="xs">
            <Text size="sm">
              {linked?.managed_containers_reason ||
                "Managed containers are not available on this host."}
            </Text>
            <SetupGuideLink url="https://lavx.github.io/bazarr/guides/managed-services.html" />
          </Stack>
        </Alert>
      )}

      {activeService && (
        <Stack gap="xs">
          <Group gap="xs" align="center" wrap="wrap">
            <Text size="sm" fw={500}>
              {activeService.name || activeService.id}
            </Text>
            {activeService.version && (
              <Badge size="xs" variant="light" color="gray">
                v{activeService.version}
              </Badge>
            )}
            {(() => {
              const badge = statusBadge(activeService, hostAvailable);
              return (
                <Badge size="xs" variant="light" color={badge.color}>
                  {badge.label}
                </Badge>
              );
            })()}
            {activeService.gpu_help && (
              <Button
                size="compact-xs"
                variant="subtle"
                aria-expanded={helpOpen}
                onClick={() => setHelpOpen((open) => !open)}
                rightSection={
                  <FontAwesomeIcon
                    icon={helpOpen ? faChevronUp : faChevronDown}
                    size="xs"
                  />
                }
              >
                Host setup help
              </Button>
            )}
            {activeService.help_url && (
              <SetupGuideLink url={activeService.help_url} />
            )}
          </Group>
          {activeService.gpu_help && helpOpen && (
            <Alert color="blue" variant="light" title="Host Setup">
              <HelpTip
                text={activeService.gpu_help}
                url={activeService.help_url}
              />
            </Alert>
          )}
          {progressNote}
          {!busy && imageMissing && hostAvailable && phase !== "error" && (
            <Message>
              The service image has not been downloaded yet. Pull and Start
              downloads and starts it once with live progress.
            </Message>
          )}
          {phase === "error" && prepare?.error && !suppressSetupError && (
            <Alert color="red" title="Service Setup Failed">
              <Stack gap="xs">
                <Text size="sm">{prepare.error}</Text>
                {(activeService.gpu_help || activeService.help_url) && (
                  <HelpTip
                    text={activeService.gpu_help ?? ""}
                    url={activeService.help_url}
                  />
                )}
              </Stack>
            </Alert>
          )}
        </Stack>
      )}

      {!activeService && (
        <Alert color="yellow" title="Service Plugin Required">
          <Stack gap="xs">
            <Text size="sm">
              Install and enable a matching service plugin from Plugin Hub to
              use this mode.
            </Text>
            <Group>
              <Button
                size="xs"
                variant="default"
                component={Link}
                to="/plugin-hub?type=service"
                leftSection={<FontAwesomeIcon icon={faPlug} />}
              >
                Open Plugin Hub Services
              </Button>
            </Group>
          </Stack>
        </Alert>
      )}
    </Stack>
  );
};

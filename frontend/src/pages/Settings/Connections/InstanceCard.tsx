import { FunctionComponent, ReactNode } from "react";
import {
  ActionIcon,
  Badge,
  Button,
  Code,
  Group,
  Menu,
  Stack,
  Switch,
  Text,
  ThemeIcon,
  Tooltip,
} from "@mantine/core";
import {
  faCircleCheck,
  faCircleInfo,
  faCircleXmark,
  faCopy,
  faEllipsisVertical,
  faKey,
  faPen,
  faPlugCircleBolt,
  faStar,
  faTrash,
  faTriangleExclamation,
  faXmark,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useTestArrInstanceById, useUpdateArrInstance } from "@/apis/hooks";
import type { ArrInstance } from "@/apis/raw/arrInstances";
import { useCopyText } from "@/utilities/clipboard";
import { ARR_META, buildHostUrl, buildWebhookUrl } from "./meta";
import styles from "./Connections.module.scss";

interface TestStatus {
  tone: "ok" | "warn" | "fail";
  icon: ReactNode;
  label: string;
  hint?: string;
}

interface Props {
  instance: ArrInstance;
  onEdit: (instance: ArrInstance) => void;
  onDelete: (instance: ArrInstance) => void;
}

const InstanceCard: FunctionComponent<Props> = ({
  instance,
  onEdit,
  onDelete,
}) => {
  const update = useUpdateArrInstance();
  const test = useTestArrInstanceById();
  const clipboard = useCopyText(1500);

  const meta = ARR_META[instance.kind];
  const host = buildHostUrl(instance);
  // Per-instance Connect webhook URL (#156): paste into this server's
  // Settings -> Connect (On Grab / On Import) so it triggers the right instance.
  const webhookUrl = buildWebhookUrl(instance);

  const runTest = () => {
    // Tests the saved instance with its stored key (decrypted server-side), so
    // a green result confirms reachability AND authentication without the key
    // ever reaching the browser.
    test.mutate({ id: instance.id });
  };

  let status: TestStatus | null = null;
  if (test.isError) {
    status = {
      tone: "fail",
      icon: <FontAwesomeIcon icon={faCircleXmark} />,
      label: "Test failed: could not reach the Bazarr API",
    };
  } else if (test.data) {
    if (test.data.ok) {
      const app = test.data.app_name ?? meta.label;
      status = {
        tone: "ok",
        icon: <FontAwesomeIcon icon={faCircleCheck} />,
        label: test.data.version
          ? `Connected: ${app} v${test.data.version}`
          : `Connected: ${app}`,
      };
    } else if (test.data.error === "unauthorized" && !instance.api_key_set) {
      status = {
        tone: "warn",
        icon: <FontAwesomeIcon icon={faTriangleExclamation} />,
        label: "No API key stored",
        hint: "This instance has no API key. Open Edit and enter one to authenticate.",
      };
    } else {
      status = {
        tone: "fail",
        icon: <FontAwesomeIcon icon={faCircleXmark} />,
        label:
          test.data.message ??
          test.data.error ??
          "The instance did not respond",
      };
    }
  }

  return (
    <div
      className={styles.card}
      data-default={instance.is_default || undefined}
      data-disabled={!instance.enabled || undefined}
    >
      <div className={styles.cardLayout}>
        <Group
          className={styles.dimmable}
          align="flex-start"
          gap="md"
          wrap="nowrap"
          style={{ flex: 1, minWidth: 0 }}
        >
          <ThemeIcon variant="light" color="brand" size={42} radius="md">
            <FontAwesomeIcon icon={meta.icon} />
          </ThemeIcon>
          <Stack gap={6} style={{ flex: 1, minWidth: 0 }}>
            <Group gap="xs" wrap="wrap">
              <Text
                fw={600}
                size="sm"
                style={{ overflowWrap: "anywhere", minWidth: 0 }}
              >
                {instance.name}
              </Text>
              {instance.display_name &&
                instance.display_name !== instance.name && (
                  <Text size="xs" c="dimmed">
                    ({instance.display_name})
                  </Text>
                )}
              {instance.is_default && (
                <Badge
                  size="xs"
                  variant="light"
                  color="brand"
                  leftSection={<FontAwesomeIcon icon={faStar} />}
                >
                  Default
                </Badge>
              )}
              {!instance.enabled && (
                <Badge size="xs" variant="light" color="gray">
                  Disabled
                </Badge>
              )}
            </Group>
            <Code style={{ width: "fit-content" }}>{host}</Code>
            <Group gap={8} wrap="wrap">
              <Text size="xs" c={instance.api_key_set ? "dimmed" : "orange"}>
                <FontAwesomeIcon icon={faKey} />{" "}
                {instance.api_key_set ? "Key stored" : "No API key"}
              </Text>
              <Text size="xs" c="dimmed">
                &middot;
              </Text>
              <Text size="xs" c="dimmed">
                Timeout {instance.http_timeout}s
              </Text>
              {instance.ssl && (
                <>
                  <Text size="xs" c="dimmed">
                    &middot;
                  </Text>
                  <Text size="xs" c="dimmed">
                    {instance.verify_ssl ? "SSL, verified" : "SSL, unverified"}
                  </Text>
                </>
              )}
            </Group>
            {webhookUrl !== null && (
              <Group gap={6} wrap="nowrap" style={{ minWidth: 0 }}>
                <Tooltip
                  label={`Optional: add this URL as a Connect webhook in ${instance.name}'s Settings → Connect (On Grab / On Import) so its grabs trigger this instance.`}
                  w={320}
                  multiline
                  withArrow
                >
                  <Text
                    size="xs"
                    c="dimmed"
                    tabIndex={0}
                    style={{ whiteSpace: "nowrap" }}
                  >
                    <FontAwesomeIcon icon={faPlugCircleBolt} /> Webhook
                  </Text>
                </Tooltip>
                <Code
                  style={{
                    minWidth: 0,
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  {webhookUrl}
                </Code>
                <Tooltip
                  label={clipboard.copied ? "Copied!" : "Copy webhook URL"}
                  withArrow
                >
                  <ActionIcon
                    size="xs"
                    variant="subtle"
                    color="gray"
                    aria-label="Copy webhook URL"
                    onClick={() => void clipboard.copy(webhookUrl)}
                  >
                    <FontAwesomeIcon
                      icon={clipboard.copied ? faCircleCheck : faCopy}
                    />
                  </ActionIcon>
                </Tooltip>
                <span
                  role="status"
                  aria-live="polite"
                  style={{
                    position: "absolute",
                    width: 1,
                    height: 1,
                    overflow: "hidden",
                    clipPath: "inset(50%)",
                  }}
                >
                  {clipboard.statusMessage}
                </span>
              </Group>
            )}
            {status && (
              <div className={styles.testResult} data-tone={status.tone}>
                {status.icon}
                <Text size="xs">{status.label}</Text>
                {status.hint && (
                  <Tooltip label={status.hint} w={300} multiline withArrow>
                    <span
                      tabIndex={0}
                      role="img"
                      aria-label={status.hint}
                      style={{ display: "inline-flex", alignItems: "center" }}
                    >
                      <FontAwesomeIcon icon={faCircleInfo} />
                    </span>
                  </Tooltip>
                )}
                <ActionIcon
                  size="xs"
                  variant="transparent"
                  color="gray"
                  aria-label="Dismiss test result"
                  onClick={() => test.reset()}
                >
                  <FontAwesomeIcon icon={faXmark} />
                </ActionIcon>
              </div>
            )}
          </Stack>
        </Group>

        <Group className={styles.cardActions} gap="xs" wrap="nowrap">
          <Tooltip
            label={instance.enabled ? "Disable instance" : "Enable instance"}
            withArrow
          >
            <Switch
              size="sm"
              checked={instance.enabled}
              disabled={update.isPending}
              aria-label={
                instance.enabled ? "Disable instance" : "Enable instance"
              }
              onChange={(event) =>
                update.mutate({
                  id: instance.id,
                  body: { enabled: event.currentTarget.checked },
                })
              }
            />
          </Tooltip>
          <Button
            type="button"
            size="xs"
            variant="light"
            leftSection={<FontAwesomeIcon icon={faPlugCircleBolt} />}
            loading={test.isPending}
            onClick={runTest}
          >
            Test
          </Button>
          <Button
            type="button"
            size="xs"
            variant="default"
            leftSection={<FontAwesomeIcon icon={faPen} />}
            onClick={() => onEdit(instance)}
          >
            Edit
          </Button>
          <Menu position="bottom-end" withArrow>
            <Menu.Target>
              <ActionIcon
                type="button"
                variant="subtle"
                color="gray"
                aria-label={`More actions for ${instance.name}`}
              >
                <FontAwesomeIcon icon={faEllipsisVertical} />
              </ActionIcon>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Item
                leftSection={<FontAwesomeIcon icon={faStar} />}
                disabled={instance.is_default}
                onClick={() =>
                  update.mutate({
                    id: instance.id,
                    body: { is_default: true },
                  })
                }
              >
                Set as default
              </Menu.Item>
              <Menu.Divider />
              <Menu.Item
                color="red"
                leftSection={<FontAwesomeIcon icon={faTrash} />}
                onClick={() => onDelete(instance)}
              >
                Delete
              </Menu.Item>
            </Menu.Dropdown>
          </Menu>
        </Group>
      </div>
    </div>
  );
};

export default InstanceCard;

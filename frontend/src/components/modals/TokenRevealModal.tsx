import { FunctionComponent } from "react";
import { Alert, Button, Code, Group, Modal, Stack } from "@mantine/core";
import { faCopy } from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useCopyText } from "@/utilities/clipboard";

export interface TokenRevealModalProps {
  token: string | null;
  onClose: () => void;
  // Freshly created/rotated keys are one-time secrets and warn they cannot be
  // retrieved again. The shared legacy token is re-viewable, so it skips that
  // warning and uses copy that reflects an existing, persistent secret.
  oneTime?: boolean;
  title?: string;
  warning?: string;
}

const TokenRevealModal: FunctionComponent<TokenRevealModalProps> = ({
  token,
  onClose,
  oneTime = true,
  title,
  warning,
}) => {
  const { copied, statusMessage, copy } = useCopyText();

  return (
    <Modal
      opened={token != null}
      onClose={onClose}
      title={
        title ?? (oneTime ? "Copy your API key" : "Legacy Default key token")
      }
    >
      <Stack gap="sm">
        <Alert color="yellow">
          {warning ??
            (oneTime
              ? "This key is shown only once. Copy it now and store it securely. You can rotate it later, but it cannot be retrieved again."
              : "This is the current shared token for the legacy Default key. Keep it secret. Anyone holding it can use the endpoint until you rotate it.")}
        </Alert>
        <Group gap="xs" wrap="nowrap">
          <Code style={{ flex: 1, overflowWrap: "anywhere" }}>{token}</Code>
          <Button
            size="xs"
            color={copied ? "teal" : "blue"}
            leftSection={<FontAwesomeIcon icon={faCopy} />}
            onClick={() => void copy(token ?? "")}
          >
            {copied ? "Copied" : "Copy"}
          </Button>
        </Group>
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
          {statusMessage}
        </span>
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            Done
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
};

export default TokenRevealModal;

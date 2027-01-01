import { FunctionComponent, useEffect, useState } from "react";
import { Link } from "react-router";
import {
  Alert,
  Badge,
  Button,
  Code,
  Drawer,
  Group,
  Loader,
  ScrollArea,
  Stack,
  Text,
} from "@mantine/core";
import {
  previewTargetId,
  subtitleInventoryApi,
  type SubtitleInventoryItem,
  type SubtitlePreviewResponse,
} from "@/apis/raw/subtitleInventory";
import { subtitleEditorUrl } from "@/pages/SubtitleEditor/editorScope";

interface SubtitlePreviewDrawerProps {
  item: SubtitleInventoryItem | null;
  onClose: () => void;
  onToggleTrust: (item: SubtitleInventoryItem) => void;
  onDelete: (item: SubtitleInventoryItem, exclude: boolean) => void;
  canWrite?: boolean;
  canManage?: boolean;
}

export const SubtitlePreviewDrawer: FunctionComponent<
  SubtitlePreviewDrawerProps
> = ({
  item,
  onClose,
  onToggleTrust,
  onDelete,
  canWrite = true,
  canManage = true,
}) => {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [preview, setPreview] = useState<SubtitlePreviewResponse | null>(null);

  useEffect(() => {
    if (!item || item.is_embedded) {
      setPreview(null);
      setError(null);
      setLoading(false);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    setPreview(null);
    subtitleInventoryApi
      .previewContent(item)
      .then((res) => {
        if (!cancelled) {
          setPreview(res);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setError("Could not load subtitle content from disk.");
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [item]);

  const editorLink = item
    ? subtitleEditorUrl(
        canWrite ? "edit" : "preview",
        item.media_type,
        previewTargetId(item),
        item.language_raw,
        {
          arrInstanceId: item.arr_instance_id,
          subtitlesPath: item.subtitles_path,
        },
      )
    : "#";

  return (
    <Drawer
      opened={item !== null}
      onClose={onClose}
      position="right"
      size="lg"
      title={item ? item.filename : "Subtitle preview"}
    >
      {item && (
        <Stack gap="sm">
          <Group gap="xs" wrap="wrap">
            <Badge variant="light">{item.language_raw.toUpperCase()}</Badge>
            {item.provider && <Badge variant="outline">{item.provider}</Badge>}
            <Badge variant="light" color="gray">
              {item.origin.replace(/_/g, " ")}
            </Badge>
            {item.trusted && (
              <Badge variant="light" color="teal">
                Trusted
              </Badge>
            )}
          </Group>

          <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
            {item.subtitles_path}
          </Text>

          {item.scan && item.scan.verdict !== "clean" && (
            <Alert
              color={item.scan.verdict === "flagged" ? "orange" : "yellow"}
              variant="light"
              title={`MT scan: ${item.scan.verdict}`}
            >
              <Stack gap={4}>
                {item.scan.signals.length > 0 && (
                  <Text size="xs">Signals: {item.scan.signals.join(", ")}</Text>
                )}
                {item.scan.sample_lines.length > 0 && (
                  <Code block>{item.scan.sample_lines.join("\n")}</Code>
                )}
              </Stack>
            </Alert>
          )}

          <Group gap="xs" wrap="wrap">
            {!item.is_embedded && (
              <Button
                component={Link}
                to={editorLink}
                size="compact-xs"
                variant="light"
              >
                {canWrite ? "Open in Editor" : "Open Preview"}
              </Button>
            )}
            {canWrite && (
              <Button
                size="compact-xs"
                variant="light"
                color={item.trusted ? "gray" : "teal"}
                onClick={() => onToggleTrust(item)}
              >
                {item.trusted ? "Remove Trust" : "Trust"}
              </Button>
            )}
            {canManage && !item.is_embedded && (
              <>
                <Button
                  size="compact-xs"
                  variant="light"
                  color="red"
                  onClick={() => onDelete(item, false)}
                >
                  Delete
                </Button>
                <Button
                  size="compact-xs"
                  variant="subtle"
                  color="red"
                  onClick={() => onDelete(item, true)}
                >
                  Delete &amp; Exclude
                </Button>
              </>
            )}
          </Group>

          {item.is_embedded ? (
            <Text size="sm" c="dimmed">
              Embedded subtitle tracks live inside the media container. Open the
              media item page to extract or inspect this track.
            </Text>
          ) : loading ? (
            <Group justify="center" py="lg">
              <Loader size="sm" />
            </Group>
          ) : error ? (
            <Alert color="red" variant="light">
              <Text size="xs">{error}</Text>
            </Alert>
          ) : preview ? (
            <ScrollArea h={420} offsetScrollbars>
              <Code block style={{ whiteSpace: "pre-wrap" }}>
                {preview.content}
              </Code>
            </ScrollArea>
          ) : null}
        </Stack>
      )}
    </Drawer>
  );
};

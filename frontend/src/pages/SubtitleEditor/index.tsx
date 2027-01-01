import { useMemo } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import {
  Alert,
  Anchor,
  Badge,
  Breadcrumbs,
  Center,
  Group,
  Loader,
  Stack,
  Text,
} from "@mantine/core";
import { useSubtitleContent } from "@/apis/hooks/subtitles";
import CueTable from "./CueTable";
import {
  editorBreadcrumb,
  readEditorCodec,
  readEditorSource,
  readEditorStreamIndex,
  readEditorSubtitlesPath,
} from "./editorScope";
import { getParser } from "./parsers";
import type { ParseResult, SubtitleFormat } from "./types";

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
  return (bytes / (1024 * 1024)).toFixed(1) + " MB";
}

export default function SubtitleEditor() {
  const { mediaType, mediaId, language } = useParams();
  const [searchParams] = useSearchParams();
  const rawArrInstanceId = searchParams.get("arr_instance_id");
  const arrInstanceId =
    rawArrInstanceId === null ? undefined : Number(rawArrInstanceId);
  // ?source=embedded shows the track inside the video, read into the cache;
  // nothing is written next to the video. The row's codec picks between two
  // text tracks that share a language key.
  const source = readEditorSource(searchParams);
  const codec = readEditorCodec(searchParams);
  const streamIndex = readEditorStreamIndex(searchParams);
  const subtitlesPath = readEditorSubtitlesPath(searchParams);

  const {
    data: rawData,
    isLoading,
    error,
  } = useSubtitleContent(
    mediaType,
    mediaId ? Number(mediaId) : undefined,
    language,
    Number.isNaN(arrInstanceId) ? undefined : arrInstanceId,
    source,
    codec,
    undefined,
    streamIndex,
    subtitlesPath,
  );

  const data = rawData?.data;

  const parseResult = useMemo<ParseResult | null>(() => {
    if (!data) return null;
    try {
      return getParser(data.format as SubtitleFormat).parse(data.content);
    } catch {
      return null;
    }
  }, [data]);

  if (isLoading) {
    return (
      <Center style={{ height: "100%" }}>
        <Loader />
      </Center>
    );
  }

  if (error) {
    return (
      <Alert color="red" title="Error" m="md">
        {error.message || "Failed to load subtitle content"}
      </Alert>
    );
  }

  if (data && !parseResult) {
    return (
      <Alert color="red" title="Parse Error" m="md">
        Failed to parse subtitle file
      </Alert>
    );
  }

  if (!data || !parseResult) {
    return null;
  }

  const { listPath, listLabel, detailPath } = editorBreadcrumb(
    mediaType,
    data.mediaId,
    Number.isNaN(arrInstanceId) ? undefined : arrInstanceId,
  );

  return (
    <Stack gap="sm" style={{ height: "100%", padding: "0" }}>
      <Group justify="space-between" px="md" pt="xs">
        <nav aria-label="Breadcrumb">
          <Breadcrumbs>
            <Anchor component={Link} to={listPath}>
              {listLabel}
            </Anchor>
            {data.mediaTitle && detailPath && (
              <Anchor component={Link} to={detailPath}>
                {data.mediaTitle}
              </Anchor>
            )}
            <Text aria-current="page">Subtitle Viewer</Text>
          </Breadcrumbs>
        </nav>
        <Group gap="xs">
          {data.source === "embedded" && (
            <Badge variant="light" color="teal" size="sm">
              Embedded track
            </Badge>
          )}
          <Badge variant="light" size="sm">
            {data.format.toUpperCase()}
          </Badge>
          {data.language && (
            <Badge variant="light" color="teal" size="sm">
              {data.language}
            </Badge>
          )}
          <Badge variant="outline" color="gray" size="sm">
            {data.encoding}
          </Badge>
          <Text size="xs" c="var(--bz-text-tertiary)">
            {parseResult.cues.length} cues
          </Text>
          <Text size="xs" c="var(--bz-text-tertiary)">
            {formatFileSize(data.size)}
          </Text>
        </Group>
      </Group>
      <div
        style={{
          flex: 1,
          minHeight: 0,
          display: "flex",
          padding: "0 var(--mantine-spacing-md) var(--mantine-spacing-md)",
        }}
      >
        <CueTable cues={parseResult.cues} />
      </div>
    </Stack>
  );
}

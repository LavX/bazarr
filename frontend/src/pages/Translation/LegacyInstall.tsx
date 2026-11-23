import { useState } from "react";
import { Link } from "react-router";
import { Alert, Button, Group, Stack, Text } from "@mantine/core";
import { useFreshState } from "@/apis/hooks/translation";
import api from "@/apis/raw";
import { withInlineErrors } from "@/apis/raw/inlineWrites";
import { PluginConsent } from "@/components/plugin-consent";
import { reasonOf } from "@/components/plugin-consent/refusal";
import type { TranslationEngine } from "@/types/translation";

type Install = NonNullable<TranslationEngine["legacy_install"]>;
type Connection = Install["connections"][number];

export default function LegacyInstall({ install }: { install: Install }) {
  const [review, setReview] = useState<Connection | null>(null);
  const [problem, setProblem] = useState("");
  const [saving, setSaving] = useState(false);
  const fresh = useFreshState();
  const offer = install.offer;
  const retryAt = install.retry_at
    ? new Date(install.retry_at * 1000).toLocaleString()
    : null;

  const decline = async (row: Connection) => {
    setProblem("");
    setSaving(true);
    try {
      await withInlineErrors(() =>
        api.translation.declineLegacyInstall(row.id, row.revision),
      );
      await fresh();
    } catch (error) {
      setProblem(reasonOf(error) || "The install choice could not be saved.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Stack gap="xs">
      <Text fw={600}>Back ends from your previous settings</Text>
      {!offer && (
        <Text size="sm">
          The cached official catalog has no verified AI translator release
          available. Refresh the Plugin Hub catalog to check again.
        </Text>
      )}
      {problem && <Alert color="red">{problem}</Alert>}
      {install.connections.map((row) => {
        const name = row.backend_type === "gemini" ? "Gemini" : "OpenRouter";
        return (
          <Group key={row.id}>
            <Text size="sm">{name}</Text>
            {row.pending ? (
              <Text size="sm">
                {retryAt
                  ? `Install approved. Restart Bazarr+ at or after ${retryAt} to retry.`
                  : "Install approved. Restart Bazarr+ to continue."}
              </Text>
            ) : (
              offer &&
              row.can_install && (
                <Button
                  size="compact-xs"
                  variant="light"
                  disabled={saving}
                  onClick={() => setReview(row)}
                >
                  Review install for {name}
                </Button>
              )
            )}
            {offer && !row.can_install && (
              <Text size="sm">
                Check this back end&apos;s settings and key in{" "}
                <Link to="/settings/translator">AI Translator settings</Link>{" "}
                before installing.
              </Text>
            )}
            {row.can_decline && (
              <Button
                size="compact-xs"
                variant="subtle"
                disabled={saving}
                onClick={() => void decline(row)}
              >
                {row.pending
                  ? `Cancel install for ${name}`
                  : `Skip install for ${name}`}
              </Button>
            )}
          </Group>
        );
      })}
      <PluginConsent
        target={
          offer && review
            ? {
                action: "install",
                pluginId: offer.plugin_id,
                source: offer.source,
                version: offer.version,
                name: offer.name,
              }
            : null
        }
        onClose={() => setReview(null)}
        onInstall={async (digest) => {
          if (!review) return;
          await withInlineErrors(() =>
            api.translation.reviewLegacyInstall(
              review.id,
              review.revision,
              digest,
            ),
          );
          void fresh().catch(() => undefined);
        }}
      />
    </Stack>
  );
}

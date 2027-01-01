import React, { FunctionComponent } from "react";
import { Link } from "react-router";
import {
  Anchor,
  Button,
  Code,
  Group,
  Space,
  Table,
  Text as MantineText,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { range } from "lodash";
import { useLapseTestMutation, useSystemStatus } from "@/apis/hooks";
import { useGatedAction } from "@/components/modals/PasswordConfirmModal";
import {
  Check,
  CollapseBox,
  Layout,
  Message,
  MultiSelector,
  Number,
  Section,
  Selector,
  Slider,
  Text,
} from "@/pages/Settings/components";
import { useSettingValue } from "@/pages/Settings/utilities/hooks";
import {
  SubzeroColorModification,
  SubzeroModification,
} from "@/pages/Settings/utilities/modifications";
import {
  adaptiveSearchingDelayOption,
  adaptiveSearchingDeltaOption,
  adaptiveSearchingMaxAgeOption,
  colorOptions,
  embeddedSubtitlesParserOption,
  folderOptions,
  hiExtensionOptions,
  providerOptions,
  syncEngineOptions,
  syncMaxOffsetSecondsOptions,
  syncOutputModeOptions,
} from "./options";

interface CommandOption {
  option: string;
  description: string;
}

const commandOptions: CommandOption[] = [
  {
    option: "directory",
    description: "Full path of the episode file parent directory",
  },
  {
    option: "episode",
    description: "Full path of the episode file",
  },
  {
    option: "episode_name",
    description:
      "Filename of the episode without parent directory or extension",
  },
  {
    option: "subtitles",
    description: "Full path of the subtitles file",
  },
  {
    option: "subtitles_language",
    description: "Language of the subtitles file (may include HI or forced)",
  },
  {
    option: "subtitles_language_code2",
    description:
      "2-letter ISO-639 language code of the subtitles language (may include :hi or :forced)",
  },
  {
    option: "subtitles_language_code2_dot",
    description:
      "2-letter ISO-639 language code of the subtitles language (same as previous but with dot separator instead of colon)",
  },
  {
    option: "subtitles_language_code3",
    description:
      "3-letter ISO-639 language code of the subtitles language (may include :hi or :forced)",
  },
  {
    option: "subtitles_language_code3_dot",
    description:
      "3-letter ISO-639 language code of the subtitles language (same as previous but with dot separator instead of colon)",
  },
  {
    option: "episode_language",
    description: "Audio language of the episode file",
  },
  {
    option: "episode_language_code2",
    description: "2-letter ISO-639 language code of the episode audio language",
  },
  {
    option: "episode_language_code3",
    description: "3-letter ISO-639 language code of the episode audio language",
  },
  {
    option: "score",
    description: "Score of the subtitle file",
  },
  {
    option: "subtitle_id",
    description: "Provider ID of the subtitle file",
  },
  {
    option: "provider",
    description: "Provider of the subtitle file",
  },
  {
    option: "uploader",
    description: "Uploader of the subtitle file",
  },
  {
    option: "release_info",
    description: "Release info for the subtitle file",
  },
  {
    option: "series_id",
    description: "Sonarr series ID (Empty if movie)",
  },
  {
    option: "episode_id",
    description: "Sonarr episode ID or Radarr movie ID",
  },
];

const commandOptionElements: React.JSX.Element[] = commandOptions.map(
  (op, idx) => (
    <Table.Tr key={idx}>
      <Table.Td>
        <Code>{op.option}</Code>
      </Table.Td>
      <Table.Td>{op.description}</Table.Td>
    </Table.Tr>
  ),
);

const LapseTestButton: FunctionComponent = () => {
  const testLapse = useLapseTestMutation();
  const runGated = useGatedAction();
  const url = useSettingValue<string>("settings-subsync-lapse_url");
  const path = useSettingValue<string>("settings-subsync-lapse_path");

  const handleTest = () => {
    void runGated(async () => {
      try {
        const result = await testLapse.mutateAsync({
          url: url ?? "",
          path: path ?? "",
        });
        notifications.show({
          title: result.success ? "Connection successful" : "Connection failed",
          message: result.message,
          color: result.success ? "green" : "red",
        });
      } catch {
        notifications.show({
          title: "Connection test failed",
          message: "Could not test LAPSE",
          color: "red",
        });
      }
    }, "test the LAPSE connection");
  };

  return (
    <Group gap="md" align="center">
      <Button
        onClick={handleTest}
        loading={testLapse.isPending}
        size="sm"
        variant="light"
      >
        Test Connection
      </Button>
      <Anchor
        href="https://github.com/Schwponaco-org/lapse/blob/main/docs/bazarr.md"
        target="_blank"
        rel="noopener noreferrer"
        size="sm"
      >
        Installing LAPSE for Bazarr
      </Anchor>
    </Group>
  );
};

function formatLapseAvailability(
  availability: System.Status["lapse_availability"],
): string | null {
  if (!availability) {
    return null;
  }
  if (availability.available) {
    if (availability.mode === "remote") {
      return `LAPSE service configured: ${availability.target}`;
    }
    return `LAPSE executable detected: ${availability.target}`;
  }
  return (
    availability.reason ||
    "LAPSE is not detected locally. Configure a LAPSE URL or executable path below."
  );
}

const SettingsSubtitlesView: FunctionComponent = () => {
  const { data: status } = useSystemStatus();
  const lapseStatusText = formatLapseAvailability(status?.lapse_availability);

  return (
    <Layout name="Subtitles">
      <Section header="Per-instance overrides">
        <Message>
          These settings apply to every Sonarr and Radarr instance by default.
          To override post-processing, subtitle modifications, or
          synchronization for a specific instance, edit that instance under{" "}
          <Anchor component={Link} to="/settings/connections">
            Settings &gt; Connections
          </Anchor>
          .
        </Message>
      </Section>
      <Section header="Subtitle File Options">
        <Selector
          label="Subtitle Folder"
          options={folderOptions}
          settingKey="settings-general-subfolder"
        ></Selector>
        <Message>
          Choose the folder you wish to store/read the subtitles.
        </Message>
        <CollapseBox
          settingKey="settings-general-subfolder"
          on={(k) => k !== "" && k !== "current"}
        >
          <Text
            label="Custom Subtitles Folder"
            settingKey="settings-general-subfolder_custom"
          ></Text>
        </CollapseBox>
        <Selector
          label="Hearing-impaired subtitles extension"
          options={hiExtensionOptions}
          settingKey="settings-general-hi_extension"
          allowDeselect={false}
        ></Selector>
        <Message>
          What file extension to use when saving hearing-impaired subtitles to
          disk (e.g., video.en.sdh.srt).
        </Message>
        <Check
          label="Save Subtitles With M.49 Region Language Tags"
          settingKey="settings-general-use_m49_language_tag"
        ></Check>
        <Message>
          Write subtitles with UN M.49 region tags where one is mapped, for
          example es-419 instead of es-MX for Latin American Spanish. Applies to
          subtitles saved after this is enabled; existing files are not renamed.
        </Message>
        <Check
          label="Encode Subtitles To UTF-8"
          settingKey="settings-general-utf8_encode"
        ></Check>
        <Message>
          Re-encode downloaded subtitles to UTF-8. Should be left enabled in
          most cases.
        </Message>
        <Check
          label="Change Subtitle File Permission After Download (chmod)"
          settingKey="settings-general-chmod_enabled"
        ></Check>
        <CollapseBox indent settingKey="settings-general-chmod_enabled">
          <Text placeholder="0777" settingKey="settings-general-chmod"></Text>
          <Message>
            Must be a 4 digit octal number. Only for non-Windows systems.
          </Message>
        </CollapseBox>
      </Section>
      <Section header="Embedded Subtitles Handling">
        <Check
          label="Treat Embedded Subtitles as Downloaded"
          settingKey="settings-general-use_embedded_subs"
        ></Check>
        <Message>
          Treat embedded subtitles in media files as already downloaded when
          determining missing ones.
        </Message>
        <CollapseBox indent settingKey="settings-general-use_embedded_subs">
          <Selector
            settingKey="settings-general-embedded_subtitles_parser"
            settingOptions={{
              onSaved: (v) => (v === undefined ? "ffprobe" : v),
            }}
            options={embeddedSubtitlesParserOption}
          ></Selector>
          <Message>Embedded Subtitles video parser.</Message>
          <Check
            label="Ignore Embedded PGS Subtitles"
            settingKey="settings-general-ignore_pgs_subs"
          ></Check>
          <Message>
            Ignore PGS Subtitles when detecting embedded subtitles.
          </Message>
          <Check
            label="Ignore Embedded VobSub Subtitles"
            settingKey="settings-general-ignore_vobsub_subs"
          ></Check>
          <Message>
            Ignore VobSub Subtitles when detecting embedded subtitles.
          </Message>
          <Check
            label="Ignore Embedded ASS Subtitles"
            settingKey="settings-general-ignore_ass_subs"
          ></Check>
          <Message>
            Ignore ASS Subtitles when detecting embedded subtitles.
          </Message>
          <Check
            label="Show Only Desired Languages"
            settingKey="settings-general-embedded_subs_show_desired"
          ></Check>
          <Message>
            Hide Embedded Subtitles for languages that are not currently
            desired.
          </Message>
          <Text
            label="OCR Language Packs Folder"
            placeholder="tessdata in the config folder"
            settingKey="settings-ocr-tessdata_dir"
          ></Text>
          <Message>
            OCR to text downloads the Tesseract language pack it needs into this
            folder the first time it reads a language. Leave it empty to use the
            tessdata folder in the config folder. Without internet access, put
            the pack (for example hun.traineddata from tessdata_fast 4.1.0) here
            yourself.
          </Message>
        </CollapseBox>
      </Section>
      <Section header="Release Type Mismatch">
        <Check
          label="Notify About Release Type Mismatches"
          settingKey="settings-general-detect_release_type_mismatch"
        ></Check>
        <Message>
          For smaller subtitle communities an episode or movie is often only
          ever synchronised to one release type, so a search for the release you
          have comes back empty even though a good subtitle exists for another
          one. When that happens, Bazarr sends a notification and flags the item
          in the Wanted list. It only looks at the candidates the search already
          found, so it never queries a provider of its own, and it reports a
          given item once instead of on every scheduled pass. Nothing is
          blocklisted and nothing is re-downloaded automatically. Disabled by
          default.
        </Message>
      </Section>
      <Section header="Local Subtitle Score">
        <Number
          label="Local subtitle score (%)"
          settingKey="settings-general-local_subtitle_score"
          min={0}
          max={100}
          step={1}
        />
        <Message>
          Score from 0 to 100 for subtitles that have no provider score: files a
          disk scan finds next to a video, and subtitles uploaded by hand. 0
          keeps the current behaviour.
        </Message>
      </Section>
      <Section header="Upgrading Subtitles">
        <Check
          label="Upgrade Previously Downloaded Subtitles"
          settingKey="settings-general-upgrade_subs"
        ></Check>
        <Message>
          Schedule a task to upgrade subtitles previously downloaded by Bazarr.
        </Message>
        <CollapseBox settingKey="settings-general-upgrade_subs">
          <Slider
            settingKey="settings-general-days_to_upgrade_subs"
            max={30}
            mb="lg"
          ></Slider>
          <Message>
            Number of days to go back in history to upgrade subtitles.
          </Message>
          <Check
            label="Upgrade Manually Downloaded Subtitles"
            settingKey="settings-general-upgrade_manual"
          ></Check>
          <Message>
            Upgrade subtitles that were downloaded from a manual search.
            Subtitles you upload yourself are never upgraded. Off by default on
            a new install. Existing installs keep this on if they already had it
            on.
          </Message>
          <Check
            label="Upgrade Bazarr+ Translated Subtitles"
            settingKey="settings-general-upgrade_translated"
          ></Check>
          <Message>
            Upgrade subtitles created by Bazarr+ Translation or Auto Translate
            when a matching provider subtitle becomes available. Off by default,
            including on existing installs. For automatic human replacement
            beyond the standard window, enable provisional AI auto-upgrade per
            language profile or globally below.
          </Message>
          <Check
            label="Enable Provisional AI Subtitles Globally"
            settingKey="settings-general-provisional_ai_enabled"
          ></Check>
          <Message>
            Mark automatic AI translations as provisional across all language
            profiles so Bazarr keeps seeking a qualifying human subtitle. You
            can also enable this per language profile.
          </Message>
          <Number
            label="Provisional AI Auto-Upgrade Window (Days)"
            settingKey="settings-general-provisional_ai_max_age_days"
            min={1}
            max={365}
          ></Number>
          <Message>
            Maximum number of days to keep checking providers for a qualifying
            human replacement before retiring provisional status (default 30).
          </Message>
        </CollapseBox>
      </Section>
      <Section header="Performance / Optimization">
        <Check
          label="Adaptive Searching"
          settingKey="settings-general-adaptive_searching"
        ></Check>
        <Message>
          When enabled, Bazarr will skip searching providers for subtitles which
          have been searched recently.
        </Message>
        <CollapseBox settingKey="settings-general-adaptive_searching">
          <Selector
            settingKey="settings-general-adaptive_searching_delay"
            settingOptions={{ onSaved: (v) => (v === undefined ? "3w" : v) }}
            options={adaptiveSearchingDelayOption}
          ></Selector>
          <Message>
            The delay from the first search to adaptive searching taking effect.
            During this time window Bazarr will continue to search for
            subtitles, even if they have been searched for recently.
          </Message>
          <Selector
            settingKey="settings-general-adaptive_searching_delta"
            settingOptions={{ onSaved: (v) => (v === undefined ? "1w" : v) }}
            options={adaptiveSearchingDeltaOption}
          ></Selector>
          <Message>
            The delay between Bazarr searching for subtitles in adaptive search
            mode. If the media has been searched for more recently than this
            value, Bazarr will skip searching for subtitles.
          </Message>
          <Selector
            settingKey="settings-general-adaptive_searching_max_age"
            settingOptions={{ onSaved: (v) => (v === undefined ? "" : v) }}
            options={adaptiveSearchingMaxAgeOption}
          ></Selector>
          <Message>
            When the timespan between the first and last failed search attempt
            for a subtitle language reaches this threshold, Bazarr will
            permanently stop searching for it and remove it from the missing
            subtitles list. Requires at least two recorded attempts. Set to
            Disabled to always keep searching. Changing this will trigger a
            missing subtitles re-scan for all episodes and movies.
          </Message>
        </CollapseBox>
        <Check
          label="Search Enabled Providers Simultaneously"
          settingKey="settings-general-multithreading"
        ></Check>
        <Message>
          Search multiple providers at once. (Don't choose this on low powered
          devices).
        </Message>
        <Check
          label="Skip video file hash calculation"
          settingKey="settings-general-skip_hashing"
        ></Check>
        <Message>
          Skip video file hashing during search process to prevent a sleeping
          hard disk drive from waking up. However, this may decrease your search
          results scores.
        </Message>
      </Section>
      <Section header="Sub-Zero Subtitle Content Modifications">
        <Message>
          After downloaded, content of the subtitles will be modified based on
          options selected below.
        </Message>
        <Check
          label="Hearing Impaired"
          settingOptions={{ onLoaded: SubzeroModification("remove_HI") }}
          settingKey="subzero-remove_HI"
        ></Check>
        <Message>
          Removes tags, text and characters from subtitles that are meant for
          hearing impaired people.
        </Message>
        <Check
          label="Preserve Song Lyrics"
          settingKey="settings-general-subzero_mods_keep_lyrics"
        ></Check>
        <Message>
          When removing hearing impaired content, keep song lyrics that are
          marked with music note symbols (♪, ♫). Only applies when Hearing
          Impaired removal is enabled.
        </Message>
        <Check
          label="Remove Tags"
          settingOptions={{ onLoaded: SubzeroModification("remove_tags") }}
          settingKey="subzero-remove_tags"
        ></Check>
        <Message>
          Removes all possible style tags from the subtitle, such as font, bold,
          color etc.
        </Message>
        <Check
          label="Remove Emoji"
          settingOptions={{ onLoaded: SubzeroModification("emoji") }}
          settingKey="subzero-emoji"
        ></Check>
        <Message>Removes emoji characters from subtitles.</Message>
        <Check
          label="OCR Fixes"
          settingOptions={{ onLoaded: SubzeroModification("OCR_fixes") }}
          settingKey="subzero-OCR_fixes"
        ></Check>
        <Message>
          Fix issues that happen when a subtitle gets converted from bitmap to
          text through OCR.
        </Message>
        <Check
          label="Common Fixes"
          settingOptions={{ onLoaded: SubzeroModification("common") }}
          settingKey="subzero-common"
        ></Check>
        <Message>
          Fix common and whitespace/punctuation issues in subtitles.
        </Message>
        <Check
          label="Fix Uppercase"
          settingOptions={{
            onLoaded: SubzeroModification("fix_uppercase"),
          }}
          settingKey="subzero-fix_uppercase"
        ></Check>
        <Message>
          Tries to make subtitles that are completely uppercase readable.
        </Message>
        <Selector
          placeholder="Select a color..."
          label="Color"
          clearable
          options={colorOptions}
          settingOptions={{ onLoaded: SubzeroColorModification }}
          settingKey="subzero-color"
        ></Selector>
        <Message>
          Adds color to your subtitles (for playback devices/software that don't
          ship their own color modes; only works for players that support color
          tags).
        </Message>
        <Check
          label="Reverse RTL"
          settingOptions={{ onLoaded: SubzeroModification("reverse_rtl") }}
          settingKey="subzero-reverse_rtl"
        ></Check>
        <Message>
          Reverses the punctuation in right-to-left subtitles for problematic
          playback devices.
        </Message>
      </Section>
      <Section header="Audio Synchronization">
        <Check
          label="Enable Automatic Subtitles Audio Synchronization"
          settingKey="settings-subsync-use_subsync"
        ></Check>
        <Message>
          Enable automatic audio synchronization after downloading subtitles for
          series and movies based on selections below.
        </Message>
        <Selector
          label="Concurrent Syncs"
          options={range(1, (status?.cpu_cores ?? 3) + 1).map((opt) => ({
            label: `${opt.toString()} ${opt === 1 ? "sync" : "syncs"}`,
            value: opt,
          }))}
          settingKey="settings-subsync-concurrent_syncs"
        />
        <Message>
          Maximum number of subtitle synchronizations (automatic or manual)
          running at the same time. Synchronizations also count toward the
          Concurrent Jobs limit in General settings.
        </Message>
        <CollapseBox settingKey="settings-subsync-use_subsync">
          <Message>
            This feature uses the configured synchronization engines, which can
            provide better results than traditional methods, especially for
            subtitles that are significantly out of sync. It may also increase
            processing time.
          </Message>
          <Check
            label="Series Score Threshold For Audio Sync"
            settingKey="settings-subsync-use_subsync_threshold"
          ></Check>
          <CollapseBox
            indent
            settingKey="settings-subsync-use_subsync_threshold"
          >
            <Slider settingKey="settings-subsync-subsync_threshold"></Slider>
            <Space />
            <Message>
              Only series subtitles with scores{" "}
              <MantineText fw={700} span>
                below
              </MantineText>{" "}
              this value will be automatically synchronized.
            </Message>
          </CollapseBox>
          <Check
            label="Movies Score Threshold For Audio Sync"
            settingKey="settings-subsync-use_subsync_movie_threshold"
          ></Check>
          <CollapseBox
            indent
            settingKey="settings-subsync-use_subsync_movie_threshold"
          >
            <Slider settingKey="settings-subsync-subsync_movie_threshold"></Slider>
            <Space />
            <Message>
              Only movie subtitles with scores{" "}
              <MantineText fw={700} span>
                below
              </MantineText>{" "}
              this value will be automatically synchronized.
            </Message>
          </CollapseBox>
          <MultiSelector
            placeholder="Select providers..."
            label="Providers to Exclude from Automatic Synchronization"
            clearable
            options={providerOptions}
            settingKey="settings-subsync-checker-blacklisted_providers"
          ></MultiSelector>
          <Message>
            Subtitles downloaded from the providers listed above will not be
            automatically synchronized.
          </Message>
          <Section header="Advanced Synchronization Options">
            <MultiSelector
              label="Synchronization Engines"
              placeholder="Select engines..."
              options={syncEngineOptions}
              settingKey="settings-subsync-enabled_engines"
            ></MultiSelector>
            <Message>
              Engines run in the selected order (FFsubsync, Autosubsync, ALASS,
              LAPSE). In overwrite mode, Bazarr+ stops after the first engine
              that succeeds and falls back to the next enabled engine if one is
              unavailable or declines.
            </Message>
            <CollapseBox
              indent
              settingKey="settings-subsync-enabled_engines"
              on={(v) => Array.isArray(v) && v.includes("lapse")}
            >
              {lapseStatusText && <Message>{lapseStatusText}</Message>}
              <Text
                label="LAPSE URL"
                placeholder="http://lapse:8080"
                settingKey="settings-subsync-lapse_url"
              ></Text>
              <Message>
                URL of a LAPSE service container, for Docker. The container
                needs your media mounted at the same paths as in Bazarr. When
                set, the executable path below is not used.
              </Message>
              <Text
                label="LAPSE Executable Path"
                placeholder="lapse"
                settingKey="settings-subsync-lapse_path"
              ></Text>
              <Message>
                Full path to the lapse executable. Leave empty to look for it in
                PATH. If LAPSE is unavailable or declines, the next enabled
                engine is tried.
              </Message>
              <LapseTestButton />
              <Message>
                LAPSE checks every synchronization itself and only writes a
                subtitle when its verdict is solid.
              </Message>
            </CollapseBox>
            <Selector
              label="Default Output Mode"
              options={syncOutputModeOptions}
              settingKey="settings-subsync-output_mode"
              defaultValue="overwrite"
            ></Selector>
            <Message>
              Automatic synchronization uses this output behavior. Manual sync
              can override it in the sync dialog.
            </Message>
            <Check
              label="Use Audio Track as Synchronization Reference"
              settingKey="settings-subsync-force_audio"
            ></Check>
            <Message>
              Use the audio track as the reference for synchronization instead
              of the embedded subtitle. This can provide better results when the
              embedded subtitles are not properly synced or have a different
              framerate than the video, but it can increase processing time.
            </Message>
            <CollapseBox
              indent
              settingKey="settings-subsync-force_audio"
              on={(v) => v === true || v === "true"}
            >
              <Check
                label="Prefer Original Language Audio Track"
                settingKey="settings-subsync-use_original_language"
              ></Check>
              <Message>
                When enabled, subsync overrides the default audio track with the
                one matching the show or movie's original language (from
                Sonarr/Radarr metadata). Falls back to the default audio track
                if the original language is not present in the file (e.g.
                dubbed-only release).
              </Message>
            </CollapseBox>
            <CollapseBox
              indent
              settingKey="settings-subsync-force_audio"
              on={(v) => v === false || v === "false"}
            >
              <Check
                label="Prefer Original Language Audio Track"
                settingKey="settings-subsync-auto_use_original_language"
              ></Check>
              <Message>
                When enabled, automatic synchronization aligns to the audio
                track matching the show or movie's original language (from
                Sonarr/Radarr metadata) instead of using the embedded subtitle
                as reference. Falls back to the engine's default reference if
                the original language is not present in the file.
              </Message>
            </CollapseBox>
            <Check
              label="Do Not Fix Framerate Mismatch"
              settingKey="settings-subsync-no_fix_framerate"
            ></Check>
            <Message>
              When enabled, FFsubsync will not correct a framerate mismatch, and
              ALASS will not guess the framerate.
            </Message>
            <Check
              label="Golden-Section Search"
              settingKey="settings-subsync-gss"
            ></Check>
            <Message>
              If specified, use golden-section search to try to find the optimal
              framerate ratio between video and subtitles.
            </Message>
            <Selector
              label="Max Offset Seconds"
              options={syncMaxOffsetSecondsOptions}
              settingKey="settings-subsync-max_offset_seconds"
              defaultValue={60}
            ></Selector>
            <Message>
              Acceptance threshold: a synchronization that has to shift the
              subtitles further than this is rejected, and the next enabled
              engine is tried with the original subtitles. Engines search
              without a limit, so the offset checked here is the one they
              actually settled on. Applies to engines that report a measured
              offset (FFsubsync, Autosubsync, and LAPSE).
            </Message>
            <Check
              label="Generate Debug File Instead of Synchronizing"
              settingKey="settings-subsync-debug"
            ></Check>
            <Message>
              Do not actually synchronize the subtitles but generate a .tar.gz
              file to be able to open an issue for ffsubsync. This file will
              reside alongside the media file.
            </Message>
          </Section>
        </CollapseBox>
      </Section>
      <Section header="Custom Post-Processing">
        <Check
          settingKey="settings-general-use_postprocessing"
          label="Custom Post-Processing"
        ></Check>
        <Message>
          Enable automatic execution of the post-processing command specified
          below after downloading a subtitle.
        </Message>
        <CollapseBox indent settingKey="settings-general-use_postprocessing">
          <Check
            settingKey="settings-general-use_postprocessing_threshold"
            label="Series Score Threshold For Post-Processing"
          ></Check>
          <CollapseBox
            indent
            settingKey="settings-general-use_postprocessing_threshold"
          >
            <Slider settingKey="settings-general-postprocessing_threshold"></Slider>
            <Space />
            <Message>
              Only series subtitles with scores{" "}
              <MantineText fw={700} span>
                below
              </MantineText>{" "}
              this value will be automatically post-processed.
            </Message>
          </CollapseBox>
          <Check
            settingKey="settings-general-use_postprocessing_threshold_movie"
            label="Movies Score Threshold For Post-Processing"
          ></Check>
          <CollapseBox
            indent
            settingKey="settings-general-use_postprocessing_threshold_movie"
          >
            <Slider settingKey="settings-general-postprocessing_threshold_movie"></Slider>
            <Space />
            <Message>
              Only movie subtitles with scores{" "}
              <MantineText fw={700} span>
                below
              </MantineText>{" "}
              this value will be automatically post-processed.
            </Message>
          </CollapseBox>
          <Text
            label="Command"
            settingKey="settings-general-postprocessing_cmd"
          ></Text>
          <Message>
            The command runs directly, without a shell. For pipes, redirects, &&
            or environment variables, put the command in a script and pass the
            placeholders to it as separate arguments. On Windows, use an
            executable, or an interpreter with a script file, instead of a .bat
            or .cmd file.
          </Message>
          <Table highlightOnHover fs="sm">
            <Table.Tbody>{commandOptionElements}</Table.Tbody>
          </Table>
        </CollapseBox>
      </Section>
      <Section header="Subtitle Trash">
        <Check
          label="Move Deleted and Replaced Subtitles to Trash"
          settingKey="settings-general-subtitle_trash_enabled"
        ></Check>
        <Message>
          Keep deleted and upgrade-replaced subtitle sidecars in a restorable
          Trash folder instead of removing them permanently. View or restore
          archived files in <Link to="/history/trash">History / Trash</Link>.
        </Message>
        <CollapseBox
          indent
          settingKey="settings-general-subtitle_trash_enabled"
        >
          <Text
            label="Trash Directory"
            placeholder="Default: {config}/trash/subtitles"
            settingKey="settings-general-subtitle_trash_dir"
          ></Text>
          <Message>
            Leave empty to store trashed subtitles inside the Bazarr+ config
            folder.
          </Message>
          <Number
            label="Retention Window (Days)"
            min={1}
            max={365}
            settingKey="settings-general-subtitle_trash_retention_days"
          ></Number>
          <Message>
            Trashed subtitles older than this many days are purged automatically
            by the daily cleanup task.
          </Message>
          <Number
            label="Maximum Trash Size (MiB)"
            min={10}
            max={10240}
            settingKey="settings-general-subtitle_trash_max_size_mb"
          ></Number>
          <Message>
            When total Trash usage exceeds this limit, the oldest entries are
            evicted first.
          </Message>
        </CollapseBox>
      </Section>
      <Section header="Translating">
        <Message>
          Translator configuration has moved to its own page.{" "}
          <Link to="/translation">Go to Translation</Link>
        </Message>
      </Section>
    </Layout>
  );
};

export default SettingsSubtitlesView;

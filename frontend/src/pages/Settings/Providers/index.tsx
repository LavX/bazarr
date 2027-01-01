import { FunctionComponent, useEffect, useMemo, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import {
  Accordion,
  Alert,
  Anchor,
  Box,
  Button,
  Group,
  Stack,
  Tabs,
  Text as MantineText,
} from "@mantine/core";
import {
  faGears,
  faListCheck,
  faRotate,
  faStore,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { useProviderHubCatalog, useProviderHubProviders } from "@/apis/hooks";
import { useFlareSolverrStatus } from "@/apis/hooks/providers";
import type { ProviderHubInstallation } from "@/apis/raw/providerHub";
import { isRemoving, summarizeUpdates } from "@/components/hub/utils";
import {
  Check,
  CollapseBox,
  Layout,
  Message,
  Number,
  Password,
  Selector,
  Text,
} from "@/pages/Settings/components";
import {
  ActivityPanel,
  MarketplacePanel,
  MyProvidersPanel,
  UpdateBanner,
  UpdatesPanel,
} from "@/pages/Settings/Providers/hub";
import { antiCaptchaOption } from "@/pages/Settings/Providers/options";
import { useFormActions } from "@/pages/Settings/utilities/FormValues";
import { useSettingValue } from "@/pages/Settings/utilities/hooks";
import { ProviderView } from "./components";
import FlareSolverrIntegration, {
  flaresolverrSettingKey,
} from "./FlareSolverrIntegration";
import {
  AvailableInput,
  IntegrationList,
  ProviderInfo,
  ProviderList,
} from "./list";
import TmdbIntegration from "./TmdbIntegration";

type TabKey = "my-providers" | "marketplace" | "updates" | "activity";

function requestedTabKey(value: string | null): TabKey | null {
  return value === "my-providers" ||
    value === "marketplace" ||
    value === "updates" ||
    value === "activity"
    ? value
    : null;
}

function schemaToInputs(
  manifest: LooseObject | undefined,
): ProviderInfo["inputs"] {
  const schema = manifest?.config_schema;
  if (!schema || typeof schema !== "object" || Array.isArray(schema)) {
    return undefined;
  }
  const properties = (schema as LooseObject).properties;
  if (
    !properties ||
    typeof properties !== "object" ||
    Array.isArray(properties)
  ) {
    return undefined;
  }
  const secretFields = new Set(
    Array.isArray(manifest?.secret_fields) ? manifest?.secret_fields : [],
  );

  const inputs: AvailableInput[] = [];
  for (const [key, value] of Object.entries(properties)) {
    const field = value as LooseObject;
    if (!field || typeof field !== "object" || Array.isArray(field)) {
      continue;
    }
    const title = typeof field.title === "string" ? field.title : undefined;
    const description =
      typeof field.description === "string" ? field.description : undefined;
    const common = {
      key,
      name: title,
      description,
      defaultValue: field.default as never,
    };

    if (secretFields.has(key) || field.secret === true) {
      inputs.push({ ...common, type: "password" });
      continue;
    }
    if (field.type === "boolean") {
      inputs.push({ ...common, type: "switch" });
      continue;
    }
    if (Array.isArray(field.enum)) {
      inputs.push({
        ...common,
        type: "select",
        options: field.enum.map((item) => ({
          label: String(item),
          value: String(item),
        })),
      });
      continue;
    }
    if (
      field.type === "string" ||
      field.type === "number" ||
      field.type === "integer"
    ) {
      inputs.push({ ...common, type: "text" });
    }
  }

  return inputs.length > 0 ? inputs : undefined;
}

function providerHubOption(provider: ProviderHubInstallation): ProviderInfo {
  const manifest = provider.manifest;
  const manifestLanguages = manifest?.languages;
  const languages = Array.isArray(manifestLanguages)
    ? manifestLanguages.filter(
        (entry): entry is string => typeof entry === "string",
      )
    : undefined;
  return {
    key: provider.provider_id,
    name:
      provider.name ??
      (typeof manifest?.name === "string" ? manifest.name : undefined),
    description:
      (typeof manifest?.description === "string"
        ? manifest.description
        : undefined) ??
      (typeof manifest?.summary === "string" ? manifest.summary : undefined) ??
      "Installed Provider Hub provider.",
    inputs: schemaToInputs(manifest),
    message:
      "Provider Hub plugin is installed but not enabled until you add it here and save settings. Its credentials are stored with the rest of Provider settings.",
    source: "plugin",
    languages,
  };
}

export function useProviderOptions(
  providers: ProviderHubInstallation[] | undefined,
): Readonly<ProviderInfo[]> {
  return useMemo(() => {
    // A plugin "owns" its id (and shadows the built-in) for as long as it has an
    // active version serving searches. Gate on active_version rather than
    // state/pending_restart: while an update is staged for restart the backend
    // keeps active_version set with pending_restart=true and
    // runtime_provider_configs still routes through the plugin, so the card must
    // stay put instead of briefly falling back to the shipped card (which would
    // expose the wrong config schema in the drawer). A first-install staged row
    // has no active_version yet, so the built-in keeps serving until activation.
    // A plugin removed while Bazarr+ runs has let go of its id already, though
    // its row stays until its last calls end, so it no longer owns the card.
    const live = (providers ?? []).filter(
      (provider) => Boolean(provider.active_version) && !isRemoving(provider),
    );
    // A catalog plugin reuses the built-in's id when it replaces it (e.g. subdl,
    // embeddedsubtitles). Drop the shipped card for any id a live plugin owns
    // so the plugin replaces it instead of appearing as a second duplicate, and
    // so a same-id plugin can actually be added (the shipped key no longer masks
    // it). Plugins with a brand-new id are simply appended.
    const replaced = new Set(live.map((provider) => provider.provider_id));
    const base = ProviderList.filter((provider) => !replaced.has(provider.key));
    const seen = new Set(base.map((provider) => provider.key));
    const hubOptions = live
      .filter((provider) => !seen.has(provider.provider_id))
      .map((provider) => {
        seen.add(provider.provider_id);
        return providerHubOption(provider);
      });
    return [...base, ...hubOptions];
  }, [providers]);
}

const EnabledProvidersSection: FunctionComponent<{
  providerOptions: Readonly<ProviderInfo[]>;
  onBrowseMarketplace: () => void;
}> = ({ providerOptions, onBrowseMarketplace }) => {
  const enabled = useSettingValue<string[]>(
    "settings-general-enabled_providers",
  );
  const disabled = useSettingValue<string[]>(
    "settings-general-disabled_providers",
  );
  const isEmpty =
    Array.isArray(enabled) && enabled.length === 0 && !disabled?.length;
  return (
    <Stack gap="xs">
      {isEmpty && (
        <Stack gap="xs" align="flex-start" py="xs">
          <MantineText fw={600}>No providers enabled</MantineText>
          <Message>
            New here? Install subtitle providers from the Marketplace, then add
            them below. You can also add a shipped provider with the + button.
          </Message>
          <Button variant="light" onClick={onBrowseMarketplace}>
            Browse the Marketplace
          </Button>
        </Stack>
      )}
      <ProviderView
        addLabel="Add search provider"
        availableOptions={providerOptions}
        settingsKey="settings-general-enabled_providers"
      />
    </Stack>
  );
};

const MT_NOTICE_DISMISSED_KEY = "bazarr.subtitle_hub.mt_notice_dismissed";

const SearchBehaviorSection: FunctionComponent = () => {
  const enabledProviders =
    useSettingValue<string[]>("settings-general-enabled_providers") ?? [];
  const blockProviderMt = useSettingValue<boolean>(
    "settings-general-block_provider_machine_translated",
  );
  const { setValue } = useFormActions();
  const [noticeDismissed, setNoticeDismissed] = useState<boolean>(() => {
    try {
      return localStorage.getItem(MT_NOTICE_DISMISSED_KEY) === "1";
    } catch {
      return false;
    }
  });

  const hasSubtitleCat = enabledProviders.some(
    (p) => p.toLowerCase() === "subtitlecat",
  );
  const showMtNotice = !noticeDismissed && hasSubtitleCat;

  const dismissNotice = () => {
    setNoticeDismissed(true);
    try {
      localStorage.setItem(MT_NOTICE_DISMISSED_KEY, "1");
    } catch {
      // Ignore storage errors in restricted contexts.
    }
  };

  return (
    <Stack gap="md">
      {showMtNotice && (
        <Alert
          color="orange"
          variant="light"
          withCloseButton
          onClose={dismissNotice}
          title="Third-party machine-translated subtitles"
        >
          <Stack gap="xs">
            <MantineText size="xs">
              SubtitleCat is enabled and can supply machine-translated
              subtitles. You can review or bulk-clean existing third-party
              machine-translated files in Subtitles without affecting subtitles
              created by Bazarr+ Translation.
            </MantineText>
            <Group gap="xs">
              <Button
                component={Link}
                to="/subtitles?origin=third_party_mt,legacy_subtitlecat"
                size="compact-xs"
                variant="light"
                color="orange"
              >
                Review in Subtitles
              </Button>
              {blockProviderMt === false && (
                <Button
                  size="compact-xs"
                  variant="subtle"
                  onClick={() =>
                    setValue(
                      true,
                      "settings-general-block_provider_machine_translated",
                    )
                  }
                >
                  Enable MT blocking
                </Button>
              )}
            </Group>
          </Stack>
        </Alert>
      )}
      <Stack gap="xs">
        <Check
          label="Provider Priority"
          settingKey="settings-general-use_provider_priority"
        />
        <Message>
          Query providers in priority order and stop when a subtitle meeting the
          minimum score is found. When disabled, all providers are queried
          simultaneously and the best result is selected.
        </Message>
      </Stack>
      <Stack gap="xs">
        <Check
          label="Block machine-translated subtitles from providers"
          settingKey="settings-general-block_provider_machine_translated"
        />
        <Message>
          Skip machine-translated subtitles from providers during automatic
          searches. If a provider is configured to return machine-translated
          results, they still appear in manual search with an MT label. Does not
          affect Bazarr+ Translation or Auto Translate.
        </Message>
        <Anchor
          component={Link}
          to="/subtitles?origin=third_party_mt,legacy_subtitlecat"
          size="xs"
        >
          Manage existing third-party MT subtitles
        </Anchor>
      </Stack>
      <Number
        label="Provider AI subtitle score penalty (%)"
        settingKey="settings-general-ai_translated_score_penalty"
        description="Percentage points taken off the score of third-party provider AI or machine-translated subtitles, so a human subtitle of similar quality wins. 0 turns it off. Does not affect subtitles created by Bazarr+ Translation or Auto Translate."
        min={0}
        max={100}
        step={1}
        clampBehavior="strict"
        allowDecimal={false}
        styles={{ wrapper: { maxWidth: 140 } }}
      />
    </Stack>
  );
};

const AntiCaptchaSection: FunctionComponent = () => (
  <Stack gap="xs">
    <Selector
      clearable
      label="Choose the anti-captcha provider you want to use"
      placeholder="Select a provider"
      settingKey="settings-general-anti_captcha_provider"
      options={antiCaptchaOption}
      styles={{ wrapper: { maxWidth: 360 } }}
    />
    <Box maw={460}>
      <CollapseBox
        settingKey="settings-general-anti_captcha_provider"
        on={(value) => value === "anti-captcha"}
      >
        <Password
          label="Account Key"
          settingKey="settings-anticaptcha-anti_captcha_key"
        />
        <Anchor
          href="https://anti-captcha.com"
          target="_blank"
          rel="noopener noreferrer"
        >
          Anti-Captcha.com
        </Anchor>
        <Message>Link to subscribe</Message>
      </CollapseBox>
      <CollapseBox
        settingKey="settings-general-anti_captcha_provider"
        on={(value) => value === "death-by-captcha"}
      >
        <Text label="Username" settingKey="settings-deathbycaptcha-username" />
        <Password
          label="Password"
          settingKey="settings-deathbycaptcha-password"
        />
        <Anchor
          href="https://www.deathbycaptcha.com"
          target="_blank"
          rel="noopener noreferrer"
        >
          DeathByCaptcha.com
        </Anchor>
        <Message>Link to subscribe</Message>
      </CollapseBox>
      <CollapseBox
        settingKey="settings-general-anti_captcha_provider"
        on={(value) => value === "captchaai"}
      >
        <Password
          label="API Key"
          settingKey="settings-captchaai-captchaai_key"
        />
        <Anchor
          href="https://captchaai.com"
          target="_blank"
          rel="noopener noreferrer"
        >
          CaptchaAI.com
        </Anchor>
        <Message>Link to subscribe</Message>
      </CollapseBox>
      <CollapseBox
        settingKey="settings-general-anti_captcha_provider"
        on={(value) => value === "2captcha"}
      >
        <Password
          label="API Key"
          settingKey="settings-twocaptcha-twocaptcha_key"
        />
        <Anchor
          href="https://2captcha.com"
          target="_blank"
          rel="noopener noreferrer"
        >
          2Captcha.com
        </Anchor>
        <Message>Link to subscribe</Message>
      </CollapseBox>
    </Box>
  </Stack>
);

const ChallengeSolversSection: FunctionComponent = () => {
  const flareUrl = useSettingValue<string>(flaresolverrSettingKey);
  const flareStatus = useFlareSolverrStatus();
  const antiCaptchaValue = useSettingValue<string>(
    "settings-general-anti_captcha_provider",
  );

  const typedFlareUrl = (flareUrl ?? "").trim();
  const flareStatusLabel =
    typedFlareUrl.length > 0
      ? "Configured"
      : flareStatus.data?.source === "env"
        ? "From environment"
        : null;

  const antiCaptchaLabel =
    antiCaptchaOption.find((option) => option.value === antiCaptchaValue)
      ?.label ?? null;

  return (
    <Accordion variant="default">
      <Accordion.Item value="flaresolverr">
        <Accordion.Control>
          <span
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              paddingRight: 8,
              width: "100%",
              minWidth: 0,
            }}
          >
            <span>FlareSolverr</span>
            {flareStatusLabel && (
              <MantineText
                component="span"
                size="xs"
                c="var(--bz-text-tertiary)"
                fw={400}
                style={{
                  minWidth: 0,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {flareStatusLabel}
              </MantineText>
            )}
          </span>
        </Accordion.Control>
        <Accordion.Panel>
          <FlareSolverrIntegration />
        </Accordion.Panel>
      </Accordion.Item>
      <Accordion.Item value="anti-captcha">
        <Accordion.Control>
          <span
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              paddingRight: 8,
              width: "100%",
              minWidth: 0,
            }}
          >
            <span>Anti-captcha</span>
            {antiCaptchaLabel && (
              <MantineText
                component="span"
                size="xs"
                c="var(--bz-text-tertiary)"
                fw={400}
                style={{
                  minWidth: 0,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {antiCaptchaLabel}
              </MantineText>
            )}
          </span>
        </Accordion.Control>
        <Accordion.Panel>
          <AntiCaptchaSection />
        </Accordion.Panel>
      </Accordion.Item>
    </Accordion>
  );
};

const MetadataIntegrationsSection: FunctionComponent = () => (
  <Stack gap="md">
    <Accordion variant="default" maw={720}>
      <Accordion.Item value="tmdb">
        <Accordion.Control>TMDB</Accordion.Control>
        <Accordion.Panel>
          <TmdbIntegration />
        </Accordion.Panel>
      </Accordion.Item>
      <Accordion.Item value="omdb">
        <Accordion.Control>OMDb</Accordion.Control>
        <Accordion.Panel>
          <Stack gap="sm" maw={720}>
            <MantineText size="sm">
              Title and year metadata for movies and shows outside your library.
            </MantineText>
            <Password label="OMDb API key" settingKey="settings-omdb-apikey" />
            <Anchor
              href="https://www.omdbapi.com/apikey.aspx"
              target="_blank"
              rel="noreferrer"
            >
              Get an OMDb API key
            </Anchor>
          </Stack>
        </Accordion.Panel>
      </Accordion.Item>
    </Accordion>
    <ProviderView
      addLabel="Add integration"
      emptyHint={null}
      availableOptions={IntegrationList.filter((item) => item.key !== "omdb")}
      excludedKeys={["omdb"]}
      settingsKey="settings-general-enabled_integrations"
    />
  </Stack>
);

const SettingsProvidersView: FunctionComponent = () => {
  // A link can open a specific tab: Discover sends readers whose enabled
  // providers cannot be searched straight to the marketplace.
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const { hash } = useLocation();
  const requestedTab = params.get("tab");
  const [tab, setTab] = useState<TabKey>(
    requestedTabKey(requestedTab) ?? "my-providers",
  );
  // Reading the parameter once, at mount, was enough only for a reader who
  // arrives here from somewhere else. Following the link a second time, from
  // the notice on Discover while this page is already open, changes the URL
  // without remounting, and the tab did not move. The parameter is consumed
  // rather than left in place, so the same link works again after the reader
  // has switched tabs by hand.
  useEffect(() => {
    if (requestedTab === null) return;
    const requested = requestedTabKey(requestedTab);
    if (requested) setTab(requested);
    const next = new URLSearchParams(params);
    next.delete("tab");
    void navigate({ search: next.toString(), hash }, { replace: true });
  }, [requestedTab, params, navigate, hash]);
  useEffect(() => {
    if (hash !== "#metadata" || tab !== "my-providers") return;
    document.getElementById("metadata")?.scrollIntoView({ block: "start" });
  }, [hash, tab]);
  const catalog = useProviderHubCatalog();
  const providers = useProviderHubProviders();
  const providerOptions = useProviderOptions(providers.data);

  const summary = summarizeUpdates(providers.data, catalog.data);
  const updateBadge = summary.available.length + summary.pendingRestart.length;

  return (
    <Layout name="Subtitle Hub" fluid>
      <UpdateBanner
        providers={providers.data}
        catalog={catalog.data}
        onSwitchToUpdates={() => setTab("updates")}
      />
      <Tabs
        value={tab}
        onChange={(v) => v && setTab(v as TabKey)}
        keepMounted={false}
      >
        <Tabs.List>
          <Tabs.Tab
            value="my-providers"
            leftSection={<FontAwesomeIcon icon={faGears} />}
          >
            My Providers
          </Tabs.Tab>
          <Tabs.Tab
            value="marketplace"
            leftSection={<FontAwesomeIcon icon={faStore} />}
          >
            Marketplace
          </Tabs.Tab>
          <Tabs.Tab
            value="updates"
            leftSection={<FontAwesomeIcon icon={faRotate} />}
            rightSection={
              updateBadge > 0 ? (
                <span
                  aria-label={`${updateBadge} pending update${
                    updateBadge === 1 ? "" : "s"
                  }`}
                  style={{
                    display: "inline-flex",
                    minWidth: 18,
                    height: 18,
                    padding: "0 6px",
                    borderRadius: 9,
                    background: "var(--bz-stat-queued)",
                    color: "white",
                    fontSize: 11,
                    fontWeight: 600,
                    alignItems: "center",
                    justifyContent: "center",
                  }}
                >
                  {updateBadge > 9 ? "9+" : updateBadge}
                </span>
              ) : null
            }
          >
            Updates
          </Tabs.Tab>
          <Tabs.Tab
            value="activity"
            leftSection={<FontAwesomeIcon icon={faListCheck} />}
          >
            Activity
          </Tabs.Tab>
        </Tabs.List>

        <Tabs.Panel value="my-providers" pt="md">
          <MyProvidersPanel
            enabledProviders={
              <EnabledProvidersSection
                providerOptions={providerOptions}
                onBrowseMarketplace={() => setTab("marketplace")}
              />
            }
            searchBehavior={<SearchBehaviorSection />}
            challengeSolvers={<ChallengeSolversSection />}
            metadataIntegrations={<MetadataIntegrationsSection />}
          />
        </Tabs.Panel>

        <Tabs.Panel value="marketplace" pt="md">
          <MarketplacePanel catalog={catalog.data} providers={providers.data} />
        </Tabs.Panel>

        <Tabs.Panel value="updates" pt="md">
          <UpdatesPanel providers={providers.data} catalog={catalog.data} />
        </Tabs.Panel>

        <Tabs.Panel value="activity" pt="md">
          <ActivityPanel />
        </Tabs.Panel>
      </Tabs>
    </Layout>
  );
};

export default SettingsProvidersView;

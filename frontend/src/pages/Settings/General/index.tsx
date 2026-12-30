import { FunctionComponent, useState } from "react";
import {
  Alert,
  Box,
  Divider,
  Group as MantineGroup,
  PasswordInput,
  Text as MantineText,
} from "@mantine/core";
import { useClipboard } from "@mantine/hooks";
import {
  faCheck,
  faClipboard,
  faSync,
} from "@fortawesome/free-solid-svg-icons";
import { range } from "lodash";
import { useSystemStatus } from "@/apis/hooks";
import {
  Action,
  Check,
  Chips,
  CollapseBox,
  File,
  Layout,
  Message,
  Number,
  Password,
  Section,
  Selector,
  Text,
} from "@/pages/Settings/components";
import { useFormActions } from "@/pages/Settings/utilities/FormValues";
import { useBaseInput } from "@/pages/Settings/utilities/hooks";
import { useSettings } from "@/pages/Settings/utilities/SettingsProvider";
import { Environment, toggleState } from "@/utilities";
import ExternalWebhookSelector from "./ExternalWebhookSelector";
import LogFiles from "./LogFiles";
import {
  branchOptions,
  cookieSecureOptions,
  proxyOptions,
  securityOptions,
} from "./options";
import ProviderSandboxSetting from "./ProviderSandbox";
import RunSetupAgain from "./RunSetupAgain";

// Auth password input that NEVER displays the stored value.
//
// At rest, settings.auth.password holds a one-way hash (PBKDF2 since the
// post-md5 migration), and the settings read hands out a mask ("***") in
// its place, never the hash. Pre-populating the input with the mask would
// show a fake password and, on submit, send the mask as if it were typed.
// So we never read the stored value into the input at all.
//
// State machine:
// - User loads page: input empty, draft="". No setValue
//   call -> form has no pending change for this key -> save preserves
//   the existing hash.
// - User types "newpw": draft="newpw", update("newpw")
//   stages the new password. save_settings hashes it via hash_password.
// - User clears the field after typing: draft="". The
//   staged change is taken back out, so the form is as if the field was
//   never touched: no unsaved-changes prompt, and a save sends nothing for
//   this key and so asks for no password confirmation.
export const EgressProxyNotice: FunctionComponent<{
  egressProxy?: System.EgressProxyStatus;
}> = ({ egressProxy }) => {
  if (!egressProxy?.active) {
    return null;
  }
  const manager =
    egressProxy.plugin_name ||
    egressProxy.plugin_id ||
    "an active egress proxy plugin";
  return (
    <Alert
      color="blue"
      variant="light"
      mb="sm"
      data-testid="egress-proxy-active-notice"
    >
      Outbound traffic routed via {manager}. Manual proxy settings below are
      overridden while it is active.
    </Alert>
  );
};

export const AuthPasswordInput: FunctionComponent = () => {
  const { update } = useBaseInput<{ settingKey: string }, string>({
    settingKey: "settings-auth-password",
  });
  const { clearValue } = useFormActions();
  const [draft, setDraft] = useState("");
  return (
    <PasswordInput
      label="Password"
      placeholder="Leave empty to keep current password"
      autoComplete="new-password"
      enterKeyHint="done"
      value={draft}
      onChange={(e) => {
        const next = e.currentTarget.value;
        setDraft(next);
        if (next.length > 0) {
          update(next);
        } else {
          clearValue("settings-auth-password");
        }
      }}
    />
  );
};

const characters = "abcdef0123456789";
const settingApiKey = "settings-auth-apikey";

const generateApiKey = () => {
  return Array(32)
    .fill(null)
    .map(() => characters.charAt(Math.floor(Math.random() * characters.length)))
    .join("");
};

export function MetadataLanguage() {
  const settings = useSettings();
  const locale =
    settings?.general.metadata_language || settings?.discover?.locale;
  return (
    <Selector
      label="Metadata language"
      searchable
      settingKey="settings-general-metadata_language"
      settingOptions={{
        onLoaded: (settings) =>
          settings.general.metadata_language ||
          settings.discover?.locale ||
          "en-US",
      }}
      options={[
        { value: "en-US", label: "English (United States)" },
        { value: "en-GB", label: "English (United Kingdom)" },
        { value: "hu-HU", label: "Hungarian" },
        { value: "de-DE", label: "German" },
        { value: "fr-FR", label: "French" },
        { value: "es-ES", label: "Spanish" },
        { value: "it-IT", label: "Italian" },
        { value: "pt-BR", label: "Portuguese (Brazil)" },
        { value: "ja-JP", label: "Japanese" },
        { value: "ko-KR", label: "Korean" },
        { value: "zh-CN", label: "Chinese (Simplified)" },
      ].concat(
        locale &&
          ![
            "en-US",
            "en-GB",
            "hu-HU",
            "de-DE",
            "fr-FR",
            "es-ES",
            "it-IT",
            "pt-BR",
            "ja-JP",
            "ko-KR",
            "zh-CN",
          ].includes(locale)
          ? [{ value: locale, label: locale }]
          : [],
      )}
    />
  );
}

const SettingsGeneralView: FunctionComponent = () => {
  const { data: status } = useSystemStatus();
  const [copied, setCopy] = useState(false);

  const clipboard = useClipboard();

  return (
    <Layout name="General">
      <Section header="Host">
        <Text
          label="Address"
          placeholder="*"
          settingKey="settings-general-ip"
        ></Text>
        <Message>Valid IP address or '*' for all interfaces</Message>
        <Number
          label="Port"
          placeholder="6767"
          settingKey="settings-general-port"
        ></Number>
        <Message>
          In Docker, a new port applies when the container restarts, not on a
          restart from here, and the container side of your port mapping must
          match it.
        </Message>
        <Text
          label="Base URL"
          leftSection="/"
          settingKey="settings-general-base_url"
          settingOptions={{
            onLoaded: (s) => s.general.base_url?.slice(1) ?? "",
            onSubmit: (v) => "/" + v,
          }}
        ></Text>
        <Message>Reverse proxy support</Message>
        <Text
          label="Instance Name"
          settingKey="settings-general-instance_name"
        ></Text>
        <Message>Have a custom instance name as browser's tab title</Message>
        <Text label="Hostname" settingKey="settings-general-hostname"></Text>
        <Message>
          Hostname or IP address to access Bazarr (ie: bazarr.mydomain.local or
          192.168.0.100). Required for webhook security.
        </Message>
        <Text
          label="Trusted Proxy"
          placeholder="127.0.0.1, 172.17.0.0/16"
          settingKey="settings-general-trusted_proxy"
        ></Text>
        <Message>
          Comma-separated IP addresses or CIDR networks of your reverse proxies
          (for example, 127.0.0.1, 172.17.0.0/16, ::1). Trusted proxies may set
          X-Forwarded-Proto, X-Forwarded-Host, and X-Forwarded-For so HTTPS
          links, Socket.IO, and per-client login throttling work properly.
          Requests from other addresses have their forwarded headers stripped.
          Enter * only if the proxy address cannot be pinned, or leave empty to
          trust nothing. Changes apply without a restart.
        </Message>
      </Section>
      <Section header="First-time setup">
        <RunSetupAgain />
        <Message>
          Walks you through connecting Sonarr, Radarr, a media server, subtitle
          languages and providers again. Nothing you have already configured is
          removed, and you can leave it at any point.
        </Message>
      </Section>
      <Section header="Metadata">
        <MetadataLanguage />
        <Message>
          Preferred language for titles and descriptions across Bazarr+.
          Subtitle languages are managed separately.
        </Message>
      </Section>
      <Section header="Media">
        <Check
          label="Enable .strm Support"
          settingKey="settings-general-enable_strm_support"
        ></Check>
        <Message>
          Enable support for .strm files. Bazarr will read the stream URL from
          the file and analyze it for embedded tracks.
        </Message>
      </Section>
      <Section header="Security">
        <Selector
          label="Authentication"
          clearable
          options={securityOptions}
          placeholder="No Authentication"
          settingKey="settings-auth-type"
        ></Selector>
        <CollapseBox settingKey="settings-auth-type">
          <Text
            label="Username"
            autoComplete="username"
            autoCorrect="off"
            autoCapitalize="none"
            spellCheck={false}
            settingKey="settings-auth-username"
          ></Text>
          <AuthPasswordInput />
          <Number
            label="Session Lifetime (days)"
            min={1}
            max={365}
            settingKey="settings-auth-session_lifetime_days"
          ></Number>
          <Message>
            How long a signed-in browser may sit idle before it has to sign in
            again. The window restarts on every request, so a browser in regular
            use stays signed in. Requires a restart of Bazarr when changed
          </Message>
          <Selector
            label="Secure Session Cookie"
            options={cookieSecureOptions}
            settingKey="settings-auth-cookie_secure"
          ></Selector>
          <Message>
            Automatic marks the cookie secure only on HTTPS requests, which
            keeps plain HTTP on a local network working. Choose Always when a
            reverse proxy terminates HTTPS and is not listed under Trusted
            Proxy. Requires a restart of Bazarr when changed
          </Message>
        </CollapseBox>
        <Text
          label="API Key"
          // User can copy through the clipboard button
          disabled={window.isSecureContext}
          // Enable user to at least copy when not in secure context
          readOnly={!window.isSecureContext}
          rightSectionWidth={95}
          rightSectionProps={{ style: { justifyContent: "flex-end" } }}
          rightSection={
            <MantineGroup gap="xs" mx="xs" justify="right">
              {
                // Clipboard API is only available in secure contexts See: https://developer.mozilla.org/en-US/docs/Web/API/Clipboard_API#interfaces
                window.isSecureContext && (
                  <Action
                    label="Copy API Key"
                    settingKey={settingApiKey}
                    c={copied ? "green" : undefined}
                    icon={copied ? faCheck : faClipboard}
                    onClick={(update, value) => {
                      if (value) {
                        clipboard.copy(value);
                        toggleState(setCopy, 1500);
                      }
                    }}
                  />
                )
              }
              <Action
                label="Regenerate"
                settingKey={settingApiKey}
                c="red"
                icon={faSync}
                onClick={(update) => {
                  update(generateApiKey());
                }}
              ></Action>
            </MantineGroup>
          }
          settingKey={settingApiKey}
        ></Text>
        <Chips
          label="Allowed Hosts"
          settingKey="settings-general-allowed_hosts"
        ></Chips>
        <Message>
          Hostnames Bazarr answers while no login is configured. Exact names, or
          *.example.com for a domain. Addresses, localhost, single-label names
          and names ending in .local, .lan, .home.arpa, .internal or .localhost
          are always answered. A lone * answers every hostname and is not
          recommended
        </Message>
        <Check
          label="Enable CORS headers"
          settingKey="settings-cors-enabled"
        ></Check>
        <Message>
          Allow third parties to make requests towards your Bazarr installation.
          Requires a restart of Bazarr when changed
        </Message>
        <Divider color="var(--bz-border-card)" my="xs" />
        <ProviderSandboxSetting />
      </Section>
      <Section header="Jobs Manager">
        <Selector
          label="Concurrent Jobs"
          options={range(1, (status?.cpu_cores ?? 3) + 1).map((opt) => ({
            label: `${opt.toString()} ${opt === 1 ? "job" : "jobs"}`,
            value: opt,
          }))}
          settingKey="settings-general-concurrent_jobs"
        />
        <Message>
          Number of concurrent jobs allowed in the jobs manager.
          <br />
          This is useful to adjust the number of jobs that can be executed
          simultaneously. Exceeding jobs will be kept in pending queue until a
          slot becomes available.
          <br />
          Too much concurrent jobs can cause performance issues and affect
          system responsiveness. Setting too low can cause jobs to be queued for
          too long.
        </Message>
      </Section>
      <Section header="External Integrations">
        <ExternalWebhookSelector />
      </Section>
      <Section header="Provider Hub">
        <Check
          label="Download missing catalog providers on startup"
          settingKey="settings-general-provider_hub_auto_install"
        ></Check>
        <Message>
          Bazarr uses verified providers included with the application when
          available. This setting lets it download official catalog versions for
          remaining enabled providers on startup. Downloads are off by default.
        </Message>
        <Check
          label="Read the catalog from the GitHub Pages mirror when GitHub refuses"
          settingKey="settings-general-provider_hub_allow_fallback"
        ></Check>
        <Message>
          When GitHub rate limits or cannot serve the official catalog, Bazarr
          reads the same signed catalog and provider files from a GitHub Pages
          mirror, and checks every file the way it checks one from GitHub. Only
          the official catalog uses the mirror. On by default. Turn it off to
          read from GitHub only.
        </Message>
        <Number
          label="Default worker timeout (seconds)"
          settingKey="settings-general-provider_hub_worker_timeout"
          min={30}
          max={86400}
          step={30}
        ></Number>
        <Message>
          Minimum time a Provider Hub plugin is given to answer a search or
          download before Bazarr gives up. Plugins that declare a longer timeout
          (for example WhisperAI's transcription timeout) raise the deadline
          above this value. Default 120 seconds.
        </Message>
        <Number
          label="Maximum resident subtitle provider workers"
          settingKey="settings-general-provider_hub_max_resident_workers"
          min={1}
          step={1}
        ></Number>
        <Message>
          When the limit is reached, the least recently used idle worker stops
          to make room. Default 8 workers. Changes take effect after restart.
        </Message>
      </Section>
      <Section header="Proxy">
        <EgressProxyNotice egressProxy={status?.egress_proxy} />
        <Selector
          clearable
          settingKey="settings-proxy-type"
          placeholder="No Proxy"
          options={proxyOptions}
        ></Selector>
        <CollapseBox
          settingKey="settings-proxy-type"
          on={(k) => k !== null && k !== "None"}
        >
          <Text label="Host" settingKey="settings-proxy-url"></Text>
          <Number label="Port" settingKey="settings-proxy-port"></Number>
          <Text label="Username" settingKey="settings-proxy-username"></Text>
          <Password
            label="Password"
            settingKey="settings-proxy-password"
          ></Password>
          <Message>
            You only need to enter a username and password if one is required.
            Leave them blank otherwise
          </Message>
          <Chips
            label="Ignored Addresses"
            settingKey="settings-proxy-exclude"
          ></Chips>
          <Message>
            List of excluded domains or IP addresses. Asterisk(wildcard), regex
            and CIDR are unsupported. You can use '.domain.com' to include all
            subdomains.
          </Message>
        </CollapseBox>
      </Section>
      <Section header="Updates" hidden={!Environment.canUpdate}>
        <Check
          label="Automatic"
          settingKey="settings-general-auto_update"
        ></Check>
        <Message>Automatically download and install updates</Message>
        <Selector
          options={branchOptions}
          settingKey="settings-general-branch"
        ></Selector>
        <Message>Branch used by update mechanism</Message>
      </Section>
      <Section header="Logging">
        <Check label="Debug" settingKey="settings-general-debug"></Check>
        <Message>Debug logging should only be enabled temporarily</Message>
        <Text
          label="Include Filter"
          settingKey="settings-log-include_filter"
        ></Text>
        <Text
          label="Exclude Filter"
          settingKey="settings-log-exclude_filter"
        ></Text>
        <Check
          label="Use Regular Expressions (Regex)"
          settingKey="settings-log-use_regex"
        ></Check>
        <Check
          label="Ignore Case"
          settingKey="settings-log-ignore_case"
        ></Check>
        <LogFiles />
      </Section>
      <Section header="Backups">
        <File
          label="Folder"
          settingKey="settings-backup-folder"
          type="bazarr"
        ></File>
        <Message>Absolute path to the backup directory</Message>
        <Number
          label="Retention"
          settingKey="settings-backup-retention"
          rightSection={
            <Box w="4rem" style={{ justifyContent: "flex-end" }}>
              <MantineText size="xs" px="sm" c="var(--bz-text-tertiary)">
                Days
              </MantineText>
            </Box>
          }
        ></Number>
      </Section>
    </Layout>
  );
};

export default SettingsGeneralView;

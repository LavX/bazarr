import type { IconDefinition } from "@fortawesome/fontawesome-svg-core";
import {
  faChartLine,
  faClockRotateLeft,
  faCompass,
  faDatabase,
  faDownload,
  faFileExport,
  faFileZipper,
  faFolderOpen,
  faGaugeHigh,
  faKey,
  faLanguage,
  faLayerGroup,
  faListCheck,
  faPlay,
  faPlug,
  faScaleBalanced,
  faServer,
  faShieldHalved,
  faSliders,
  faStore,
  faTowerBroadcast,
  faTrophy,
  faUsers,
  faWandMagicSparkles,
} from "@fortawesome/free-solid-svg-icons";
import cortexVideoUrl from "@/assets/media/whats-new-cortex-2.8.0.mp4";
import cortexPosterUrl from "@/assets/media/whats-new-cortex-2.8.0-poster.webp";
import cortex283VideoUrl from "@/assets/media/whats-new-cortex-2.8.3.mp4";
import cortex283PosterUrl from "@/assets/media/whats-new-cortex-2.8.3-poster.webp";
import { latestWhatsNewVersion } from "@/data/whatsNewVersion";

export { latestWhatsNewVersion };

export interface WhatsNewSlide {
  /** Short headline for the change. */
  title: string;
  /**
   * Lead with the user benefit and keep new slides to two short sentences.
   * Detailed fixes and implementation notes belong in the full release notes.
   */
  body: string;
  /** Optional imported asset URL; takes priority over `icon`. */
  image?: string;
  /** Optional FontAwesome icon shown when there is no image. */
  icon?: IconDefinition;
  /** Optional release video launched inside a full-screen dark cinema overlay. */
  video?: {
    src: string;
    poster: string;
    playLabel?: string;
  };
  /** Optional deep-link to the relevant page ("Take me there"). */
  cta?: { label: string; to: string };
}

// v2.6.0 feature slides; v2.6.1 (a patch on the same line) leads with its
// fix and keeps the whole Clockwork tour behind it.
const clockworkSlides: WhatsNewSlide[] = [
  {
    title: "Download your subtitles, single files or whole seasons",
    body: "Every subtitle menu now has a Download action, including synced and combined outputs. The series and movie pages can also hand you one zip of everything on disk, filtered by season and language, from the new Download button next to Upload.",
    icon: faDownload,
    cta: { label: "Open your series", to: "/series" },
  },
  {
    title: "Coming from upstream Bazarr? It just starts now",
    body: "Pointing Bazarr+ at a config directory created by upstream Bazarr used to crash on boot in a restart loop, because the two projects' migration histories diverged. Any upstream database is now adopted on first start, whatever revision it came from, with your subtitle lists preserved.",
    icon: faDatabase,
  },
  {
    title: "Movie edition scores are honest now, and some will drop",
    body: "Subtitles used to get credit for matching a movie's edition (Extended, Director's Cut) even when they named no edition at all, worth up to 30 points. That is fixed. If edition-tagged movies stop getting subtitles, your minimum score is now being applied to an honest number: lower it a notch.",
    icon: faScaleBalanced,
    cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
  },
  {
    title: "Sync rejects a bad result instead of reporting success",
    body: 'Maximum offset used to bound ffsubsync\'s search, so a subtitle minutes out of sync could come back "synced" and overwrite a good file. It is now an acceptance threshold: a result beyond it is rejected and the next engine gets its turn. Expect more honest failures, and files already ruined stay ruined.',
    icon: faClockRotateLeft,
    cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
  },
  {
    title: "Mass translate can use an embedded track",
    body: 'If a release only carries its English subtitles inside the video container, mass translate can now extract and translate them. Enable "Treat Embedded Subtitles as Downloaded" so embedded tracks are indexed, then pick the source language as usual: when no external source file exists, the embedded track is used automatically. Each variant is handled separately, so a normal and a hearing-impaired track produce their own outputs.',
    icon: faWandMagicSparkles,
    cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
  },
  {
    title: "Weight one provider up or down",
    body: "Each provider can carry a score modifier from -100% to +100%, applied before the minimum-score check. It is a percentage of the maximum score rather than raw points, so 25% on an episode is worth roughly 90. Built for keeping something like WhisperAI as a genuine last resort without lowering the bar for everyone else.",
    icon: faSliders,
    cta: { label: "Open Providers", to: "/settings/providers" },
  },
  {
    title: "Four dead providers were removed",
    body: "Hosszupuska, Podnapisi, SubsCenter and XSubs no longer work and are gone. On first start they leave your enabled list and their leftover settings, including any saved password, are deleted from the config so old cleartext credentials cannot linger.",
    icon: faStore,
    cta: { label: "Open Providers", to: "/settings/providers" },
  },
  {
    title: "CaptchaAI can solve your captchas",
    body: "CaptchaAI joins Anti-Captcha and Death by Captcha as a third anti-captcha vendor, using its flat-rate 2Captcha-compatible API for the providers that hit a reCAPTCHA on login. The API keys for both key-based vendors are now encrypted at rest like every other credential.",
    icon: faShieldHalved,
    cta: { label: "Open Providers", to: "/settings/providers" },
  },
];

export const whatsNew: Record<string, WhatsNewSlide[]> = {
  "2.9.0": [
    {
      title: "Add users and give each a role",
      body: "Create accounts with built-in or custom roles covering six permissions, from Searcher to Librarian and Administrator. Every route, action, and live event enforces the signed-in role.",
      icon: faUsers,
      cta: { label: "Open Users settings", to: "/settings/users" },
    },
    {
      title: "Bazarr+ as a shared subtitle aggregator",
      body: "Give friends or family a Searcher account so they can search Discover, preview subtitles, and download files directly without ever seeing your private media library.",
      icon: faCompass,
      cta: { label: "Open Discover", to: "/discover" },
    },
    {
      title: "Your API key is now yours",
      body: "Every user gets an independent API key scoped to their role, with view and rotation controls on the Account page. The bootstrap administrator key stays mirrored for existing automations.",
      icon: faKey,
      cta: { label: "Open Account", to: "/account" },
    },
    {
      title: "Nothing changes without a login",
      body: "Single-user installs with sign-in turned off keep working exactly as before with full access. Turn sign-in on anytime from Settings > Users with no restart required.",
      icon: faShieldHalved,
    },
  ],
  "2.8.3": [
    {
      title: "Watch the Bazarr+ 2.8.3 video",
      body: "A 36-second tour of the five new plugins, consistent names in AI translation, searches that also try a title's other names, and the main fixes. Or step through the highlights below.",
      image: cortex283PosterUrl,
      video: {
        src: cortex283VideoUrl,
        poster: cortex283PosterUrl,
        playLabel: "Play Bazarr+ 2.8.3 video",
      },
    },
    {
      title: "Seven new plugins and a redesigned Plugin Hub",
      body: "Per-Title Context Memory, External Context Sources, AI Subtitle Repair, Subtitle Check, Ad Removal, Subtitle Workflows, and MKV Subtitle Remux join Plugin Hub. Plugins can add sidebar pages, Discover widgets, and media panels, while missing subtitles share one acquisition menu.",
      icon: faPlug,
      cta: { label: "Open Plugin Hub", to: "/plugin-hub" },
    },
    {
      title: "Consistent names and fewer failed translations",
      body: "With Context Memory installed, AI translation reuses names and terms across episodes. Shift-JIS, UTF-16, and Windows-1252 subtitles now translate, positioning tags survive, and translated scores are saved. Update AI Subtitle Translator to use Gemini with a cost cap.",
      icon: faLanguage,
      cta: { label: "Open Translation", to: "/translation" },
    },
    {
      title: "Multi-language and alternative title search",
      body: "Media Sources now preserve original and alternative titles from filenames, Jellyfin, Emby, and TMDB without extra API calls. When a primary search returns no matches, Subtitle Hub runs a bounded, rate-limit-safe fallback across distinct alternative titles.",
      icon: faCompass,
      cta: { label: "Open Connections", to: "/settings/connections" },
    },
    {
      title: "ALASS shift guard, mount writes, and SRT polish",
      body: "ALASS now measures real cue offsets and rejects warped or clamped output so original subtitles stay intact and fallback engines run. Writes tolerate bind-mount chmod restrictions, Common Fixes keeps italic tags lowercase, and adaptive max age covers HI and forced variants.",
      icon: faClockRotateLeft,
      cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
    },
    {
      title: "Cleaner My Providers, Trawl support, and catalog updates",
      body: "My Providers now leads with enabled providers, while provider sandboxing moves to General > Security. Trawl works as a FlareSolverr address, and the 80-provider catalog adds Workflow Provider, Bayflix, GreekSubs.pro, and Subsland alongside OpenSubtitles anime, Titlovi, and Prijevodi-Online fixes.",
      icon: faStore,
      cta: { label: "Open Providers", to: "/settings/providers" },
    },
    {
      title: "Sandbox hardening and three database migrations",
      body: "Plugin workers harden Landlock and seccomp enforcement, protect gated settings and secrets, and surface Media Source permission errors in Health. Three Alembic migrations run automatically on first start; back up your database before upgrading.",
      icon: faDatabase,
      cta: { label: "Open System Status", to: "/system/status" },
    },
  ],
  "2.8.2": [
    {
      title: "LAPSE sync and isolated ffsubsync",
      body: "Bazarr+ adds LAPSE as a fourth subtitle sync engine alongside FFsubsync, Autosubsync, and ALASS, with local binary and remote HTTP modes. FFsubsync now runs in an isolated worker process with configurable concurrency caps in Subtitles settings.",
      icon: faClockRotateLeft,
      cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
    },
    {
      title: "Forced subtitle routing and scoring accuracy",
      body: "Provider Hub now routes forced subtitle searches across every catalog provider and enforces strict forced-flag separation. Upgrade loops on forced subtitles are fixed, score floors apply consistently, and Remove HI preserves dialogue between bracketed cues.",
      icon: faScaleBalanced,
      cta: { label: "Open Providers", to: "/settings/providers" },
    },
    {
      title: "Granular WhisperAI progress and job durations",
      body: "WhisperAI streams live extraction, Silero VAD, and chunk transcription progress straight into Jobs Manager. Completed jobs also record elapsed execution durations, and the Series library adds an All, Continuing, or Ended status filter.",
      icon: faListCheck,
      cta: { label: "Open your series", to: "/series" },
    },
    {
      title: "Backup uploads and CIDR trusted proxies",
      body: "Upload backup archives directly from System Backups with password confirmation and archive hardening. Reverse-proxy setups now support IPv4 and IPv6 CIDR lists for trusted proxies plus a Socket.IO scheme-mismatch check in System Status.",
      icon: faShieldHalved,
      cta: { label: "Open Backups", to: "/system/backup" },
    },
    {
      title: "Opt-in enhanced notifications and UN M.49 tags",
      body: "Enable enhanced notifications for structured multi-line alerts with direct media links, or opt in to UN M.49 language tags like es-419. SignalR connections also support the NO_SIGNALR badge, and Jellyfin uses ValidationOnly image refreshes.",
      icon: faTowerBroadcast,
      cta: { label: "Open Notifications", to: "/settings/notifications" },
    },
    {
      title: "Security hardening, zero SonarCloud issues, and one migration",
      body: "Authentication, subtitle path checks, and update archives are hardened across the stack, clearing all SonarCloud findings. One additive database migration adds Series TMDB IDs and lookup indexes on first start; back up your database before upgrading.",
      icon: faDatabase,
    },
  ],
  "2.8.1": [
    {
      title: "Managed WhisperAI and GPU containers",
      body: "WhisperAI moves to Plugin Hub with managed local models (large-v3-turbo, Parakeet TDT v3 and Silero VAD) and optional NVIDIA CUDA or AMD/Intel Vulkan GPU containers. Set per-movie or per-series fallback overrides and optional automatic translation after transcription.",
      icon: faWandMagicSparkles,
      cta: { label: "Open Plugin Hub", to: "/plugin-hub" },
    },
    {
      title: "Universal plugins, live Jobs progress and active sandbox",
      body: "Plugins now declare their own settings pages, and installs, GPU image pulls and model downloads track live progress in Jobs. Python plugin workers run inside an active Landlock sandbox on Linux, and every official catalog plugin carries the Official badge.",
      icon: faPlug,
      cta: { label: "Open System Status", to: "/system/status" },
    },
    {
      title: "Full catalog migration and fallback priority",
      body: "Auto Translate and all remaining legacy subtitle providers now ship through the signed official catalog. Regular subtitle providers run ahead of Auto Translate and WhisperAI by default.",
      icon: faStore,
      cta: { label: "Open Providers", to: "/settings/providers" },
    },
    {
      title: "Silo API v2 media server support",
      body: "Native Silo connections now use Silo API v2 for library listing, catalog lookups, file or subtree scans and ticket-authenticated scan events. Unscoped admin API keys fall back cleanly to direct scan requests.",
      icon: faServer,
      cta: { label: "Open Connections", to: "/settings/connections" },
    },
    {
      title: "Phone bottom sheets and iOS polish",
      body: "Long action menus now open as scrollable bottom sheets on phones instead of clipping off screen. Pages add bottom safe-area spacing, and the iOS status bar stays opaque.",
      icon: faLayerGroup,
      cta: { label: "Open your movies", to: "/movies" },
    },
    {
      title: "Python 3.15 runtime and stability fixes",
      body: "Bazarr+ upgrades to Python 3.15, hashes long cache filenames to prevent search crashes and restores NULL-tag and legacy Excluded language-profile matching. One additive database migration runs automatically on first start; back up your database before upgrading.",
      icon: faShieldHalved,
    },
  ],
  "2.8.0": [
    {
      title: "Watch the Bazarr+ 2.8.0 Cortex preview",
      body: "Take a 64-second tour of embedded subtitle OCR, in-process AI translation, live Plugin Hub updates, standalone libraries and direct playback, or step through the highlights below.",
      image: cortexPosterUrl,
      video: {
        src: cortexVideoUrl,
        poster: cortexPosterUrl,
        playLabel: "Play Bazarr+ 2.8.0 Cortex video",
      },
    },
    {
      title: "Your video's own subtitles get the full toolbox",
      body: "Extract embedded tracks to SRT, run Sync and cleanup tools, View, Edit, Download or Hide them. PGS and VobSub image tracks can also be converted to SRT locally with manual Tesseract OCR.",
      icon: faFileExport,
      cta: { label: "Open your movies", to: "/movies" },
    },
    {
      title: "AI translation moves inside Bazarr+",
      body: "Configure OpenRouter, OpenAI-compatible (LM Studio, Ollama), Gemini, Google Translate or AI Harness CLIs (Claude Code, Codex, OpenCode) on the Translation page with spending caps and built-in Auto Translate. No sidecar container is needed.",
      icon: faLanguage,
      cta: { label: "Open Translation", to: "/translation" },
    },
    {
      title: "Plugin Hub with consent and live updates",
      body: "Install, update and roll back subtitle provider, translator and service plugins live without restarting Bazarr+. Every install or update shows its permissions, endpoints and caps for your approval first.",
      icon: faPlug,
      cta: { label: "Open Plugin Hub", to: "/plugin-hub" },
    },
    {
      title: "Local folders, Jellyfin and Emby as Media Sources",
      body: "Index local media folders or Jellyfin and Emby libraries directly for Movies, Series and Sports without Sonarr or Radarr. Everything shares Wanted, History, Upgrades and Subtitle Tools.",
      icon: faFolderOpen,
      cta: { label: "Open Connections", to: "/settings/connections" },
    },
    {
      title: "Jump straight to Play on your media server",
      body: "Launch any owned movie, episode, sports event or History row directly in Plex, Jellyfin, Emby or Silo. Set an optional Browser URL per server in Connections when your browser uses a different address.",
      icon: faPlay,
      cta: { label: "Open your series", to: "/series" },
    },
  ],
  // v2.7.2 (a patch on the Atlas line) stands alone: the patch's own
  // story is the tour.
  "2.7.2": [
    {
      title: "Your logs stop carrying credentials",
      body: "API keys, Bearer tokens and Google or OpenRouter key shapes are masked as *** in logs, job messages, errors and Provider Hub diagnostics. Stored secrets of normal length are masked too; values shorter than six characters are left alone so ordinary words are not redacted, while token shapes are still caught.",
      icon: faShieldHalved,
    },
    {
      title: "Unknown hostnames need your approval",
      body: "While login is off, Bazarr+ answers only for hostnames it recognizes. Add a reverse-proxy or LAN name under Settings > General > Allowed Hosts; a refused request asks for a one-time approval code that is printed only in the console.",
      icon: faServer,
      cta: { label: "Open General settings", to: "/settings/general" },
    },
    {
      title: "Editor playback no longer puts the API key in the URL",
      body: "Safari and iOS playback uses a short-lived signed token in the playlist URL instead of the API key. The token covers one media item, instance and audio track, and a restart or key change invalidates it.",
      icon: faShieldHalved,
    },
    {
      title: "Plugin secrets are write-only",
      body: "Provider Hub secrets are encrypted at rest and can be replaced but not read back. Changing the address a secret belongs to asks for the key again instead of sending the old one to a new host.",
      icon: faStore,
      cta: { label: "Open Providers", to: "/settings/providers" },
    },
    {
      title: "An automatic translation cannot overwrite a fresh subtitle",
      body: "If a provider delivers the target subtitle while an automatic translation is queued, the translation is skipped instead of replacing the newer file. The skip is reported as a skip, not a failure.",
      icon: faClockRotateLeft,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "A short Gemini reply becomes a partial file",
      body: "When Gemini returns fewer cues than the batch sent, the cues it did return are kept, the missing ones stay in the source language, and the file is marked partial. Sports translation still requires every cue.",
      icon: faWandMagicSparkles,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "Stopped jobs report cancelled",
      body: "A job you stop answers cancelled in the Jobs API and the drawer, with its own filter, instead of being recorded as completed. The completed history keeps it as one terminal entry.",
      icon: faListCheck,
    },
    {
      title: "Filter the library three ways",
      body: "Movies and Series now filter by subtitle completeness, tags supplied by Sonarr, Radarr or Sportarr, and subtitle score (Full, Not full or Below threshold). The score column shows the lowest current-subtitle score while the filter is active.",
      icon: faLayerGroup,
      cta: { label: "Open your series", to: "/series" },
    },
    {
      title: "HEVC preview plays in Chromium and Firefox",
      body: "The editor preview transcodes 10-bit HEVC sources to 8-bit H.264 for Chromium and Firefox, so the picture starts instead of spinning. The native player path keeps the HEVC copy.",
      icon: faGaugeHigh,
    },
    {
      title: "Post-processing placeholders are refused everywhere",
      body: "A placeholder is now rejected in every position a saved command executes, not only the program name. A command saved before this change that fails the check appears as a health issue and is refused until edited.",
      icon: faSliders,
      cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
    },
  ],
  // v2.7.1 (a patch on the Atlas line) stands alone, as v2.6.2 did:
  // the patch's own story is the tour.
  "2.7.1": [
    {
      title: "Your API keys leave the URL",
      body: "The AI Translator and the Subtitle Editor now send their API keys in request headers instead of URLs. The editor's native HLS playback still reads its key from the URL. If you use the translator, rotate your Gemini and OpenRouter keys after upgrading.",
      icon: faShieldHalved,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "Post-processing commands run as argument lists",
      body: "Commands no longer pass through a shell. The saved command is validated when settings are saved, and a stored template that no longer passes raises a health issue instead of holding a job.",
      icon: faSliders,
      cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
    },
    {
      title: "Provider Hub trust follows the catalog source",
      body: "A provider install is trusted only when it came from the official catalog line, and updates only arrive from the source it was installed from. A community source no longer inherits official trust.",
      icon: faStore,
      cta: { label: "Open Providers", to: "/settings/providers" },
    },
    {
      title: "Deletes and blacklists check ownership first",
      body: "A script can no longer delete or blacklist a subtitle the item does not own or cannot find. The request is refused with a clear 403 or 409 instead of acting on it.",
      icon: faScaleBalanced,
      cta: { label: "Open History", to: "/history/series" },
    },
    {
      title: "Uploads are bounded, and refusals say so",
      body: "Subtitle uploads and Provider Hub packages are checked for size before anything is spooled into memory, and a file that is too large is refused with a clear answer. Failed jobs release their buffer.",
      icon: faFileZipper,
    },
    {
      title: "Two database changes run on first start",
      body: "This patch carries two small schema changes, applied automatically on the first start after upgrading. Back up your configuration and database first, as with any upgrade.",
      icon: faDatabase,
    },
    {
      title: "Syncs and jobs report honestly",
      body: "The Sonarr sync finishes with a skip count instead of crashing, the scheduled Sportarr sync appears in Jobs beside the Sonarr and Radarr syncs, and a job that loses its connection still reports its outcome.",
      icon: faListCheck,
    },
  ],
  "2.7.0": [
    {
      title: "Find subtitles for any film or show",
      body: "Search, preview and save subtitles from Discover, even without Sonarr or Radarr. Results appear as providers finish, so you can download without waiting for the whole search.",
      icon: faCompass,
      cta: { label: "Find subtitles", to: "/discover" },
    },
    {
      title: "Give sports the same subtitle tools",
      body: "Connect Sportarr to search, sync and translate subtitles for your recordings. Set a language profile for each league and let Bazarr+ find what is missing.",
      icon: faTrophy,
      cta: { label: "Connect Sportarr", to: "/settings/connections#sportarr" },
    },
    {
      title: "See new subtitles in your media server",
      body: "Connect Emby, Silo, Jellyfin or Plex, including multiple servers of each kind. After a subtitle arrives, Bazarr+ asks the matching servers to refresh it.",
      icon: faServer,
      cta: { label: "Open connection settings", to: "/settings/connections" },
    },
    {
      title: "Spend less on translation with SmartFast",
      body: "SmartFast balances price and speed when choosing an OpenRouter provider. Your current routing stays unchanged; switch under Provider Routing after updating AI Subtitle Translator to 2.0.0 or newer.",
      icon: faGaugeHigh,
      cta: { label: "Choose translation routing", to: "/settings/translator" },
    },
    {
      title: "Know when your work is done",
      body: "Downloads, translations and other long tasks report their progress in Jobs. If something fails, you get a reason and a Retry action when another attempt can help.",
      icon: faListCheck,
    },
    {
      title: "See which providers work best for you",
      body: "Compare provider results, subtitle quality and download activity in System > Statistics. See which providers deliver the best matches and which languages you download most.",
      icon: faChartLine,
      cta: { label: "Explore your statistics", to: "/system/statistics" },
    },
  ],
  "2.6.2": [
    {
      title: "Uploaded subtitles appear before sync finishes",
      body: "A saved upload is listed immediately while automatic sync runs as a separate job. Failed or cancelled sync leaves the uploaded subtitle available, and older sync work cannot replace a newer upload.",
      icon: faDownload,
      cta: { label: "Open your series", to: "/series" },
    },
    {
      title: "One upload dialog for each batch",
      body: "Dropping files into an open upload dialog keeps the existing selection without opening another dialog, including while an archive is expanding. Closing once dismisses it.",
      icon: faFileZipper,
      cta: { label: "Open your movies", to: "/movies" },
    },
    {
      title: "Choose how OpenRouter routes your translations",
      body: "Pick fastest, cheapest, lowest latency or OpenRouter's default. Typed :nitro and :floor shortcuts move into the routing selector when editing finishes, keeping model details and the saved choice consistent. Full shortcut support needs translator service 1.3.4.",
      icon: faSliders,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "Keyboard saves keep your latest settings edit",
      body: "When the Save bar is visible, Enter and Ctrl+S or Cmd+S now include the latest text in the focused field, including fields that finish editing when focus moves away.",
      icon: faSliders,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "History keeps the right server",
      body: "Downloads keep their Sonarr or Radarr owner even if the media lookup fails, so a missing lookup no longer prevents the history entry from being saved.",
      icon: faClockRotateLeft,
      cta: { label: "Open History", to: "/history/series" },
    },
    {
      title: "Disk scans keep sync outputs with their video",
      body: "Keep all still stores one file per sync engine. Disk scans now keep those outputs with the owning video, including existing language-tagged files after a single-language naming change.",
      icon: faSliders,
      cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
    },
    {
      title: "Movie translation jobs show the movie title",
      body: "Movie translations now show the movie's name in the job list, and Gemini receives its overview. Starting a translation from a media page also keeps title and overview lookups with that media's Sonarr or Radarr server.",
      icon: faWandMagicSparkles,
      cta: { label: "Open your movies", to: "/movies" },
    },
    {
      title: "Recover useful OpenRouter translation results",
      body: "Usable partial OpenRouter translations are saved and marked incomplete. Missing translations retain their source text, so review incomplete files. Empty or invalid results still fail, and failed saves preserve the previous subtitle.",
      icon: faWandMagicSparkles,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "Long OpenRouter translation jobs can finish",
      body: "OpenRouter translation jobs can keep running for up to 12 hours. Ten minutes without a successful status response still stops the wait.",
      icon: faClockRotateLeft,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "Translation and edits respect subtitle folders",
      body: "Existing subtitles stay in their current location. New translated or modified subtitles use your configured subtitle folder, including relative and absolute custom folders.",
      icon: faFileZipper,
      cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
    },
    {
      title: "Cancelled Gemini jobs stop retrying",
      body: "Cancelling a Gemini translation no longer retries the request. The existing subtitle stays in place, and temporary progress files are cleaned up.",
      icon: faWandMagicSparkles,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "Updated translation model choices",
      body: "Four known retired Gemini IDs in OpenRouter settings migrate to replacements. Other saved IDs stay unchanged. Removed Grok menu suggestions are not migrated automatically.",
      icon: faWandMagicSparkles,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "One unusable archive no longer stops the search",
      body: "If a catalog-provider archive has no suitable subtitle, Bazarr tries the next candidate without disabling that provider. The search also continues when only one successful subtitle is requested.",
      icon: faDownload,
      cta: { label: "Open Subtitle Hub", to: "/subtitle-hub" },
    },
    {
      title: "Provider errors keep their meaning",
      body: "Provider Hub now preserves quota, login, rate-limit and service errors across its workers, so Bazarr applies the matching pause instead of treating them all as a generic failure.",
      icon: faStore,
      cta: { label: "Open Subtitle Hub", to: "/subtitle-hub" },
    },
    {
      title: "See which server owns a search result",
      body: "When you have multiple Sonarr or multiple Radarr instances, global search shows the owning instance beside that media type\u2019s results.",
      icon: faServer,
      cta: { label: "Open your series", to: "/series" },
    },
    {
      title: "Fewer misleading translation messages",
      body: "Automatic translation checks whether it is enabled and eligible before reporting that a source score is too low.",
      icon: faWandMagicSparkles,
      cta: { label: "Open Translator settings", to: "/settings/translator" },
    },
    {
      title: "Dependency checks match installed versions",
      body: "Source installs no longer request repeated repairs for dependencies that already satisfy the installation requirements. This patch also updates filename parsing, database access, shared UI components and security dependencies.",
      icon: faShieldHalved,
      cta: { label: "Open System Status", to: "/system/status" },
    },
    {
      title: "Provider fixes are delivered separately",
      body: "Reviewed OpenSubtitles.org, OpenSubtitles.com, Titlovi and SubDL updates are in catalog beta. Stable availability follows promotion to main; update the bundles in Subtitle Hub when available.",
      icon: faStore,
      cta: { label: "Open Subtitle Hub", to: "/subtitle-hub" },
    },
  ],
  "2.6.1": [
    {
      title: "History shows your events again",
      body: 'On a large library, "Treat Embedded Subtitles as Downloaded" buried your downloads and upgrades under thousands of Embedded Source records and made History and Wanted pages crawl. Those records are now hidden by default (a switch brings them back), and new database indexes make both pages fast at any size.',
      icon: faClockRotateLeft,
      cta: { label: "Open History", to: "/history/series" },
    },
    ...clockworkSlides,
  ],
  "2.6.0": clockworkSlides,
  "2.5.2": [
    {
      title: "WhisperAI timeouts no longer cut off at 30 seconds",
      body: "WhisperAI transcriptions used to be killed after 30 seconds no matter what response or transcription timeouts you set. Your configured timeouts now drive how long the provider is given, so long jobs run to completion.",
      icon: faWandMagicSparkles,
      cta: { label: "Open Providers", to: "/settings/providers" },
    },
    {
      title: "Configurable Provider Hub worker timeout",
      body: "A new Default worker timeout setting under General > Provider Hub sets the fallback deadline for Hub plugins that do not define their own. Plugins like WhisperAI that declare a longer timeout raise it above this value.",
      icon: faSliders,
      cta: { label: "Open General settings", to: "/settings/general" },
    },
  ],
  "2.5.1": [
    {
      title: "Cleaner multi-server first-run",
      body: "A fresh setup no longer spams connection-refused errors at the default 8989/7878 ports while your real Sonarr/Radarr work. Existing setups self-heal automatically on this upgrade, no action needed.",
      icon: faServer,
      cta: { label: "Open Connections", to: "/settings/connections" },
    },
    {
      title: "Reverse-proxy subpath fixed",
      body: "Running Bazarr+ behind a reverse proxy on a subpath (base_url, e.g. /bazarr) no longer shows a blank page. Static assets now load correctly under the configured prefix.",
      icon: faTowerBroadcast,
    },
    {
      title: "Dependency & security maintenance",
      body: "A round of dependency and security updates across the stack (dynaconf, pillow, apscheduler, numpy, alembic, cloudscraper and more), with no known vulnerabilities outstanding.",
      icon: faShieldHalved,
    },
  ],
  "2.5.0": [
    {
      title: "Multiple Sonarr/Radarr instances",
      body: "Connect any number of Sonarr and Radarr servers to one Bazarr+. Every search, download, sync and webhook stays scoped to the server that owns each show or movie.",
      icon: faServer,
      cta: { label: "Open Connections", to: "/settings/connections" },
    },
    {
      title: "Per-instance subtitle settings",
      body: "Override subzero mods, post-processing, audio sync and keep-lyrics per instance. Bazarr+ resolves the right settings against the media's owning server.",
      icon: faSliders,
      cta: { label: "Open Connections", to: "/settings/connections" },
    },
    {
      title: "Archive uploads & drag-and-drop",
      body: "Drop a .zip, .rar or .7z of subtitles straight into the upload modal, or drag files anywhere onto a show or movie page.",
      icon: faFileZipper,
    },
    {
      title: "Guided first-run setup",
      body: "Fresh installs get a step-by-step wizard: connect Sonarr and Radarr, add Plex or Jellyfin, pick languages, and install subtitle providers, with the provider restart handled and resumed for you. It is skippable and never appears once you are set up.",
      icon: faWandMagicSparkles,
    },
    {
      title: "Hardened and polished",
      body: "SSRF and path-traversal fixes (local/LAN use is unaffected) plus 30+ frontend bug fixes, including a Subtitle Editor crash on plain-HTTP setups.",
      icon: faShieldHalved,
    },
  ],
  "2.4.0": [
    {
      title: "Distribution Hub",
      body: "Serve subtitles through a multi-tenant API with named keys, tiers, and per-key usage metering.",
      icon: faTowerBroadcast,
      cta: { label: "Open Distribution Hub", to: "/distribution-hub" },
    },
    {
      title: "Provider Hub auto-install",
      body: "Opt in to automatically replace built-in providers with their Provider Hub catalog versions at startup. Off by default; manual install from the Marketplace always works.",
      icon: faStore,
      cta: { label: "Open General settings", to: "/settings/general" },
    },
    {
      title: "Combined subtitles",
      body: "Merge subtitles from multiple languages into a single track for side-by-side viewing.",
      icon: faLayerGroup,
      cta: { label: "Open Subtitles settings", to: "/settings/subtitles" },
    },
    {
      title: "Smarter subtitle matching",
      body: "When a release name can't be parsed, Bazarr now falls back to the on-disk filename instead of giving up, so more searches succeed.",
      icon: faWandMagicSparkles,
    },
  ],
};

export function getWhatsNewSlides(version: string): WhatsNewSlide[] {
  return whatsNew[version] ?? [];
}

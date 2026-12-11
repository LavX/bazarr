import { SelectorOption } from "@/components";

type Text = string | number;

type Input<T, N> = {
  type: N;
  key: string;
  defaultValue?: T;
  name?: string;
  description?: string;
  options?: SelectorOption<string>[];
  validation?: {
    rule: (value: string) => string | null;
  };
  condition?: {
    key: string;
    value: boolean;
  };
};

export type AvailableInput =
  | Input<Text, "text">
  | Input<string, "password">
  | Input<boolean, "switch">
  | Input<string, "select">
  | Input<string, "testbutton">
  | Input<Text[], "chips">;

export interface ProviderInfo {
  key: string;
  name?: string;
  description?: string;
  message?: string;
  inputs?: AvailableInput[];
  priority?: number;
  source?: "plugin" | "shipped";
  // For plugin providers, the manifest's declared language codes (alpha3).
  // Shipped providers leave this undefined and rely on provider-languages.json.
  languages?: string[];
}

export const logLevelOptions: SelectorOption<string>[] = [
  { label: "DEBUG", value: "DEBUG" },
  { label: "INFO", value: "INFO" },
  { label: "WARNING", value: "WARNING" },
  { label: "ERROR", value: "ERROR" },
  { label: "CRITICAL", value: "CRITICAL" },
];

export const ProviderList: Readonly<ProviderInfo[]> = [
  {
    key: "addic7ed",
    description: "Requires Anti-Captcha Provider or cookies",
    inputs: [
      {
        type: "text",
        key: "username",
      },
      {
        type: "password",
        key: "password",
      },
      {
        type: "password",
        key: "cookies",
        name: "Cookies, e.g., PHPSESSID=abc; wikisubtitlesuser=xyz; wikisubtitlespass=efg",
      },
      {
        type: "text",
        key: "user_agent",
        name: "User-Agent, e.g., Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:95.0) Gecko/20100101 Firefox/95.0",
      },
      {
        type: "switch",
        key: "vip",
        name: "VIP",
      },
    ],
  },
  {
    key: "animekalesi",
    name: "AnimeKalesi",
    description: "Turkish Anime Series Subtitles Provider",
  },
  {
    key: "animetosho",
    name: "Anime Tosho",
    description:
      "Anime Tosho is a free, completely automated service which mirrors most torrents posted on TokyoTosho's anime category, Nyaa.si's English translated anime category and AniDex's anime category.",
    inputs: [
      {
        type: "text",
        key: "search_threshold",
        defaultValue: 6,
        name: "Search Threshold. Increase if you often cannot find subtitles for your Anime. Note that increasing the value will decrease the performance of the search for each Episode.",
      },
    ],
    message: "Requires AniDB Integration.",
  },
  {
    key: "animesubinfo",
    name: "AnimeSub.info",
    description: "Polish Anime Subtitles Provider",
  },
  {
    key: "autotranslate",
    name: "Auto Translate",
    description:
      "Translates an available local subtitle file or embedded subtitle track using your active Translation engine. Place above lower-priority providers to translate local tracks before falling back to them.",
    inputs: [
      {
        type: "select",
        key: "source_priority",
        name: "Source preference",
        defaultValue: "external_first",
        options: [
          { label: "External subtitles first", value: "external_first" },
          { label: "Embedded tracks first", value: "embedded_first" },
          { label: "External subtitles only", value: "external_only" },
          { label: "Embedded tracks only", value: "embedded_only" },
        ],
      },
      {
        type: "chips",
        key: "preferred_source_languages",
        name: "Preferred source languages (ISO 639-1 codes in priority order, e.g. en, es, de)",
        defaultValue: ["en"],
      },
      {
        type: "switch",
        key: "allow_any_source_language",
        name: "Fall back to any other detected source language",
        defaultValue: true,
      },
      {
        type: "switch",
        key: "verify_source_language",
        name: "Detect and verify source language from subtitle text",
        defaultValue: true,
      },
      {
        type: "switch",
        key: "hi_fallback",
        name: "Use hearing-impaired source as fallback",
        defaultValue: true,
      },
      {
        type: "chips",
        key: "included_codecs",
        name: "Allowed embedded codecs (subrip, ass, webvtt, mov_text). Leave empty to allow all.",
        defaultValue: [],
      },
      {
        type: "text",
        key: "timeout",
        defaultValue: 600,
        name: "Embedded extraction timeout in seconds",
      },
    ],
    message:
      "Uses the active engine, back-end failover order, and cost limits from the Translation page. Results are marked as AI-translated.",
  },
  {
    key: "avistaz",
    name: "AvistaZ",
    description:
      "avistaz.to - AvistaZ is an Asian torrent tracker for HD movies, TV shows and music",
    inputs: [
      {
        type: "password",
        key: "cookies",
        name: "Cookies, e.g., PHPSESSID=abc; wikisubtitlesuser=xyz; wikisubtitlespass=efg",
      },
      {
        type: "text",
        key: "user_agent",
        name: "User-Agent, e.g., Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:95.0) Gecko/20100101 Firefox/95.0",
      },
    ],
  },
  {
    key: "assrt",
    description: "Chinese Subtitles Provider",
    inputs: [
      {
        type: "password",
        key: "token",
      },
    ],
  },
  {
    key: "betaseries",
    name: "BetaSeries",
    description: "French / English Provider for TV Shows Only",
    inputs: [
      {
        type: "password",
        key: "token",
        name: "API KEY",
      },
    ],
  },
  {
    key: "bsplayer",
    name: "BSplayer",
    description:
      "Provider removed from Bazarr because it was causing too many issues.\nIt will always return no subtitles.",
  },
  {
    key: "cinemaz",
    name: "CinemaZ",
    description:
      "cinemaz.to - CinemaZ is a private torrent tracker which is dedicated to little-known\nand cult films that you will not find on other popular torrent resources.",
    inputs: [
      {
        type: "password",
        key: "cookies",
        name: "Cookies, e.g., PHPSESSID=abc; wikisubtitlesuser=xyz; wikisubtitlespass=efg",
      },
      {
        type: "text",
        key: "user_agent",
        name: "User-Agent, e.g., Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:95.0) Gecko/20100101 Firefox/95.0",
      },
    ],
  },
  {
    key: "embeddedsubtitles",
    name: "Embedded Subtitles",
    description:
      "This provider extracts embedded subtitles from your media files. You must disable 'Treat Embedded Subtitles as Downloaded' in Settings -> Subtitles for this provider to work.",
    inputs: [
      {
        type: "chips",
        key: "included_codecs",
        name: "Allowed codecs (subrip, ass, webvtt, mov_text). Leave empty to allow all.",
        defaultValue: [],
      },
      {
        type: "text",
        key: "timeout",
        defaultValue: 600,
        name: "Extraction timeout in seconds",
      },
      {
        type: "switch",
        key: "hi_fallback",
        name: "Use HI subtitles as a fallback (don't enable this if you have a HI language profile)",
      },
      {
        type: "switch",
        key: "unknown_as_fallback",
        name: "Use subtitles with unknown info/language as fallback language",
      },
      {
        type: "text",
        key: "fallback_lang",
        name: "Fallback language",
        defaultValue: "en",
      },
    ],
    message:
      "Warning for cloud users: this provider needs to read the entire file in order to extract subtitles.",
  },
  {
    key: "gestdown",
    name: "Gestdown (Addic7ed proxy)",
    description: "Proxy for Addic7ed website. No need for login or cookies.",
  },
  {
    key: "greeksubs",
    name: "GreekSubs",
    description: "Greek Subtitles Provider",
  },
  {
    key: "greeksubtitles",
    name: "GreekSubtitles",
    description: "Greek Subtitles Provider",
  },
  {
    key: "hdbits",
    name: "HDBits.org",
    description: "Private Tracker Subtitles Provider",
    message:
      "You must have 2FA enabled and whitelist your IP if you are running from a server.",
    inputs: [
      {
        type: "text",
        key: "username",
      },
      {
        type: "password",
        key: "passkey",
        name: "Your profile's passkey",
      },
    ],
  },
  {
    key: "jimaku",
    name: "Jimaku.cc",
    description: "Japanese Subtitles Provider",
    message:
      "API key required. Subtitles stem from various sources and might have quality/timing issues.",
    inputs: [
      {
        type: "password",
        key: "api_key",
        name: "API key",
      },
      {
        type: "switch",
        key: "enable_name_search_fallback",
        name: "Search by name if no AniList ID was determined (Less accurate, required for live action)",
      },
      {
        type: "switch",
        key: "enable_archives_download",
        name: "Also consider archives alongside uncompressed subtitles",
      },
      {
        type: "switch",
        key: "enable_ai_subs",
        name: "Download AI generated subtitles",
      },
    ],
  },
  {
    key: "karagarga",
    name: "Karagarga.in",
    description: "Movie Subtitles Provider (Private Tracker)",
    inputs: [
      {
        type: "text",
        key: "username",
      },
      {
        type: "password",
        key: "password",
      },
      {
        type: "text",
        key: "f_username",
        name: "Forum username",
      },
      {
        type: "password",
        key: "f_password",
        name: "Forum password",
      },
    ],
  },
  {
    key: "ktuvit",
    name: "Ktuvit",
    description: "Hebrew Subtitles Provider",
    inputs: [
      {
        type: "text",
        key: "email",
      },
      {
        type: "password",
        key: "hashed_password",
        name: "Hashed Password",
      },
    ],
  },
  {
    key: "pipocas",
    name: "Pipocas.tv",
    description:
      "Portuguese / Brazilian / English / Spanish Subtitles Provider",
    inputs: [
      {
        type: "text",
        key: "username",
        name: "Username",
      },
      {
        type: "password",
        key: "password",
        name: "Password",
      },
    ],
  },
  {
    key: "legendasdivx",
    name: "LegendasDivx",
    description: "Brazilian / Portuguese Subtitles Provider",
    inputs: [
      {
        type: "text",
        key: "username",
      },
      {
        type: "password",
        key: "password",
      },
      { type: "switch", key: "skip_wrong_fps", name: "Skip Wrong FPS" },
    ],
  },
  {
    key: "legendasnet",
    name: "Legendas.net",
    description: "Brazilian Subtitles Provider",
    inputs: [
      {
        type: "text",
        key: "username",
      },
      {
        type: "password",
        key: "password",
      },
    ],
  },
  {
    key: "napiprojekt",
    description: "Polish Subtitles Provider",
    inputs: [
      {
        type: "switch",
        key: "only_authors",
        name: "Skip subtitles without authors or possibly AI generated",
      },
      {
        type: "switch",
        key: "only_real_names",
        name: "Download subtitles with real name authors only",
      },
    ],
  },
  {
    key: "napisy24",
    description: "Polish Subtitles Provider",
    message:
      "The provided credentials must have API access. Leave empty to use the defaults.",
    inputs: [
      {
        type: "text",
        key: "username",
      },
      {
        type: "password",
        key: "password",
      },
    ],
  },
  { key: "nekur", description: "Latvian Subtitles Provider" },
  {
    key: "opensubtitles",
    name: "OpenSubtitles.org",
    description:
      "Uses web scraper (OpenSubtitles.org login is no longer available). Get it at https://github.com/LavX/opensubtitles-scraper",
    inputs: [
      {
        type: "text",
        key: "scraper_service_url",
        name: "Scraper Service URL",
        defaultValue: "http://localhost:8000",
        description: "URL of the OpenSubtitles scraper service",
      },
      {
        type: "switch",
        key: "skip_wrong_fps",
        name: "Skip Wrong FPS",
        description: "Skip subtitles with mismatched frame rates",
      },
    ],
  },
  {
    key: "opensubtitlescom",
    name: "OpenSubtitles.com",
    inputs: [
      {
        type: "text",
        key: "username",
        validation: {
          rule: (value: string) => {
            if (
              typeof value === "string" &&
              value.length >= 4 &&
              value[0] !== "\n" &&
              value[0] !== "\r" &&
              !/\s/.test(value.slice(1))
            ) {
              const lastAt = value.lastIndexOf("@");
              if (lastAt >= 2 && lastAt < value.length - 1) {
                return "Invalid Username. Do not use your e-mail.";
              }
            }
            return null;
          },
        },
      },
      {
        type: "password",
        key: "password",
      },
      {
        type: "switch",
        key: "use_hash",
        name: "Use Hash",
      },
      {
        type: "switch",
        key: "include_ai_translated",
        name: "Include subtitles generated by opensubtitles.com's AI translation service in search results",
      },
      {
        type: "switch",
        key: "include_machine_translated",
        name: "Include subtitles machine translated by users in search results",
      },
    ],
  },
  {
    key: "prijevodionline",
    name: "Prijevodi Online",
    description: "Prijevodi Online website. No need for login or cookies.",
  },
  {
    key: "regielive",
    name: "RegieLive",
    description: "Romanian Subtitles Provider",
  },
  {
    key: "soustitreseu",
    name: "Sous-Titres.eu",
    description: "Mostly French Subtitles Provider",
  },
  {
    key: "subclub",
    name: "SubClub.eu",
    description: "Estonian Subtitles Provider",
  },
  {
    key: "subdl",
    inputs: [
      {
        type: "password",
        key: "api_key",
      },
      {
        type: "switch",
        key: "anime_mode",
        name: "Anime mode (extra searches for absolute episode numbers and subtitle packs, uses more API calls)",
      },
    ],
  },
  {
    key: "subf2m",
    name: "subf2m.co",
    inputs: [
      {
        type: "switch",
        key: "verify_ssl",
        name: "Verify SSL",
        defaultValue: true,
      },
      {
        type: "text",
        key: "user_agent",
        name: "User-agent header",
      },
    ],
    message: "Make sure to use a unique and credible user agent.",
  },
  {
    key: "subsource",
    name: "subsource.net",
    message:
      "API key is  required. You can create your own API key on your Subsource profile page.",
    inputs: [
      {
        type: "password",
        key: "apikey",
        name: "API key",
      },
    ],
  },
  {
    key: "subsarr",
    name: "Subsarr",
    description:
      "Self-hosted Subscene subtitle provider. (requires slimcdk/subsarr https://github.com/slimcdk/subsarr)",
    inputs: [
      {
        type: "text",
        key: "base_url",
        name: "Base URL",
      },
    ],
  },
  {
    key: "subssabbz",
    name: "Subs.sab.bz",
    description: "Bulgarian Subtitles Provider",
  },
  {
    key: "subs4free",
    name: "Subs4Free",
    description: "Greek Subtitles Provider. Broken, may not work for some.",
  },
  {
    key: "subs4series",
    name: "Subs4Series",
    description:
      "Greek Subtitles Provider.\nRequires anti-captcha provider to solve captchas for each download.",
  },
  {
    key: "subsro",
    name: "Subs.ro",
    description: "Romanian Subtitles Provider",
    message:
      "API key required. Get your key from Subs.ro website: https://subs.ro/api",
    inputs: [
      {
        type: "password",
        key: "api_key",
        name: "API Key",
      },
    ],
  },
  {
    key: "subsunacs",
    name: "Subsunacs.net",
    description: "Bulgarian Subtitles Provider",
  },
  { key: "subsynchro", description: "French Subtitles Provider" },
  {
    key: "subtis",
    name: "Subtis",
    description: "Spanish Subtitles Provider for Movies",
    message: "No configuration required. Spanish subtitles only.",
  },
  {
    key: "subtitrarinoi",
    name: "Subtitrari-noi.ro",
    description: "Romanian Subtitles Provider",
  },
  {
    key: "subtitriid",
    name: "subtitri.id.lv",
    description: "Latvian Subtitles Provider",
  },
  {
    key: "subtitulamostv",
    name: "Subtitulamos.tv",
    description: "Spanish Subtitles Provider",
  },
  {
    key: "subx",
    name: "SubX",
    description:
      "SubX API is a search and download API for Subdivx, a LatAm Spanish / Spanish Subtitles Provider",
    message:
      "API key required. Get your key from SubX website: https://subx-api.duckdns.org/",
    inputs: [
      {
        type: "password",
        key: "api_key",
        name: "API Key",
      },
    ],
  },
  { key: "supersubtitles" },
  {
    key: "titlovi",
    inputs: [
      {
        type: "text",
        key: "username",
      },
      {
        type: "password",
        key: "password",
      },
    ],
  },
  {
    key: "titrari",
    name: "Titrari.ro",
    description: "Mostly Romanian Subtitles Provider",
  },
  {
    key: "titulky",
    name: "Titulky.com",
    description: "CZ/SK Subtitles Provider. Available only with VIP.",
    inputs: [
      {
        type: "text",
        key: "username",
      },
      {
        type: "password",
        key: "password",
      },
      {
        type: "switch",
        key: "approved_only",
        name: "Skip unapproved subtitles",
      },
      {
        type: "switch",
        key: "skip_wrong_fps",
        name: "Skip subtitles with mismatched fps to video's",
      },
    ],
  },
  {
    key: "turkcealtyaziorg",
    name: "Turkcealtyazi.org",
    description: "Turkish Subtitles Provider",
    message:
      "For requests coming from outside of Turkey, cookies and user agent are required. Especially cf_clearance cookie.",
    inputs: [
      {
        type: "password",
        key: "cookies",
        name: "Cookies, e.g., PHPSESSID=abc; wikisubtitlesuser=xyz; wikisubtitlespass=efg",
      },
      {
        type: "text",
        key: "user_agent",
        name: "User-Agent, e.g., Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:95.0) Gecko/20100101 Firefox/95.0",
      },
    ],
  },
  { key: "tvsubtitles", name: "TVSubtitles" },
  {
    key: "whisperai",
    name: "Whisper",
    description: "AI Generated Subtitles powered by Whisper",
    inputs: [
      {
        type: "text",
        key: "endpoint",
        defaultValue: "http://127.0.0.1:9000",
        name: "Whisper ASR Docker Endpoint",
      },
      {
        type: "text",
        key: "response",
        defaultValue: 5,
        name: "Connection/response timeout in seconds",
      },
      {
        type: "text",
        key: "timeout",
        defaultValue: 3600,
        name: "Transcription/translation timeout in seconds",
      },
      {
        type: "select",
        key: "loglevel",
        name: "Logging level",
        options: logLevelOptions,
      },
      {
        type: "switch",
        key: "pass_video_name",
        name: "Pass video filename to Whisper (for logging)",
        defaultValue: false,
      },
      {
        type: "testbutton",
        key: "whisperai",
        name: "Test Connection button",
      },
    ],
  },
  { key: "wizdom", description: "Wizdom.xyz Subtitles Provider" },
  {
    key: "yavkanet",
    name: "Yavka.net",
    description: "Bulgarian Subtitles Provider",
  },
  { key: "yifysubtitles", name: "YIFY Subtitles" },
  {
    key: "zimuku",
    name: "Zimuku",
    description: "Chinese Subtitles Provider. Anti-captcha required.",
  },
];

export const IntegrationList: Readonly<ProviderInfo[]> = [
  {
    key: "anidb",
    name: "AniDB",
    description:
      "AniDB is non-profit database of anime information that is freely open to the public.",
    inputs: [
      {
        type: "text",
        key: "api_client",
        name: "API Client",
      },
      {
        type: "text",
        key: "api_client_ver",
        name: "API Client Version",
      },
    ],
  },
  {
    key: "omdb",
    name: "OMDB",
    description:
      "Optional metadata key. Resolves title and year for titles that are not in your local library so the OpenSubtitles-compatible endpoint can match out-of-library content. Free tier allows 1000 requests/day at omdbapi.com.",
    inputs: [
      {
        type: "password",
        key: "apikey",
        name: "OMDB API Key",
      },
    ],
  },
];

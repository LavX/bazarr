export enum QueryKeys {
  Discover = "discover",
  Movies = "movies",
  Episodes = "episodes",
  Series = "series",
  Sports = "sports",
  Badges = "badges",
  FileSystem = "file-system",
  System = "system",
  Settings = "settings",
  Subtitles = "subtitles",
  SubtitleTrash = "subtitle-trash",
  Contents = "contents",
  EmbeddedHidden = "embedded-hidden",
  Providers = "providers",
  ProviderHub = "provider-hub",
  Plugins = "plugins",
  PluginSettings = "plugin-settings",
  DistributionHub = "distribution-hub",
  ArrInstances = "arr-instances",
  Languages = "languages",
  LanguagesProfiles = "languages-profiles",
  Blacklist = "blacklist",
  Search = "search",
  Actions = "actions",
  Announcements = "announcements",
  Tasks = "tasks",
  Jobs = "jobs",
  Backups = "backups",
  Logs = "logs",
  Infos = "infos",
  History = "history",
  Wanted = "wanted",
  Range = "range",
  All = "all",
  Plex = "plex",
  Seerr = "seerr",
  Translator = "translator",
  Translation = "translation",
  Users = "users",
  Roles = "roles",
  Passkeys = "passkeys",
}

// Separate from the Series prefix: library-wide series events must not reload
// the full history used by subtitle score badges.
export const episodesHistoryKey = (seriesId?: number) =>
  [QueryKeys.Episodes, QueryKeys.History, QueryKeys.Series, seriesId] as const;

export const subtitleContentsQueryKeys = {
  root: [QueryKeys.Subtitles, QueryKeys.Contents] as const,
  media: (mediaType: FormType.ModifySubtitle["type"], mediaId: number) =>
    [...subtitleContentsQueryKeys.root, mediaType, mediaId] as const,
  file: (
    mediaType: FormType.ModifySubtitle["type"],
    mediaId: number,
    path: string,
  ) => [...subtitleContentsQueryKeys.media(mediaType, mediaId), path] as const,
  path: (path: string) => [...subtitleContentsQueryKeys.root, path] as const,
};

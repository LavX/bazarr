import {
  createContext,
  FunctionComponent,
  lazy,
  useContext,
  useEffect,
  useMemo,
} from "react";
import { createBrowserRouter, Navigate, RouterProvider } from "react-router";
import {
  faClock,
  faClosedCaptioning,
  faCogs,
  faCompass,
  faExclamationTriangle,
  faFileExcel,
  faFilm,
  faLanguage,
  faLaptop,
  faPlay,
  faPlug,
  faStore,
  faTowerBroadcast,
  faTrophy,
} from "@fortawesome/free-solid-svg-icons";
import { useBadges, usePermissions } from "@/apis/hooks";
import { usePluginUiSlots } from "@/apis/hooks/plugins";
import { usePluginSettingsPages } from "@/apis/hooks/pluginSettings";
import { useMediaNavigation } from "@/apis/hooks/site";
import { useTranslationRouteStatus } from "@/apis/hooks/translation";
import App from "@/App";
import { Lazy } from "@/components/async";
import { resolvePluginSlotIcon } from "@/components/PluginSlotIcons";
import AccountView from "@/pages/Account";
import Authentication from "@/pages/Authentication";
import DiscoverView from "@/pages/Discover";
import NotFound from "@/pages/errors/NotFound";
import { Environment } from "@/utilities";
import { hasPermission } from "@/utilities/permissions";
import ArrMediaRoute from "./ArrMediaRoute";
import { pruneRoutes, routePermission } from "./permissions";
import Redirector from "./Redirector";
import { RouterNames } from "./RouterNames";
import TranslationGate from "./TranslationGate";
import TranslationSettingsRoute, {
  TranslationRedirect,
} from "./TranslationSettingsRoute";
import { CustomRouteObject } from "./type";

function lazyRoute<P extends object = Record<string, never>>(
  loader: () => Promise<{ default: FunctionComponent<P> }>,
): FunctionComponent<P> {
  const Component = lazy(loader);
  const Wrapped: FunctionComponent<P> = (props) => (
    <Lazy>
      <Component {...props} />
    </Lazy>
  );
  return Wrapped;
}

const BlacklistMoviesView = lazyRoute(() => import("@/pages/Blacklist/Movies"));
const BlacklistSeriesView = lazyRoute(() => import("@/pages/Blacklist/Series"));
const BlacklistSportsView = lazyRoute(() => import("@/pages/Blacklist/Sports"));
const DistributionHubView = lazyRoute(() => import("@/pages/DistributionHub"));
const Episodes = lazyRoute(() => import("@/pages/Episodes"));
const MoviesHistoryView = lazyRoute(() => import("@/pages/History/Movies"));
const SeriesHistoryView = lazyRoute(() => import("@/pages/History/Series"));
const SportsHistoryView = lazyRoute(() => import("@/pages/History/Sports"));
const SubtitleTrashView = lazyRoute(() => import("@/pages/History/Trash"));
const MovieView = lazyRoute(() => import("@/pages/Movies"));
const MovieDetailView = lazyRoute(() => import("@/pages/Movies/Details"));
const PluginHubView = lazyRoute(() => import("@/pages/PluginHub"));
const PluginPageView = lazyRoute(() => import("@/pages/PluginPage"));
const SeriesView = lazyRoute(() => import("@/pages/Series"));
const SettingsConnectionsView = lazyRoute(
  () => import("@/pages/Settings/Connections"),
);
const SettingsGeneralView = lazyRoute(() => import("@/pages/Settings/General"));
const SettingsLanguagesView = lazyRoute(
  () => import("@/pages/Settings/Languages"),
);
const SettingsNotificationsView = lazyRoute(
  () => import("@/pages/Settings/Notifications"),
);
const PluginSettingsView = lazyRoute(
  () => import("@/pages/Settings/PluginSettings"),
);
const SettingsProvidersView = lazyRoute(
  () => import("@/pages/Settings/Providers"),
);
const SettingsSchedulerView = lazyRoute(
  () => import("@/pages/Settings/Scheduler"),
);
const SettingsSubtitlesView = lazyRoute(
  () => import("@/pages/Settings/Subtitles"),
);
const SettingsUIView = lazyRoute(() => import("@/pages/Settings/UI"));
const SettingsUsersView = lazyRoute(() => import("@/pages/Settings/Users"));
const SettingsWhisperAIView = lazyRoute(
  () => import("@/pages/Settings/WhisperAI"),
);
const OnboardingWizardView = lazyRoute(
  () => import("@/pages/Setup/OnboardingWizard"),
);
const SourceLeagueDetailView = lazyRoute(async () => ({
  default: (await import("@/pages/SourceDetail")).SourceLeagueDetailView,
}));
const SourceMovieDetailView = lazyRoute(async () => ({
  default: (await import("@/pages/SourceDetail")).SourceMovieDetailView,
}));
const SourceSeriesDetailView = lazyRoute(async () => ({
  default: (await import("@/pages/SourceDetail")).SourceSeriesDetailView,
}));
const Sports = lazyRoute(() => import("@/pages/Sports"));
const SportsEvents = lazyRoute(() => import("@/pages/SportsEvents"));
const SystemAnnouncementsView = lazyRoute(
  () => import("@/pages/System/Announcements"),
);
const SystemBackupsView = lazyRoute(() => import("@/pages/System/Backups"));
const SystemLogsView = lazyRoute(() => import("@/pages/System/Logs"));
const SystemProvidersView = lazyRoute(() => import("@/pages/System/Providers"));
const SystemReleasesView = lazyRoute(() => import("@/pages/System/Releases"));
const SystemTasksView = lazyRoute(() => import("@/pages/System/Tasks"));
const TranslationView = lazyRoute(() => import("@/pages/Translation"));
const WantedMoviesView = lazyRoute(() => import("@/pages/Wanted/Movies"));
const WantedSeriesView = lazyRoute(() => import("@/pages/Wanted/Series"));
const WantedSportsView = lazyRoute(() => import("@/pages/Wanted/Sports"));

const StatisticsView = lazy(() => import("@/pages/Statistics"));
const SystemStatusView = lazy(() => import("@/pages/System/Status"));
const SubtitleEditor = lazy(() => import("@/pages/SubtitleEditor"));
const SubtitleEditorPage = lazy(
  () => import("@/pages/SubtitleEditor/EditorPage"),
);
const SubtitlesManagerView = lazy(() => import("@/pages/Subtitles"));

const SeriesIndexRoute: FunctionComponent = () => {
  const { folderSeries } = useMediaNavigation();
  return (
    <ArrMediaRoute kind="sonarr" sourceBrowsable={folderSeries}>
      <SeriesView />
    </ArrMediaRoute>
  );
};

const MoviesIndexRoute: FunctionComponent = () => {
  const { folderMovies } = useMediaNavigation();
  return (
    <ArrMediaRoute kind="radarr" sourceBrowsable={folderMovies}>
      <MovieView />
    </ArrMediaRoute>
  );
};

const SeriesHistoryRoute: FunctionComponent = () => {
  const { sonarr, seriesActivity } = useMediaNavigation();
  return !sonarr && seriesActivity ? (
    <SeriesHistoryView />
  ) : (
    <ArrMediaRoute kind="sonarr">
      <SeriesHistoryView />
    </ArrMediaRoute>
  );
};

const MoviesHistoryRoute: FunctionComponent = () => {
  const { radarr, movieActivity } = useMediaNavigation();
  return !radarr && movieActivity ? (
    <MoviesHistoryView />
  ) : (
    <ArrMediaRoute kind="radarr">
      <MoviesHistoryView />
    </ArrMediaRoute>
  );
};

const WantedSeriesRoute: FunctionComponent = () => {
  const { folderSeries } = useMediaNavigation();
  return folderSeries ? (
    <WantedSeriesView />
  ) : (
    <ArrMediaRoute kind="sonarr">
      <WantedSeriesView />
    </ArrMediaRoute>
  );
};

const WantedMoviesRoute: FunctionComponent = () => {
  const { folderMovies } = useMediaNavigation();
  return folderMovies ? (
    <WantedMoviesView />
  ) : (
    <ArrMediaRoute kind="radarr">
      <WantedMoviesView />
    </ArrMediaRoute>
  );
};

const BlacklistSeriesRoute: FunctionComponent = () => {
  const { seriesActivity } = useMediaNavigation();
  return seriesActivity ? (
    <BlacklistSeriesView />
  ) : (
    <ArrMediaRoute kind="sonarr">
      <BlacklistSeriesView />
    </ArrMediaRoute>
  );
};

const BlacklistMoviesRoute: FunctionComponent = () => {
  const { movieActivity } = useMediaNavigation();
  return movieActivity ? (
    <BlacklistMoviesView />
  ) : (
    <ArrMediaRoute kind="radarr">
      <BlacklistMoviesView />
    </ArrMediaRoute>
  );
};

// Static route tree passed to createBrowserRouter so live badge, settings, or
// navigation updates never tear down and rebuild the router instance.
const STATIC_ROUTES: CustomRouteObject[] = [
  {
    path: "/",
    element: <App></App>,
    children: [
      {
        index: true,
        element: <Redirector></Redirector>,
      },
      {
        path: "discover",
        permission: "discover.search",
        element: <DiscoverView />,
      },
      {
        path: "series",
        permission: "library.read",
        children: [
          {
            index: true,
            element: <SeriesIndexRoute />,
          },
          {
            path: "source/:id",
            element: <SourceSeriesDetailView />,
          },
          {
            path: ":id",
            element: (
              <ArrMediaRoute kind="sonarr">
                <Episodes />
              </ArrMediaRoute>
            ),
          },
        ],
      },
      {
        path: "movies",
        permission: "library.read",
        children: [
          {
            index: true,
            element: <MoviesIndexRoute />,
          },
          {
            path: "source/:id",
            element: <SourceMovieDetailView />,
          },
          {
            path: ":id",
            element: (
              <ArrMediaRoute kind="radarr">
                <MovieDetailView />
              </ArrMediaRoute>
            ),
          },
        ],
      },
      {
        path: "sports",
        permission: "library.read",
        children: [
          { index: true, element: <Sports /> },
          { path: "source/:id", element: <SourceLeagueDetailView /> },
          { path: ":id", element: <SportsEvents /> },
        ],
      },
      {
        path: "subtitles",
        permission: "library.read",
        element: (
          <Lazy>
            <SubtitlesManagerView />
          </Lazy>
        ),
      },
      {
        path: "history",
        permission: "library.read",
        children: [
          {
            path: "sports",
            element: <SportsHistoryView></SportsHistoryView>,
          },
          {
            path: "series",
            element: <SeriesHistoryRoute />,
          },
          {
            path: "movies",
            element: <MoviesHistoryRoute />,
          },
          {
            path: "trash",
            element: <SubtitleTrashView />,
          },
          {
            path: "stats",
            element: <Navigate to="/system/statistics" replace />,
          },
        ],
      },
      {
        path: "wanted",
        permission: "library.read",
        children: [
          {
            path: "sports",
            element: <WantedSportsView></WantedSportsView>,
          },
          {
            path: "series",
            element: <WantedSeriesRoute />,
          },
          {
            path: "movies",
            element: <WantedMoviesRoute />,
          },
        ],
      },
      {
        path: "blacklist",
        permission: "library.read",
        children: [
          {
            path: "sports",
            element: <BlacklistSportsView></BlacklistSportsView>,
          },
          {
            path: "series",
            element: <BlacklistSeriesRoute />,
          },
          {
            path: "movies",
            element: <BlacklistMoviesRoute />,
          },
        ],
      },
      {
        path: "subtitle-hub",
        permission: "admin",
        element: <SettingsProvidersView></SettingsProvidersView>,
      },
      {
        path: "plugin-hub",
        permission: "admin",
        element: <PluginHubView></PluginHubView>,
      },
      {
        path: "plugins",
        permission: "admin",
        element: <Navigate to="/plugin-hub" replace />,
      },
      {
        path: "plugins/:pluginId/:panelId",
        permission: "admin",
        element: <PluginPageView />,
      },
      {
        path: "translation",
        permission: "subtitles.translate",
        element: (
          <TranslationGate>
            <TranslationView />
          </TranslationGate>
        ),
      },
      {
        path: "distribution-hub",
        permission: "admin",
        element: <DistributionHubView></DistributionHubView>,
      },
      {
        path: "settings",
        permission: "admin",
        children: [
          {
            path: "discover",
            element: (
              <Navigate to="/subtitle-hub?tab=my-providers#metadata" replace />
            ),
          },
          {
            path: "connections",
            element: <SettingsConnectionsView></SettingsConnectionsView>,
          },
          {
            path: "sonarr",
            element: <Navigate to="/settings/connections#sonarr" replace />,
          },
          {
            path: "radarr",
            element: <Navigate to="/settings/connections#radarr" replace />,
          },
          {
            path: "plex",
            element: <Navigate to="/settings/connections#plex" replace />,
          },
          {
            path: "jellyfin",
            element: <Navigate to="/settings/connections#jellyfin" replace />,
          },
          {
            path: "instances",
            element: <Navigate to="/settings/connections" replace />,
          },
          {
            path: "languages",
            element: <SettingsLanguagesView></SettingsLanguagesView>,
          },
          {
            path: "subtitles",
            element: <SettingsSubtitlesView></SettingsSubtitlesView>,
          },
          {
            path: "plugins",
            element: <Navigate to="/plugin-hub" replace />,
          },
          {
            path: "plugins/:pluginId",
            element: <PluginSettingsView></PluginSettingsView>,
          },
          {
            // The WhisperAI page now comes from its plugin manifest.
            path: "whisperai",
            element: <SettingsWhisperAIView></SettingsWhisperAIView>,
          },
          {
            path: "translator",
            element: <TranslationSettingsRoute />,
          },
          {
            path: "translation",
            element: <TranslationRedirect />,
          },
          {
            path: "external",
            element: <Navigate to="/distribution-hub" replace />,
          },
          {
            path: "general",
            element: <SettingsGeneralView></SettingsGeneralView>,
          },
          {
            path: "users",
            element: <SettingsUsersView></SettingsUsersView>,
          },
          {
            path: "notifications",
            element: <SettingsNotificationsView></SettingsNotificationsView>,
          },
          {
            path: "scheduler",
            element: <SettingsSchedulerView></SettingsSchedulerView>,
          },
          {
            path: "ui",
            element: <SettingsUIView></SettingsUIView>,
          },
          {
            path: "providers",
            element: <Navigate to="/subtitle-hub" replace />,
          },
        ],
      },
      {
        path: "system",
        permission: "admin",
        children: [
          {
            path: "statistics",
            element: (
              <Lazy>
                <StatisticsView></StatisticsView>
              </Lazy>
            ),
          },
          {
            path: "tasks",
            element: <SystemTasksView></SystemTasksView>,
          },
          {
            path: "logs",
            element: <SystemLogsView></SystemLogsView>,
          },
          {
            path: "providers",
            element: <SystemProvidersView></SystemProvidersView>,
          },
          {
            path: "backup",
            element: <SystemBackupsView></SystemBackupsView>,
          },
          {
            path: "status",
            element: (
              <Lazy>
                <SystemStatusView></SystemStatusView>
              </Lazy>
            ),
          },
          {
            path: "releases",
            element: <SystemReleasesView></SystemReleasesView>,
          },
          {
            path: "announcements",
            element: <SystemAnnouncementsView></SystemAnnouncementsView>,
          },
        ],
      },
      {
        path: "account",
        element: <AccountView />,
      },
      {
        path: "subtitles/preview/:mediaType/:mediaId/:language",
        permission: "library.read",
        element: (
          <Lazy>
            <SubtitleEditor></SubtitleEditor>
          </Lazy>
        ),
      },
      {
        path: "subtitles/edit/:mediaType/:mediaId/:language",
        permission: "subtitles.write",
        element: (
          <Lazy>
            <SubtitleEditorPage></SubtitleEditorPage>
          </Lazy>
        ),
      },
      {
        path: "*",
        element: <NotFound></NotFound>,
      },
    ],
  },
  {
    path: RouterNames.Auth,
    element: <Authentication></Authentication>,
  },
  {
    path: "/setup",
    permission: "admin",
    element: <OnboardingWizardView></OnboardingWizardView>,
  },
  {
    path: "/setup/:stepKey",
    permission: "admin",
    element: <OnboardingWizardView></OnboardingWizardView>,
  },
];

export function useUnfilteredRoutes(): CustomRouteObject[] {
  const { data } = useBadges();
  const {
    series,
    movies,
    sports,
    seriesActivity,
    movieActivity,
    sportsActivity,
    sonarrBadges,
    radarrBadges,
    sportarrBadges,
    folderSeriesSearchable,
    folderMoviesSearchable,
    folderSportsSearchable,
  } = useMediaNavigation();
  const { runtime } = useTranslationRouteStatus();
  const translationReady = runtime === "ready";
  const { data: pluginSettingsPages } = usePluginSettingsPages();
  const { data: pluginUiSlots } = usePluginUiSlots();
  const pluginSettingsRoutes = useMemo<CustomRouteObject[]>(
    () =>
      (pluginSettingsPages ?? []).map((page) => ({
        path: `plugins/${encodeURIComponent(page.plugin_id)}`,
        name: page.title || page.plugin_id,
        permission: "admin",
        element: (
          <PluginSettingsView pluginId={page.plugin_id}></PluginSettingsView>
        ),
      })),
    [pluginSettingsPages],
  );
  const pluginPageRoutes = useMemo<CustomRouteObject[]>(
    () =>
      (pluginUiSlots?.pages ?? []).map((page) => ({
        path: `plugins/${encodeURIComponent(page.plugin_id)}/${encodeURIComponent(page.id)}`,
        name: page.label,
        icon: resolvePluginSlotIcon(page.icon),
        permission: "admin",
        element: <PluginPageView />,
      })),
    [pluginUiSlots?.pages],
  );

  return useMemo(
    () => [
      {
        path: "/",
        element: <App></App>,
        children: [
          {
            index: true,
            element: <Redirector></Redirector>,
          },
          {
            icon: faCompass,
            name: "Discover",
            path: "discover",
            permission: "discover.search",
            element: <DiscoverView />,
          },
          {
            icon: faPlay,
            name: "My series",
            path: "series",
            permission: "library.read",
            badge: sonarrBadges ? data?.sonarr_signalr : undefined,
            hidden: !series,
            children: [
              {
                index: true,
                element: <SeriesIndexRoute />,
              },
              {
                path: "source/:id",
                element: <SourceSeriesDetailView />,
              },
              {
                path: ":id",
                element: (
                  <ArrMediaRoute kind="sonarr">
                    <Episodes />
                  </ArrMediaRoute>
                ),
              },
            ],
          },
          {
            icon: faFilm,
            name: "My movies",
            path: "movies",
            permission: "library.read",
            badge: radarrBadges ? data?.radarr_signalr : undefined,
            hidden: !movies,
            children: [
              {
                index: true,
                element: <MoviesIndexRoute />,
              },
              {
                path: "source/:id",
                element: <SourceMovieDetailView />,
              },
              {
                path: ":id",
                element: (
                  <ArrMediaRoute kind="radarr">
                    <MovieDetailView />
                  </ArrMediaRoute>
                ),
              },
            ],
          },
          {
            icon: faTrophy,
            name: "Sports",
            path: "sports",
            permission: "library.read",
            // The event stream's live state, the counterpart of the SignalR
            // badges on Series and Movies. The endpoint has reported it all
            // along and the nav never showed it, so there was no way to see at
            // a glance whether Bazarr was still connected to Sportarr.
            badge: sportarrBadges ? data?.sportarr_sse : undefined,
            hidden: !sports,
            children: [
              { index: true, element: <Sports /> },
              { path: "source/:id", element: <SourceLeagueDetailView /> },
              { path: ":id", element: <SportsEvents /> },
            ],
          },
          {
            icon: faClosedCaptioning,
            name: "Subtitles",
            path: "subtitles",
            permission: "library.read",
            hidden: !seriesActivity && !movieActivity && !sportsActivity,
            element: (
              <Lazy>
                <SubtitlesManagerView />
              </Lazy>
            ),
          },
          {
            icon: faClock,
            name: "History",
            path: "history",
            permission: "library.read",
            hidden: !seriesActivity && !movieActivity && !sportsActivity,
            children: [
              {
                path: "sports",
                name: "Sports",
                hidden: !sportsActivity,
                element: <SportsHistoryView></SportsHistoryView>,
              },
              {
                path: "series",
                name: "Episodes",
                hidden: !seriesActivity,
                element: <SeriesHistoryRoute />,
              },
              {
                path: "movies",
                name: "Movies",
                hidden: !movieActivity,
                element: <MoviesHistoryRoute />,
              },
              {
                path: "trash",
                name: "Trash",
                element: <SubtitleTrashView />,
              },
              {
                // Statistics lived here through 2.6, so old bookmarks point at it.
                path: "stats",
                hidden: true,
                element: <Navigate to="/system/statistics" replace />,
              },
            ],
          },
          {
            icon: faExclamationTriangle,
            name: "Missing",
            path: "wanted",
            permission: "library.read",
            hidden: !seriesActivity && !movieActivity && !sportsActivity,
            children: [
              {
                path: "sports",
                name: "Sports",
                hidden: !sportsActivity,
                badge:
                  sportarrBadges || folderSportsSearchable
                    ? data?.sports
                    : undefined,
                element: <WantedSportsView></WantedSportsView>,
              },
              {
                name: "Episodes",
                path: "series",
                badge: sonarrBadges
                  ? data?.episodes
                  : folderSeriesSearchable
                    ? data?.source_episodes
                    : undefined,
                hidden: !seriesActivity,
                element: <WantedSeriesRoute />,
              },
              {
                name: "Movies",
                path: "movies",
                badge: radarrBadges
                  ? data?.movies
                  : folderMoviesSearchable
                    ? data?.source_movies
                    : undefined,
                hidden: !movieActivity,
                element: <WantedMoviesRoute />,
              },
            ],
          },
          {
            icon: faFileExcel,
            name: "Excluded",
            path: "blacklist",
            permission: "library.read",
            hidden: !seriesActivity && !movieActivity && !sportsActivity,
            children: [
              {
                path: "sports",
                name: "Sports",
                hidden: !sportsActivity,
                element: <BlacklistSportsView></BlacklistSportsView>,
              },
              {
                path: "series",
                name: "Episodes",
                hidden: !seriesActivity,
                element: <BlacklistSeriesRoute />,
              },
              {
                path: "movies",
                name: "Movies",
                hidden: !movieActivity,
                element: <BlacklistMoviesRoute />,
              },
            ],
          },
          {
            icon: faStore,
            name: "Subtitle Hub",
            path: "subtitle-hub",
            permission: "admin",
            element: <SettingsProvidersView></SettingsProvidersView>,
          },
          {
            icon: faPlug,
            name: "Plugin Hub",
            path: "plugin-hub",
            permission: "admin",
            element: <PluginHubView></PluginHubView>,
          },
          ...pluginPageRoutes,
          {
            icon: faLanguage,
            name: "Translation",
            path: "translation",
            permission: "subtitles.translate",
            // Out of the navigation while the runtime is off; the gate makes
            // its address Not Found. See TranslationGate for why the route
            // itself is always here.
            hidden: !translationReady,
            element: (
              <TranslationGate>
                <TranslationView />
              </TranslationGate>
            ),
          },
          {
            icon: faTowerBroadcast,
            name: "Distribution Hub",
            path: "distribution-hub",
            permission: "admin",
            element: <DistributionHubView></DistributionHubView>,
          },
          {
            icon: faCogs,
            name: "Settings",
            path: "settings",
            permission: "admin",
            children: [
              {
                path: "discover",
                hidden: true,
                element: (
                  <Navigate
                    to="/subtitle-hub?tab=my-providers#metadata"
                    replace
                  />
                ),
              },
              {
                path: "connections",
                name: "Connections",
                element: <SettingsConnectionsView></SettingsConnectionsView>,
              },
              {
                path: "sonarr",
                hidden: true,
                element: <Navigate to="/settings/connections#sonarr" replace />,
              },
              {
                path: "radarr",
                hidden: true,
                element: <Navigate to="/settings/connections#radarr" replace />,
              },
              {
                path: "plex",
                hidden: true,
                element: <Navigate to="/settings/connections#plex" replace />,
              },
              {
                path: "jellyfin",
                hidden: true,
                element: (
                  <Navigate to="/settings/connections#jellyfin" replace />
                ),
              },
              {
                path: "instances",
                hidden: true,
                element: <Navigate to="/settings/connections" replace />,
              },
              {
                divider: "Subtitles",
                path: "languages",
                name: "Languages",
                element: <SettingsLanguagesView></SettingsLanguagesView>,
              },
              {
                path: "subtitles",
                name: "Subtitles",
                element: <SettingsSubtitlesView></SettingsSubtitlesView>,
              },
              {
                path: "plugins",
                hidden: true,
                element: <Navigate to="/plugin-hub" replace />,
              },
              ...pluginSettingsRoutes,
              {
                path: "whisperai",
                hidden: true,
                element: <SettingsWhisperAIView></SettingsWhisperAIView>,
              },
              {
                path: "translator",
                hidden: true,
                element: <TranslationSettingsRoute />,
              },
              {
                // The page lived under Settings while it was being built.
                path: "translation",
                hidden: true,
                element: <TranslationRedirect />,
              },
              {
                path: "external",
                hidden: true,
                element: <Navigate to="/distribution-hub" replace />,
              },
              {
                divider: "Application",
                path: "general",
                name: "General",
                element: <SettingsGeneralView></SettingsGeneralView>,
              },
              {
                path: "users",
                name: "Users",
                element: <SettingsUsersView></SettingsUsersView>,
              },
              {
                path: "notifications",
                name: "Notifications",
                element: (
                  <SettingsNotificationsView></SettingsNotificationsView>
                ),
              },
              {
                path: "scheduler",
                name: "Scheduler",
                element: <SettingsSchedulerView></SettingsSchedulerView>,
              },
              {
                path: "ui",
                name: "UI",
                element: <SettingsUIView></SettingsUIView>,
              },
              {
                path: "providers",
                hidden: true,
                element: <Navigate to="/subtitle-hub" replace />,
              },
            ],
          },
          {
            icon: faLaptop,
            name: "System",
            path: "system",
            permission: "admin",
            children: [
              {
                path: "statistics",
                name: "Statistics",
                element: (
                  <Lazy>
                    <StatisticsView></StatisticsView>
                  </Lazy>
                ),
              },
              {
                path: "tasks",
                name: "Tasks",
                element: <SystemTasksView></SystemTasksView>,
              },
              {
                path: "logs",
                name: "Logs",
                element: <SystemLogsView></SystemLogsView>,
              },
              {
                path: "providers",
                name: "Provider Status",
                badge: data?.providers,
                element: <SystemProvidersView></SystemProvidersView>,
              },
              {
                path: "backup",
                name: "Backups",
                element: <SystemBackupsView></SystemBackupsView>,
              },
              {
                path: "status",
                name: "Status",
                badge: data?.status,
                element: (
                  <Lazy>
                    <SystemStatusView></SystemStatusView>
                  </Lazy>
                ),
              },
              {
                path: "releases",
                name: "Releases",
                element: <SystemReleasesView></SystemReleasesView>,
              },
              {
                path: "announcements",
                name: "Announcements",
                badge: data?.announcements,
                element: <SystemAnnouncementsView></SystemAnnouncementsView>,
              },
            ],
          },
          {
            path: "account",
            hidden: true,
            element: <AccountView />,
          },
          {
            path: "subtitles/preview/:mediaType/:mediaId/:language",
            permission: "library.read",
            hidden: true,
            element: (
              <Lazy>
                <SubtitleEditor></SubtitleEditor>
              </Lazy>
            ),
          },
          {
            path: "subtitles/edit/:mediaType/:mediaId/:language",
            permission: "subtitles.write",
            hidden: true,
            element: (
              <Lazy>
                <SubtitleEditorPage></SubtitleEditorPage>
              </Lazy>
            ),
          },
          {
            path: "*",
            hidden: true,
            element: <NotFound></NotFound>,
          },
        ],
      },
      {
        path: RouterNames.Auth,
        hidden: true,
        element: <Authentication></Authentication>,
      },
      {
        path: "/setup",
        permission: "admin",
        hidden: true,
        element: <OnboardingWizardView></OnboardingWizardView>,
      },
      {
        // The step key is part of the URL, so the wizard keeps history of its
        // own: browser Back walks one step back instead of leaving the
        // application, a reload resumes on the step it left, and a step can be
        // linked to. Bare /setup above still works and redirects to the step
        // the persisted cursor names.
        path: "/setup/:stepKey",
        permission: "admin",
        hidden: true,
        element: <OnboardingWizardView></OnboardingWizardView>,
      },
    ],
    [
      data?.episodes,
      data?.movies,
      data?.source_episodes,
      data?.source_movies,
      data?.sports,
      data?.providers,
      data?.sonarr_signalr,
      data?.radarr_signalr,
      data?.sportarr_sse,
      data?.announcements,
      data?.status,
      series,
      movies,
      sports,
      seriesActivity,
      movieActivity,
      sportsActivity,
      sonarrBadges,
      radarrBadges,
      sportarrBadges,
      folderSeriesSearchable,
      folderMoviesSearchable,
      folderSportsSearchable,
      translationReady,
      pluginSettingsRoutes,
      pluginPageRoutes,
    ],
  );
}

export function useRoutes(): CustomRouteObject[] {
  const unfiltered = useUnfilteredRoutes();
  const { can, permissions } = usePermissions();
  const permissionsKey = permissions.join(",");
  return useMemo(
    () => pruneRoutes(unfiltered, can),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [unfiltered, can, permissionsKey],
  );
}

export const RouterItemContext =
  createContext<CustomRouteObject[]>(STATIC_ROUTES);
export const UnfilteredRouterItemContext =
  createContext<CustomRouteObject[]>(STATIC_ROUTES);

export const Router: FunctionComponent = () => {
  const unfiltered = useUnfilteredRoutes();
  const { permissions } = usePermissions();
  const permissionsKey = permissions.join(",");
  const routes = useMemo(
    () => pruneRoutes(unfiltered, (p) => hasPermission(permissions, p)),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [unfiltered, permissionsKey],
  );
  const router = useMemo(
    () =>
      createBrowserRouter(
        pruneRoutes(STATIC_ROUTES, (p) => hasPermission(permissions, p)),
        {
          basename: Environment.baseUrl,
        },
      ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [permissionsKey],
  );

  useEffect(() => () => router.dispose(), [router]);

  return (
    <UnfilteredRouterItemContext.Provider value={unfiltered}>
      <RouterItemContext.Provider value={routes}>
        <RouterProvider router={router}></RouterProvider>
      </RouterItemContext.Provider>
    </UnfilteredRouterItemContext.Provider>
  );
};

export function useRouteItems() {
  return useContext(RouterItemContext);
}

export function useRoutePermission(pathname: string) {
  const unfiltered = useContext(UnfilteredRouterItemContext);
  return routePermission(unfiltered, pathname);
}

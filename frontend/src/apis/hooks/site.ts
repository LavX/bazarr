import { isArrMediaRouteEnabled, useArrInstances } from "./arrInstances";
import { useSourceAvailability } from "./mediaSources";
import { usePermissions, useSession } from "./session";
import { useSystemSettings, useSystemStatus, useUiSettings } from "./system";

export function useEnabledStatus() {
  const { data } = useUiSettings();

  return {
    sportarr: data?.general?.use_sportarr ?? false,
    sonarr: data?.general?.use_sonarr ?? false,
    radarr: data?.general?.use_radarr ?? false,
  };
}

export function useMediaNavigation() {
  const { can } = usePermissions();
  const { data: uiSettings } = useUiSettings();
  const { data: adminSettings } = useSystemSettings();
  const general = uiSettings?.general;
  const canReadLibrary = can("library.read");
  const canReadInstances = can("admin");
  const { data: instances } = useArrInstances(
    canReadInstances &&
      Boolean(
        general?.use_sonarr || general?.use_radarr || general?.use_sportarr,
      ),
  );
  const routeSettings = canReadInstances
    ? (adminSettings ?? uiSettings)
    : uiSettings;
  const sonarr = canReadInstances
    ? isArrMediaRouteEnabled("sonarr", routeSettings, instances)
    : Boolean(canReadLibrary && general?.use_sonarr);
  const radarr = canReadInstances
    ? isArrMediaRouteEnabled("radarr", routeSettings, instances)
    : Boolean(canReadLibrary && general?.use_radarr);
  const sportarr = canReadInstances
    ? isArrMediaRouteEnabled("sportarr", routeSettings, instances)
    : Boolean(canReadLibrary && general?.use_sportarr);
  const { availability } = useSourceAvailability();
  const series = sonarr || availability?.series.browsable === true;
  const movies = radarr || availability?.movie.browsable === true;
  const sports = sportarr || availability?.sports.browsable === true;
  const sonarrBadges = sonarr;
  const radarrBadges = radarr;
  return {
    series,
    movies,
    sports,
    folderSeries: availability?.series.browsable === true,
    folderMovies: availability?.movie.browsable === true,
    seriesActivity: series || availability?.series.retained === true,
    movieActivity: movies || availability?.movie.retained === true,
    sportsActivity: sports || availability?.sports.retained === true,
    sonarr,
    radarr,
    sonarrBadges,
    radarrBadges,
    sportarrBadges: sportarr,
    folderSeriesSearchable: availability?.series.searchable === true,
    folderMoviesSearchable: availability?.movie.searchable === true,
    folderSportsSearchable: availability?.sports.searchable === true,
  };
}

export function useShowOnlyDesired() {
  const { data } = useUiSettings();
  return data?.general?.embedded_subs_show_desired ?? false;
}

export function useInstanceName() {
  const { data } = useUiSettings();
  return data?.general?.instance_name;
}

/**
 * Suffix for every document title: the instance name followed by the running
 * version, e.g. "Bazarr+ v2.7.0". Falls back to the name alone when the version
 * is not known yet, and to the default name while settings are still loading.
 */
export function useAppTitle() {
  // A config predating the empty-name coercion can still hold a blank string,
  // which "??" would let through as an empty title base.
  const name = useInstanceName()?.trim() || "Bazarr+";
  const { data: session } = useSession();
  const { can } = usePermissions();
  const { data: status } = useSystemStatus();
  const version =
    session?.version || (can("admin") ? status?.bazarr_version : undefined);

  if (!version || version === "unknown") {
    return name;
  }

  // The API reports the version without its leading "v".
  return `${name} ${version.startsWith("v") ? version : `v${version}`}`;
}

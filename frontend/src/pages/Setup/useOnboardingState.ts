import { useArrInstances } from "@/apis/hooks/arrInstances";
import { usePermissions } from "@/apis/hooks/session";
import { useSystemSettings } from "@/apis/hooks/system";

/**
 * Derives whether a fresh install still needs the first-run onboarding wizard.
 *
 * needsOnboarding is true ONLY when the instance has not been touched at all:
 * setup is not marked complete, there are no arr instances, neither legacy
 * use_sonarr/use_radarr flag is set, and no subtitle provider is enabled. Any
 * single signal of prior configuration flips it to false so we never trap a
 * configured user on /setup. Non-admins never see onboarding.
 */
export function useOnboardingState(): {
  needsOnboarding: boolean;
  isLoading: boolean;
} {
  const { can } = usePermissions();
  const isAdmin = can("admin");
  const { data: settings, isLoading: settingsLoading } = useSystemSettings();
  const {
    data: arrInstances,
    isLoading: instancesLoading,
    isError: instancesFailed,
  } = useArrInstances(isAdmin);

  if (!isAdmin) {
    return { needsOnboarding: false, isLoading: false };
  }

  const isLoading = settingsLoading || instancesLoading;

  const general = settings?.general;
  // A failed instances read is "we do not know", not "there are none". Read as
  // none, an install with a hundred series and a momentarily unreachable
  // database answers the first-run question with yes and routes its owner into
  // the setup wizard over a configured install.
  const hasInstances = instancesFailed || (arrInstances?.length ?? 0) > 0;
  const hasProviders = (general?.enabled_providers?.length ?? 0) > 0;

  const needsOnboarding =
    !general?.setup_complete &&
    !hasInstances &&
    !general?.use_sonarr &&
    !general?.use_radarr &&
    // Sports counts as prior configuration too. Left out, a user who had
    // turned Sportarr on and nothing else was still shown the first-run
    // wizard as though the install were untouched.
    !general?.use_sportarr &&
    !hasProviders;

  return { needsOnboarding, isLoading };
}

import { useIsMutating } from "@tanstack/react-query";
import { QueryKeys } from "@/apis/queries/keys";

export function useIsAnyActionRunning() {
  return (
    useIsMutating({
      mutationKey: [QueryKeys.Actions],
    }) > 0
  );
}

export function useIsMovieActionRunning() {
  return (
    useIsMutating({
      mutationKey: [QueryKeys.Actions, QueryKeys.Movies],
    }) > 0
  );
}

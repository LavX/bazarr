import { FunctionComponent, lazy, PropsWithChildren, Suspense } from "react";
import { Notifications } from "@mantine/notifications";
import { QueryClientProvider } from "@tanstack/react-query";
import "@fontsource-variable/geist";
import queryClient from "@/apis/queries";
import ThemeProvider from "@/App/ThemeProvider";
import { ModalsProvider } from "@/modules/modals";
import { DiscoverProvider } from "./contexts/Discover";
import { UniversalSearchProvider } from "./contexts/UniversalSearch";
import { Environment } from "./utilities";

const ReactQueryDevtools = lazy(() =>
  import("@tanstack/react-query-devtools").then((module) => ({
    default: module.ReactQueryDevtools,
  })),
);

export const AllProviders: FunctionComponent<PropsWithChildren> = ({
  children,
}) => {
  return (
    <QueryClientProvider client={queryClient}>
      <ThemeProvider>
        <ModalsProvider>
          <Notifications position="bottom-right" limit={5} zIndex={10001} />
          {/* c8 ignore next 5 */}
          {Environment.queryDev && (
            <Suspense fallback={null}>
              <ReactQueryDevtools initialIsOpen={false} />
            </Suspense>
          )}
          <DiscoverProvider>
            <UniversalSearchProvider>{children}</UniversalSearchProvider>
          </DiscoverProvider>
        </ModalsProvider>
      </ThemeProvider>
    </QueryClientProvider>
  );
};

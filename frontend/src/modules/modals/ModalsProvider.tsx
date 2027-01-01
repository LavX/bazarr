import {
  FunctionComponent,
  PropsWithChildren,
  useSyncExternalStore,
} from "react";
import {
  ModalsProvider as MantineModalsProvider,
  ModalsProviderProps as MantineModalsProviderProps,
} from "@mantine/modals";
import { getStaticModalsSnapshot, subscribeStaticModals } from "./WithModal";

const DefaultModalProps: MantineModalsProviderProps["modalProps"] = {
  centered: true,
  styles: {
    content: {
      background: "var(--bz-surface-overlay)",
      border: "1px solid var(--bz-border-card)",
      borderRadius: "var(--bz-radius-lg)",
      overscrollBehavior: "contain",
    },
    header: {
      // Mantine keeps the modal header sticky at top: 0 inside the scrolling
      // content box, so give it the same opaque surface as content instead of
      // transparent, keeping zIndex aligned with Mantine (below its 1001 scrollbar).
      background: "var(--bz-surface-overlay)",
      zIndex: 1000,
    },
    body: {
      background: "transparent",
      overscrollBehavior: "contain",
    },
    overlay: {
      background: "rgba(0, 0, 0, 0.6)",
    },
  },
};

const ModalsProvider: FunctionComponent<PropsWithChildren> = ({ children }) => {
  const modals = useSyncExternalStore(
    subscribeStaticModals,
    getStaticModalsSnapshot,
    getStaticModalsSnapshot,
  );

  return (
    <MantineModalsProvider modalProps={DefaultModalProps} modals={modals}>
      {children}
    </MantineModalsProvider>
  );
};

export default ModalsProvider;

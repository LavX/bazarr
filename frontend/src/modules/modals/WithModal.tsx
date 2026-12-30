import { createContext, FunctionComponent } from "react";
import { ContextModalProps, ModalSettings } from "@mantine/modals";

export type ModalComponent<P extends Record<string, unknown> = {}> =
  FunctionComponent<ContextModalProps<P>> & {
    modalKey: string;
    settings?: ModalSettings;
  };

const staticModalListeners = new Set<() => void>();
let staticModalsSnapshot: Record<string, ModalComponent> = {};

export function subscribeStaticModals(listener: () => void): () => void {
  staticModalListeners.add(listener);
  return () => {
    staticModalListeners.delete(listener);
  };
}

export function getStaticModalsSnapshot(): Record<string, ModalComponent> {
  return staticModalsSnapshot;
}

export const ModalIdContext = createContext<string | null>(null);

export default function withModal<T extends {}>(
  Content: FunctionComponent<T>,
  key: string,
  defaultSettings?: ModalSettings,
) {
  const Comp: ModalComponent<T> = (props) => {
    const { id, innerProps } = props;

    return (
      <ModalIdContext.Provider value={id}>
        <Content {...innerProps}></Content>
      </ModalIdContext.Provider>
    );
  };
  Comp.modalKey = key;
  Comp.settings = defaultSettings;

  staticModalsSnapshot = {
    ...staticModalsSnapshot,
    [key]: Comp as ModalComponent,
  };
  staticModalListeners.forEach((listener) => listener());
  return Comp;
}

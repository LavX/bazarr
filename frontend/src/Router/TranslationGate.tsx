import { FunctionComponent, PropsWithChildren } from "react";
import SystemStatusGate from "./SystemStatusGate";

/**
 * Guards the Translation page against the brief window when runtime tables are
 * unavailable before database migrations complete.
 */
const TranslationGate: FunctionComponent<PropsWithChildren> = ({
  children,
}) => <SystemStatusGate>{() => children}</SystemStatusGate>;

export default TranslationGate;

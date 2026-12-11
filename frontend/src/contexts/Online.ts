import { createContext } from "react";

const OnlineContext = createContext<{
  online: boolean;
  setOnline: (online: boolean) => void;
} | null>(null);

export default OnlineContext.Provider;

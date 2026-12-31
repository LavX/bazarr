import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { config as faConfig } from "@fortawesome/fontawesome-svg-core";
import { tryRecoverChunkError } from "@/utilities/chunkReload";
import { installTrustedTypesPolicy } from "@/utilities/trustedTypes";
import { AllProviders } from "./providers";
import { Router } from "./Router";
import "@fortawesome/fontawesome-svg-core/styles.css";

faConfig.autoAddCss = false;
installTrustedTypesPolicy();

window.addEventListener("vite:preloadError", (event) => {
  const preloadEvent = event as Event & { payload?: unknown };
  if (tryRecoverChunkError(preloadEvent.payload, { force: true })) {
    event.preventDefault();
  }
});

const container = document.getElementById("root");

if (container === null) {
  throw new Error("Cannot initialize app, root not found");
} else {
  const root = createRoot(container);
  root.render(
    <StrictMode>
      <AllProviders>
        <Router />
      </AllProviders>
    </StrictMode>,
  );
}

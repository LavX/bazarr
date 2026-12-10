/**
 * The release being announced. The maintainer bumps this (and adds an entry in
 * `whatsNew.ts`) when cutting a release. Kept as an explicit token in a module
 * free of Vite asset imports so the Playwright suite can import it under Node
 * without pulling in bundled media, and so the wizard never has to parse the
 * fork's `version + YYMMDD` runtime string.
 */
export const latestWhatsNewVersion = "2.8.0";

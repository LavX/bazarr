import { matchRoutes } from "react-router";
import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  getWhatsNewSlides,
  latestWhatsNewVersion,
  whatsNew,
} from "@/data/whatsNew";
import { AllProviders } from "@/providers";
import { useRoutes } from "@/Router";

// The modal auto-opens once per user after an upgrade and is the only release
// note many people read, so a release with no entry for its own version ships a
// silent upgrade, and a CTA naming a route that does not exist drops the reader
// on the 404 page.
describe("what's new content", () => {
  const slides = getWhatsNewSlides(latestWhatsNewVersion);

  it("has slides for the version being announced", () => {
    expect(Object.keys(whatsNew)).toContain(latestWhatsNewVersion);
    expect(slides.length).toBeGreaterThan(0);
  });

  it("gives every slide a title, a body and something to show", () => {
    slides.forEach((slide) => {
      expect(slide.title.trim().length).toBeGreaterThan(0);
      expect(slide.body.trim().length).toBeGreaterThan(0);
      expect(slide.icon ?? slide.image).toBeDefined();
    });
  });

  it("points every CTA at a route the app actually has", () => {
    const { result } = renderHook(() => useRoutes(), { wrapper: AllProviders });
    const targets = slides
      .map((slide) => slide.cta?.to)
      .filter((to): to is string => typeof to === "string");

    expect(targets.length).toBeGreaterThan(0);
    targets.forEach((to) => {
      expect(
        matchRoutes(result.current, to),
        `${to} matches no route`,
      ).not.toBeNull();
    });
  });
});

describe("v2.7.0 Atlas slides", () => {
  const slides = getWhatsNewSlides("2.7.0");

  it("keeps the tour short enough to read", () => {
    expect(slides.length).toBeGreaterThan(0);
    expect(slides.length).toBeLessThanOrEqual(6);
    slides.forEach((slide) => {
      expect(slide.body.trim().split(/\s+/).length).toBeLessThanOrEqual(45);
    });
  });

  it("keeps SmartFast opt-in and explains the translator version it needs", () => {
    const slide = slides.find((slide) => slide.title.includes("SmartFast"));
    expect(slide).toBeDefined();
    expect(slide!.body).toContain("Your current routing stays unchanged");
    expect(slide!.body).toContain("Provider Routing");
    expect(slide!.body).toContain("2.0.0 or newer");
    expect(slide!.cta?.to).toBe("/settings/translator");
  });
});

describe("v2.7.1 patch slides", () => {
  const slides = getWhatsNewSlides("2.7.1");

  it("keeps the patch tour short enough to read", () => {
    expect(slides.length).toBeGreaterThan(0);
    expect(slides.length).toBeLessThanOrEqual(7);
    slides.forEach((slide) => {
      expect(slide.body.trim().split(/\s+/).length).toBeLessThanOrEqual(45);
    });
  });

  it("leads with the key move and its rotation advice", () => {
    const slide = slides.find((slide) => slide.title.includes("API keys"));
    expect(slide).toBeDefined();
    expect(slides[0]).toBe(slide);
    expect(slide!.body).toContain("headers");
    expect(slide!.body).toContain("rotate");
    expect(slide!.cta?.to).toBe("/settings/translator");
  });

  it("warns about the two schema changes", () => {
    const slide = slides.find((slide) => /database changes/.test(slide.title));
    expect(slide).toBeDefined();
    expect(slide!.body).toContain("first start");
    expect(slide!.body.toLowerCase()).toContain("back up");
  });
});

describe("v2.8.0 Cortex slides", () => {
  const slides = getWhatsNewSlides("2.8.0");

  it("keeps the Cortex tour short enough to read with no placeholders", () => {
    expect(slides.length).toBeGreaterThan(0);
    expect(slides.length).toBeLessThanOrEqual(6);
    slides.forEach((slide) => {
      expect(slide.title).not.toContain("PLACEHOLDER");
      expect(slide.body).not.toContain("PLACEHOLDER");
      expect(slide.body.trim().split(/\s+/).length).toBeLessThanOrEqual(45);
    });
  });

  it("leads with the release video preview slide ahead of the feature highlights", () => {
    expect(slides[0].video).toBeDefined();
    expect(slides[0].video!.src).toBeTruthy();
    expect(slides[0].video!.poster).toBeTruthy();
  });

  it("highlights embedded tracks with OCR, in-process Translation and Plugin Hub", () => {
    const embedded = slides.find((slide) => slide.cta?.to === "/movies");
    expect(embedded).toBeDefined();
    expect(embedded!.body).toContain("OCR");

    const translation = slides.find(
      (slide) => slide.cta?.to === "/translation",
    );
    expect(translation).toBeDefined();
    expect(translation!.body).toContain("No sidecar container");

    const pluginHub = slides.find((slide) => slide.cta?.to === "/plugin-hub");
    expect(pluginHub).toBeDefined();
    expect(pluginHub!.body.toLowerCase()).toContain("without restarting");
  });
});

describe("v2.8.1 patch slides", () => {
  const slides = getWhatsNewSlides("2.8.1");

  it("keeps the patch tour concise with no placeholders", () => {
    expect(slides.length).toBeGreaterThan(0);
    expect(slides.length).toBeLessThanOrEqual(6);
    slides.forEach((slide) => {
      expect(slide.title).not.toContain("PLACEHOLDER");
      expect(slide.body).not.toContain("PLACEHOLDER");
      expect(slide.body.trim().split(/\s+/).length).toBeLessThanOrEqual(45);
    });
  });

  it("highlights WhisperAI plugins, universal plugins, catalog migration and Silo API v2", () => {
    const whisper = slides.find((slide) => slide.cta?.to === "/plugin-hub");
    expect(whisper).toBeDefined();
    expect(whisper!.body).toContain("WhisperAI");

    const plugins = slides.find((slide) => slide.cta?.to === "/system/status");
    expect(plugins).toBeDefined();
    expect(plugins!.body).toContain("Landlock");
    expect(plugins!.body).toContain("Jobs");

    const providers = slides.find(
      (slide) => slide.cta?.to === "/settings/providers",
    );
    expect(providers).toBeDefined();
    expect(providers!.body).toContain("Auto Translate");

    const silo = slides.find(
      (slide) => slide.cta?.to === "/settings/connections",
    );
    expect(silo).toBeDefined();
    expect(silo!.body).toContain("Silo API v2");
  });
});

describe("v2.8.2 patch slides", () => {
  const slides = getWhatsNewSlides("2.8.2");

  it("keeps the patch tour concise with no placeholders", () => {
    expect(slides.length).toBeGreaterThan(0);
    expect(slides.length).toBeLessThanOrEqual(6);
    slides.forEach((slide) => {
      expect(slide.title).not.toContain("PLACEHOLDER");
      expect(slide.body).not.toContain("PLACEHOLDER");
      expect(slide.body.trim().split(/\s+/).length).toBeLessThanOrEqual(45);
    });
  });

  it("highlights LAPSE sync, forced subtitle routing, WhisperAI progress, and backup uploads", () => {
    const sync = slides.find(
      (slide) => slide.cta?.to === "/settings/subtitles",
    );
    expect(sync).toBeDefined();
    expect(sync!.body).toContain("LAPSE");
    expect(sync!.body).toContain("FFsubsync");

    const forced = slides.find(
      (slide) => slide.cta?.to === "/settings/providers",
    );
    expect(forced).toBeDefined();
    expect(forced!.body).toContain("forced");

    const progress = slides.find((slide) => slide.cta?.to === "/series");
    expect(progress).toBeDefined();
    expect(progress!.body).toContain("WhisperAI");

    const backup = slides.find((slide) => slide.cta?.to === "/system/backup");
    expect(backup).toBeDefined();
    expect(backup!.body).toContain("CIDR");

    const notifications = slides.find(
      (slide) => slide.cta?.to === "/settings/notifications",
    );
    expect(notifications).toBeDefined();
    expect(notifications!.body).toContain("UN M.49");
  });
});

describe("v2.8.3 patch slides", () => {
  const slides = getWhatsNewSlides("2.8.3");

  it("keeps the patch tour concise with no placeholders", () => {
    expect(slides.length).toBeGreaterThan(0);
    expect(slides.length).toBeLessThanOrEqual(7);
    slides.forEach((slide) => {
      expect(slide.title).not.toContain("PLACEHOLDER");
      expect(slide.body).not.toContain("PLACEHOLDER");
      expect(slide.body.trim().split(/\s+/).length).toBeLessThanOrEqual(45);
    });
  });

  it("leads with its own release video, not the 2.8.0 one", () => {
    expect(slides[0].video).toBeDefined();
    expect(slides[0].video!.src).toContain("2.8.3");
    expect(slides[0].video!.poster).toContain("2.8.3");
    expect(slides[0].image).toBe(slides[0].video!.poster);
  });

  it("highlights plugins, context-aware translation, multi-title search, ALASS guard, Trawl, and migrations", () => {
    const plugins = slides.find((slide) => slide.cta?.to === "/plugin-hub");
    expect(plugins).toBeDefined();
    expect(plugins!.body).toContain("Context Memory");
    expect(plugins!.body).toContain("Subtitle Check");
    expect(plugins!.body).toContain("Ad Removal");
    expect(plugins!.body).toContain("MKV Subtitle Remux");

    const translation = slides.find(
      (slide) => slide.cta?.to === "/translation",
    );
    expect(translation).toBeDefined();
    expect(translation!.body).toContain("Shift-JIS");
    expect(translation!.body).toContain("Gemini");

    const sources = slides.find(
      (slide) => slide.cta?.to === "/settings/connections",
    );
    expect(sources).toBeDefined();
    expect(sources!.body).toContain("alternative titles");

    const subtitles = slides.find(
      (slide) => slide.cta?.to === "/settings/subtitles",
    );
    expect(subtitles).toBeDefined();
    expect(subtitles!.body).toContain("ALASS");
    expect(subtitles!.body).toContain("chmod");

    const providers = slides.find(
      (slide) => slide.cta?.to === "/settings/providers",
    );
    expect(providers).toBeDefined();
    expect(providers!.body).toContain("My Providers");
    expect(providers!.body).toContain("General > Security");
    expect(providers!.body).toContain("Trawl");

    const status = slides.find((slide) => slide.cta?.to === "/system/status");
    expect(status).toBeDefined();
    expect(status!.body).toContain("Three Alembic migrations");
    expect(status!.body.toLowerCase()).toContain("back up");
  });
});

describe("v2.9.0 slides", () => {
  const slides = getWhatsNewSlides("2.9.0");

  it("keeps the tour concise with valid CTA routes and no placeholders", () => {
    expect(slides).toHaveLength(4);
    slides.forEach((slide) => {
      expect(slide.title).not.toContain("PLACEHOLDER");
      expect(slide.body).not.toContain("PLACEHOLDER");
      expect(slide.body.trim().split(/\s+/).length).toBeLessThanOrEqual(45);
      expect(slide.icon ?? slide.image).toBeDefined();
    });

    const { result } = renderHook(() => useRoutes(), { wrapper: AllProviders });
    const targets = slides
      .map((slide) => slide.cta?.to)
      .filter((to): to is string => typeof to === "string");
    expect(targets).toEqual(["/settings/users", "/discover", "/account"]);
    targets.forEach((to) => {
      expect(matchRoutes(result.current, to)).not.toBeNull();
    });
  });
});

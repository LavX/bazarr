/* eslint-disable camelcase -- API fixtures use the server's field names. */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import MissingTranslationForm from "@/components/forms/MissingTranslationForm";
import { connection, engine, second } from "@/pages/Translation/fixtures";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import type { TranslationState } from "@/types/translation";
import {
  choose,
  optionsOf,
  PICK_INSTALLATIONS,
  PICK_STATE,
  refreshPickInstallations,
  stateLoaded,
  translatorStatus,
} from "./pickFixtures";

const missingLanguage: Subtitle = {
  code2: "hu",
  name: "Hungarian",
  forced: false,
  hi: false,
  path: null,
};

const sources: Subtitle[] = [
  {
    code2: "de",
    name: "German",
    forced: false,
    hi: false,
    path: null,
    codec: "dvbsub",
  },
  {
    code2: "en",
    name: "English",
    forced: false,
    hi: false,
    path: null,
    codec: "pgs",
  },
  {
    code2: "en",
    name: "English",
    forced: false,
    hi: false,
    path: null,
    codec: "subrip",
  },
  {
    code2: "es",
    name: "Spanish",
    forced: false,
    hi: false,
    path: "/movies/m.es.srt",
  },
];

describe("MissingTranslationForm", () => {
  it("disambiguates sources, skips disabled DVB as default, and picks engine and conditional back end", async () => {
    const user = userEvent.setup();
    const sent: Record<string, FormDataEntryValue>[] = [];
    translatorStatus(true, { available: true, reason: "" }, PICK_STATE);
    server.use(
      http.patch("/api/subtitles", async ({ request }) => {
        sent.push(Object.fromEntries((await request.formData()).entries()));
        return HttpResponse.json({ job_id: 11 }, { status: 202 });
      }),
    );

    customRender(
      <MissingTranslationForm
        missingLanguage={missingLanguage}
        translationSources={sources}
        mediaId={1845}
        mediaType="movie"
        arrInstanceId={2}
      />,
    );

    expect(
      screen.getByRole("combobox", { name: "Source subtitle" }),
    ).toHaveValue("English (embedded SRT)");
    expect(await optionsOf(user, "Source subtitle")).toEqual([
      "German (embedded DVB, no text)",
      "English (embedded PGS, read with OCR)",
      "English (embedded SRT)",
      "Spanish",
    ]);
    await user.keyboard("{Escape}");

    await stateLoaded();

    expect(await screen.findByRole("combobox", { name: "Engine" })).toHaveValue(
      "AI Subtitle Translator (default)",
    );
    expect(screen.getByRole("combobox", { name: "Back end" })).toHaveValue(
      "Automatic (fallback order)",
    );

    expect(await optionsOf(user, "Engine")).toEqual([
      "AI Subtitle Translator (default)",
      "Google Translate",
    ]);
    await user.keyboard("{Escape}");
    expect(await optionsOf(user, "Back end")).toEqual([
      "Automatic (fallback order)",
      "OpenAI compatible, usable-model",
    ]);
    await user.keyboard("{Escape}");

    // Submit with default Engine + Automatic fallback: neither pin sent.
    await user.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({
      id: "1845",
      type: "movie",
      language: "hu",
      from_language: "en",
      codec: "subrip",
      path: "",
    });
    expect(sent[0]).not.toHaveProperty("connection_id");
    expect(sent[0]).not.toHaveProperty("engine_id");

    // Pick specific backend on default engine: sends connection_id.
    await choose(user, "Back end", "OpenAI compatible, usable-model");
    await user.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toMatchObject({ connection_id: "1" });
    expect(sent[1]).not.toHaveProperty("engine_id");

    // Switch Engine to standalone Google Translate: hides Back end, sends engine_id.
    await choose(user, "Engine", "Google Translate");
    expect(
      screen.queryByRole("combobox", { name: "Back end" }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() => expect(sent).toHaveLength(3));
    expect(sent[2]).toMatchObject({ engine_id: "2" });
    expect(sent[2]).not.toHaveProperty("connection_id");
  });

  it("hides Back end when a standalone engine is default and requires picking a backend when switching to an engine with backends", async () => {
    const user = userEvent.setup();
    const sent: Record<string, FormDataEntryValue>[] = [];
    const googleDefaultState: TranslationState = {
      ...PICK_STATE,
      engine: 2,
      instances: [
        engine({
          connections: [connection(1, { model: "usable-model" })],
        }),
        second,
      ],
    };
    translatorStatus(true, { available: true, reason: "" }, googleDefaultState);
    server.use(
      http.patch("/api/subtitles", async ({ request }) => {
        sent.push(Object.fromEntries((await request.formData()).entries()));
        return HttpResponse.json({ job_id: 12 }, { status: 202 });
      }),
    );

    customRender(
      <MissingTranslationForm
        missingLanguage={missingLanguage}
        translationSources={sources}
        mediaId={1845}
        mediaType="movie"
      />,
    );

    await stateLoaded();

    expect(await screen.findByRole("combobox", { name: "Engine" })).toHaveValue(
      "Google Translate (default)",
    );
    expect(
      screen.queryByRole("combobox", { name: "Back end" }),
    ).not.toBeInTheDocument();

    // Default standalone engine sends neither pin.
    await user.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).not.toHaveProperty("connection_id");
    expect(sent[0]).not.toHaveProperty("engine_id");

    // Switching to non-default engine with backends selects its first backend (no automatic fallback option).
    await choose(user, "Engine", "AI Subtitle Translator");
    expect(
      await screen.findByRole("combobox", { name: "Back end" }),
    ).toHaveValue("OpenAI compatible, usable-model");
    expect(await optionsOf(user, "Back end")).toEqual([
      "OpenAI compatible, usable-model",
    ]);
    await user.keyboard("{Escape}");

    await user.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toMatchObject({ connection_id: "1" });
    expect(sent[1]).not.toHaveProperty("engine_id");
  });

  it("lets a closed default gate be overridden by picking a working engine and resets removed picks", async () => {
    const user = userEvent.setup();
    translatorStatus(
      true,
      { available: false, reason: "Selected engine is turned off" },
      { ...PICK_STATE, engine: 99 },
    );

    customRender(
      <MissingTranslationForm
        missingLanguage={missingLanguage}
        translationSources={sources}
        mediaId={1845}
        mediaType="movie"
      />,
    );

    await stateLoaded();
    expect(
      await screen.findByText("Selected engine is turned off"),
    ).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Engine" })).toHaveValue(
      "Automatic (default)",
    );
    expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();

    await choose(user, "Engine", "Google Translate");
    expect(screen.getByRole("button", { name: "Start" })).toBeEnabled();
    expect(
      screen.getByText(
        "Google Translate will be used for this translation alone.",
      ),
    ).toBeInTheDocument();

    await refreshPickInstallations(
      PICK_INSTALLATIONS.filter(
        (item) => item.provider_id !== "google_translate",
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Engine" })).toHaveValue(
        "Automatic (default)",
      ),
    );
    expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
  });

  it("hides Engine and Back end when the new translator runtime is off", async () => {
    translatorStatus(false, { available: true, reason: "" });

    customRender(
      <MissingTranslationForm
        missingLanguage={missingLanguage}
        translationSources={sources}
        mediaId={1845}
        mediaType="movie"
      />,
    );

    expect(
      await screen.findByText(
        "The translator configured in settings will be used.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: "Engine" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: "Back end" }),
    ).not.toBeInTheDocument();
  });
});

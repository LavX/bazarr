/* eslint-disable camelcase -- the status fixture uses the server's field name. */
/**
 * The profile editor warns, above the languages table, when a profile can
 * translate from another language but no translator is available: those
 * languages fall back to the provider search, and the editor is the place a
 * user decides whether that is what they want.
 */
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import ProfileEditForm from "@/components/forms/ProfileEditForm";
import { customRender, fireEvent, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

const LANGUAGES = [
  { code2: "en", name: "English" },
  { code2: "hu", name: "Hungarian" },
];

const PROFILE: Language.Profile = {
  name: "Example",
  profileId: 1,
  cutoff: null,
  items: [
    {
      id: 1,
      audio_exclude: "False",
      audio_only_include: "False",
      forced: "False",
      hi: "False",
      language: "hu",
      translate_from: "en",
    },
  ],
  mustContain: [],
  mustNotContain: [],
  originalFormat: null,
  tag: undefined,
};

function renderForm(availability: { available: boolean; reason: string }) {
  server.use(
    http.get("/api/system/status", () =>
      HttpResponse.json({
        data: { translation_availability: availability },
      }),
    ),
  );
  customRender(<ProfileEditForm languages={LANGUAGES} profile={PROFILE} />);
}

async function waitForTheStatusToSettle() {
  await waitFor(() =>
    expect(
      queryClient.getQueryState([QueryKeys.System, "status"])?.status,
    ).toBe("success"),
  );
}

describe("ProfileEditForm and the translation gate", () => {
  it("warns above the table when no translator is available", async () => {
    renderForm({ available: false, reason: "No translator is configured" });

    expect(
      await screen.findByText(
        /Translation is unavailable: No translator is configured/,
      ),
    ).toBeInTheDocument();
  });

  it("says nothing while a translator is available", async () => {
    renderForm({ available: true, reason: "" });

    await waitForTheStatusToSettle();
    expect(
      screen.queryByText(/Translation is unavailable/),
    ).not.toBeInTheDocument();
  });

  it("renders legacy hi='Excluded' as normal and emits canonical True/False on save", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: { translation_availability: { available: true, reason: "" } },
        }),
      ),
    );
    const legacyProfile: Language.Profile = {
      ...PROFILE,
      items: [
        {
          id: 1,
          audio_exclude: "False",
          audio_only_include: "False",
          forced: "False",
          hi: "Excluded" as unknown as PythonBoolean,
          language: "en",
          translate_from: null,
        },
      ],
    };
    let submitted: Language.Profile | undefined;

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={legacyProfile}
        onComplete={(next) => {
          submitted = next;
        }}
      />,
    );

    expect(
      screen.getByDisplayValue("Normal or hearing-impaired"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(submitted).toBeDefined());
    expect(submitted?.items[0].hi).toBe("False");
  });

  it("renders opt-in anime subtitle toggles off by default, warns on ignore_ass_subs conflict, and persists them on save", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: { translation_availability: { available: true, reason: "" } },
        }),
      ),
      http.get("/api/system/settings", () =>
        HttpResponse.json({
          general: { ignore_ass_subs: true },
        }),
      ),
    );
    let submitted: Language.Profile | undefined;

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={PROFILE}
        onComplete={(next) => {
          submitted = next;
        }}
      />,
    );

    const preferAss = screen.getByLabelText("Prefer ASS subtitles");
    const ignoreSigns = screen.getByLabelText("Ignore signs/songs-only tracks");
    const avoidDubtitles = screen.getByLabelText("Avoid dubtitles");

    expect(preferAss).not.toBeChecked();
    expect(ignoreSigns).not.toBeChecked();
    expect(avoidDubtitles).not.toBeChecked();

    fireEvent.click(preferAss);
    fireEvent.click(ignoreSigns);
    fireEvent.click(avoidDubtitles);

    expect(
      await screen.findByText(/Ignore Embedded ASS Subtitles/i),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(submitted).toBeDefined());
    expect(submitted?.prefer_ass).toBe(true);
    expect(submitted?.ignore_signs_only_tracks).toBe(true);
    expect(submitted?.avoid_dubtitles).toBe(true);
  });

  it("renders provisional AI auto-upgrade switch off by default and persists it on save", async () => {
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: { translation_availability: { available: true, reason: "" } },
        }),
      ),
    );
    let submitted: Language.Profile | undefined;

    customRender(
      <ProfileEditForm
        languages={LANGUAGES}
        profile={PROFILE}
        onComplete={(value) => {
          submitted = value;
        }}
      />,
    );

    const toggle = screen.getByLabelText(
      /Keep seeking human subtitles for AI translations/i,
    );
    expect(toggle).not.toBeChecked();

    fireEvent.click(toggle);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(submitted).toBeDefined());
    expect(submitted?.provisional_ai_upgrade).toBe(true);
  });
});

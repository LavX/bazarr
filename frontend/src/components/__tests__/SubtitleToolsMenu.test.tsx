/* eslint-disable camelcase -- API fixtures use the server's field names. */
/**
 * Missing-subtitle translation opens a single Translate... modal item from the
 * tools menu, where the translation gate is enforced and stale 409 refusals
 * surface the server's reason and re-read status.
 */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import { SOURCE_EMBEDDED_NOTE } from "@/components/forms/MissingTranslationForm";
import SubtitleToolsMenu from "@/components/SubtitleToolsMenu";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

const missingLanguage: Subtitle = {
  code2: "hu",
  name: "Hungarian",
  forced: false,
  hi: false,
  path: null,
};

const translationSources: Subtitle[] = [
  {
    code2: "en",
    name: "English",
    forced: false,
    hi: false,
    path: "/movies/m.en.srt",
  },
  { code2: "de", name: "German", forced: false, hi: false, path: null },
];

function renderMenu() {
  customRender(
    <SubtitleToolsMenu
      selections={[]}
      missingLanguage={missingLanguage}
      translationSources={translationSources}
      mediaId={9}
      mediaType="movie"
      arrInstanceId={3}
    >
      <button type="button">Tools</button>
    </SubtitleToolsMenu>,
  );
}

async function openTranslateModal(user: ReturnType<typeof userEvent.setup>) {
  renderMenu();
  await user.click(screen.getByRole("button", { name: "Tools" }));
  const item = await screen.findByRole("menuitem", { name: "Translate..." });
  expect(
    screen.queryByRole("menuitem", { name: /^Translate from / }),
  ).not.toBeInTheDocument();
  await user.click(item);
  await screen.findByRole("dialog", { name: "Translate to Hungarian" });
  await waitFor(() =>
    expect(
      queryClient.getQueryData([QueryKeys.System, "status"]),
    ).toBeDefined(),
  );
}

describe("SubtitleToolsMenu missing translation modal and the gate", () => {
  it("shows the gate reason and disables Start when the gate is closed", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            translation_availability: {
              available: false,
              reason: "No translator is configured",
            },
          },
        }),
      ),
    );
    await openTranslateModal(user);

    expect(
      await screen.findByText("No translator is configured"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
  });

  it("lets the user pick a source and queues the translation when the gate is open", async () => {
    const user = userEvent.setup();
    const patched: Record<string, FormDataEntryValue>[] = [];
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            translation_availability: { available: true, reason: "" },
          },
        }),
      ),
      http.patch("/api/subtitles", async ({ request }) => {
        const action = new URL(request.url).searchParams.get("action");
        const body = Object.fromEntries((await request.formData()).entries());
        patched.push({ action: action ?? "", ...body });
        return new HttpResponse(null, { status: 204 });
      }),
    );
    await openTranslateModal(user);

    const start = screen.getByRole("button", { name: "Start" });
    expect(start).toBeEnabled();
    await user.click(start);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0]).toMatchObject({
      action: "translate",
      id: "9",
      type: "movie",
      language: "hu",
      path: "/movies/m.en.srt",
      arr_instance_id: "3",
    });
  });

  it("shows the refusal's reason and re-reads the gate when a stale answer said open", async () => {
    const user = userEvent.setup();
    let statusFetches = 0;
    server.use(
      http.get("/api/system/status", () => {
        statusFetches += 1;
        return HttpResponse.json({
          data:
            statusFetches === 1
              ? { translation_availability: { available: true, reason: "" } }
              : {
                  translation_availability: {
                    available: false,
                    reason: "No translator is configured",
                  },
                },
        });
      }),
      http.patch(
        "/api/subtitles",
        () => new HttpResponse("Translation was switched off", { status: 409 }),
      ),
    );
    await openTranslateModal(user);

    await user.click(screen.getByRole("button", { name: "Start" }));

    expect(
      await screen.findByText("Translation was switched off"),
    ).toBeInTheDocument();

    await waitFor(() =>
      expect(
        queryClient.getQueryData([QueryKeys.System, "status"]),
      ).toMatchObject({
        translation_availability: { available: false },
      }),
    );
    expect(
      await screen.findByText("No translator is configured"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Start" })).toBeDisabled(),
    );
  });
});

describe("SubtitleToolsMenu missing subtitle alternatives", () => {
  it("renders only missing-subtitle alternatives without disabled existing-subtitle clutter", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    customRender(
      <SubtitleToolsMenu
        selections={[]}
        missingLanguage={missingLanguage}
        translationSources={translationSources}
        mediaId={9}
        mediaType="movie"
        canManualSearch
        canTranscribe
        canUpload
        onAction={onAction}
      >
        <button type="button">Tools</button>
      </SubtitleToolsMenu>,
    );

    await user.click(screen.getByRole("button", { name: "Tools" }));

    expect(
      await screen.findByRole("menuitem", { name: "Search" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("menuitem", { name: "Manual Search..." }),
    ).toBeEnabled();
    expect(
      screen.getByRole("menuitem", { name: "Translate..." }),
    ).toBeEnabled();
    expect(
      screen.getByRole("menuitem", { name: "Transcribe with WhisperAI..." }),
    ).toBeEnabled();
    expect(screen.getByRole("menuitem", { name: "Upload..." })).toBeEnabled();
    expect(
      screen.getByRole("menuitem", { name: "Create in Editor" }),
    ).toBeEnabled();

    for (const absent of [
      "View",
      "Download",
      "Sync & Timing",
      "Cleanup & Style",
      "Set Score...",
      "Delete...",
    ]) {
      expect(
        screen.queryByRole("menuitem", { name: absent }),
      ).not.toBeInTheDocument();
    }

    await user.click(
      screen.getByRole("menuitem", { name: "Manual Search..." }),
    );
    expect(onAction).toHaveBeenCalledWith("manual-search");

    await user.click(screen.getByRole("button", { name: "Tools" }));
    await user.click(
      await screen.findByRole("menuitem", {
        name: "Transcribe with WhisperAI...",
      }),
    );
    expect(onAction).toHaveBeenCalledWith("transcribe");

    await user.click(screen.getByRole("button", { name: "Tools" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Upload..." }),
    );
    expect(onAction).toHaveBeenCalledWith("upload");
  });

  it("enables Translate... for mediaType='source' with external sources and disables embedded sources", async () => {
    const user = userEvent.setup();
    const patched: Record<string, FormDataEntryValue>[] = [];
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            translation_availability: { available: true, reason: "" },
          },
        }),
      ),
      http.patch("/api/subtitles", async ({ request }) => {
        const action = new URL(request.url).searchParams.get("action");
        const body = Object.fromEntries((await request.formData()).entries());
        patched.push({ action: action ?? "", ...body });
        return new HttpResponse(null, { status: 204 });
      }),
    );

    customRender(
      <SubtitleToolsMenu
        selections={[]}
        missingLanguage={missingLanguage}
        translationSources={translationSources}
        mediaId={42}
        mediaType="source"
        fileActions={false}
        canManualSearch
        canTranscribe
        canUpload
        onAction={vi.fn()}
      >
        <button type="button">Tools</button>
      </SubtitleToolsMenu>,
    );

    await user.click(screen.getByRole("button", { name: "Tools" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Translate..." }),
    );
    await screen.findByRole("dialog", { name: "Translate to Hungarian" });
    await waitFor(() =>
      expect(
        queryClient.getQueryData([QueryKeys.System, "status"]),
      ).toBeDefined(),
    );

    const start = screen.getByRole("button", { name: "Start" });
    expect(start).toBeEnabled();
    await user.click(start);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0]).toMatchObject({
      action: "translate",
      id: "42",
      type: "source",
      language: "hu",
      from_language: "en",
      path: "/movies/m.en.srt",
    });
    expect(patched[0]).not.toHaveProperty("arr_instance_id");
  });

  it("shows SOURCE_EMBEDDED_NOTE and disables Start when a source item only has embedded tracks", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/system/status", () =>
        HttpResponse.json({
          data: {
            translation_availability: { available: true, reason: "" },
          },
        }),
      ),
    );

    customRender(
      <SubtitleToolsMenu
        selections={[]}
        missingLanguage={missingLanguage}
        translationSources={[
          {
            code2: "en",
            name: "English",
            forced: false,
            hi: false,
            path: null,
            codec: "subrip",
          },
        ]}
        mediaId={42}
        mediaType="source"
        fileActions={false}
        onAction={vi.fn()}
      >
        <button type="button">Tools</button>
      </SubtitleToolsMenu>,
    );

    await user.click(screen.getByRole("button", { name: "Tools" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Translate..." }),
    );
    await screen.findByRole("dialog", { name: "Translate to Hungarian" });

    expect(await screen.findByText(SOURCE_EMBEDDED_NOTE)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
  });
});

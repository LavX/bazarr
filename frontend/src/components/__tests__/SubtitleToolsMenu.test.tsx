/* eslint-disable camelcase -- API fixtures use the server's field names. */
/**
 * Missing-subtitle translation opens a single Translate... modal item from the
 * tools menu, where the translation gate is enforced and stale 409 refusals
 * surface the server's reason and re-read status.
 */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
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

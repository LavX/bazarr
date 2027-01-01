/**
 * A subtitle tool is sent to the backend as soon as it is picked.
 *
 * The backend queues each one as a job and answers at once, so there is no
 * client-side queue in between any more: two selections are two requests,
 * made immediately, one per selection.
 */

import { Button, Menu } from "@mantine/core";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import api from "@/apis/raw";
import { customRender, screen, waitFor, within } from "@/tests";
import SubtitleToolsMenu from "./SubtitleToolsMenu";

vi.mock("@/apis/raw", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/apis/raw")>();
  return {
    default: {
      ...actual.default,
      subtitles: {
        ...actual.default.subtitles,
        // eslint-disable-next-line camelcase
        modify: vi.fn().mockResolvedValue({ job_id: 4 }),
        extractEmbedded: vi
          .fn()
          // eslint-disable-next-line camelcase
          .mockResolvedValue({ job_id: 5, path: "/m/a.en.srt" }),
        ocrEmbedded: vi
          .fn()
          // eslint-disable-next-line camelcase
          .mockResolvedValue({ job_id: 6, path: "/m/a.en.srt" }),
      },
    },
  };
});

function selection(path: string): FormType.ModifySubtitle {
  return {
    id: 5,
    type: "movie",
    language: "en",
    path,
    hi: "False",
    forced: "False",
    // eslint-disable-next-line camelcase
    arr_instance_id: 2,
  } as FormType.ModifySubtitle;
}

describe("SubtitleToolsMenu", () => {
  beforeEach(() => {
    vi.mocked(api.subtitles.modify).mockClear();
  });

  it("sends one request per selection as soon as a tool is picked", async () => {
    const user = userEvent.setup();
    customRender(
      <SubtitleToolsMenu
        selections={[selection("/m/a.en.srt"), selection("/m/b.en.srt")]}
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );

    await user.click(screen.getByRole("button", { name: "Tools" }));
    await user.hover(
      await screen.findByRole("menuitem", { name: "Cleanup & Style" }),
    );
    await user.click(await screen.findByText("Remove HI Tags"));

    await waitFor(() => expect(api.subtitles.modify).toHaveBeenCalledTimes(2));
    expect(
      vi.mocked(api.subtitles.modify).mock.calls.map((call) => call[0]),
    ).toEqual(["remove_HI", "remove_HI"]);
    expect(
      vi.mocked(api.subtitles.modify).mock.calls.map((call) => call[1].path),
    ).toEqual(["/m/a.en.srt", "/m/b.en.srt"]);
  });
});

describe("SubtitleToolsMenu red slot", () => {
  it("hides an embedded track instead of deleting it, with its own confirm copy", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    customRender(
      <SubtitleToolsMenu
        selections={[selection("")]}
        embeddedTrack={{ codec: "subrip" }}
        trackLabel="English (HI)"
        onAction={onAction}
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );

    await user.click(screen.getByRole("button", { name: "Tools" }));
    // Wait for the open menu before asserting an item is absent from it.
    const hide = await screen.findByRole("menuitem", { name: "Hide track..." });
    expect(
      screen.queryByRole("menuitem", { name: "Delete..." }),
    ).not.toBeInTheDocument();
    await user.click(hide);

    const dialog = within(
      await screen.findByRole("dialog", { name: "Hide this embedded track?" }),
    );
    expect(
      dialog.getByText(
        "Bazarr+ will stop listing this track for this title and will treat English (HI) as wanted again. The media file is not changed.",
      ),
    ).toBeInTheDocument();
    // The list names the track, never a path: an embedded track has none.
    expect(
      dialog.getByText("English (HI) (embedded track)"),
    ).toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Hide track" }));
    expect(onAction).toHaveBeenCalledWith("hide");
  });

  it("lists every track one Hide takes when several share the key", async () => {
    const user = userEvent.setup();
    customRender(
      <SubtitleToolsMenu
        selections={[selection("")]}
        embeddedTrack={{ codec: "subrip" }}
        trackLabel="English"
        coveredTracks={["English", "English"]}
        onAction={vi.fn()}
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );

    await user.click(screen.getByRole("button", { name: "Tools" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Hide track..." }),
    );
    const dialog = within(
      await screen.findByRole("dialog", { name: "Hide this embedded track?" }),
    );
    expect(dialog.getAllByText("English (embedded track)")).toHaveLength(2);
    expect(
      dialog.getByText(
        "Bazarr+ tells embedded tracks apart only by language, HI and forced, so these 2 tracks are hidden together.",
      ),
    ).toBeInTheDocument();
  });

  it("keeps Delete, and no Hide, on a subtitle file", async () => {
    const user = userEvent.setup();
    customRender(
      <SubtitleToolsMenu
        selections={[selection("/m/a.en.srt")]}
        onAction={vi.fn()}
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );

    await user.click(screen.getByRole("button", { name: "Tools" }));
    expect(
      await screen.findByRole("menuitem", { name: "Delete..." }),
    ).toBeEnabled();
    expect(
      screen.queryByRole("menuitem", { name: "Hide track..." }),
    ).not.toBeInTheDocument();
  });
});

describe("SubtitleToolsMenu modes", () => {
  const SYNC_TOOLS = ["Sync...", "Change Frame Rate...", "Adjust Times..."];
  const CLEANUP_TOOLS = [
    "Remove HI Tags",
    "Remove Style Tags",
    "Remove Emoji",
    "OCR Fixes",
    "Common Fixes",
    "Fix Uppercase",
    "Reverse RTL",
    "Add Color...",
  ];

  async function open(props: Partial<Parameters<typeof SubtitleToolsMenu>[0]>) {
    const user = userEvent.setup();
    customRender(
      <SubtitleToolsMenu
        selections={[selection("")]}
        onAction={vi.fn()}
        {...props}
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );
    await user.click(screen.getByRole("button", { name: "Tools" }));
    await screen.findByRole("menuitem", { name: "Cleanup & Style" });
    return user;
  }

  // Items are looked up with hidden: true so they are found whether or not
  // the dropdown is currently visible: what is checked is what the menu
  // rendered, enabled or not.
  const item = (name: string) =>
    screen.getByRole("menuitem", { name, hidden: true });
  const noItem = (name: string) =>
    screen.queryByRole("menuitem", { name, hidden: true });

  it("external file: every tool, no Extract to file, Delete", async () => {
    const user = await open({ selections: [selection("/m/a.en.srt")] });

    for (const name of ["Translate...", "View", "Edit", "Download"]) {
      expect(item(name)).toBeEnabled();
    }
    await user.hover(item("Sync & Timing"));
    for (const name of [...SYNC_TOOLS, "Two-Point Fit..."]) {
      expect(
        await screen.findByRole("menuitem", { name, hidden: true }),
      ).toBeEnabled();
    }
    await user.hover(item("Cleanup & Style"));
    for (const name of CLEANUP_TOOLS) {
      expect(
        await screen.findByRole("menuitem", { name, hidden: true }),
      ).toBeEnabled();
    }
    expect(noItem("Extract to file")).not.toBeInTheDocument();
    expect(item("Delete...")).toBeEnabled();
  });

  it.each([["subrip"], [null]])(
    "embedded text track (codec %s): every tool but Two-Point Fit, Extract to file, Hide",
    async (codec) => {
      const user = await open({ embeddedTrack: { codec } });

      expect(item("Translate...")).toBeEnabled();
      await user.hover(item("Sync & Timing"));
      for (const name of SYNC_TOOLS) {
        expect(
          await screen.findByRole("menuitem", { name, hidden: true }),
        ).toBeEnabled();
      }
      // Its lines are picked from a file, so it waits for Extract to file.
      expect(
        await screen.findByRole("menuitem", {
          name: "Two-Point Fit...",
          hidden: true,
        }),
      ).toBeDisabled();
      await user.hover(item("Cleanup & Style"));
      for (const name of CLEANUP_TOOLS) {
        expect(
          await screen.findByRole("menuitem", { name, hidden: true }),
        ).toBeEnabled();
      }
      expect(item("Extract to file")).toBeEnabled();
      // They read the track out of the video; nothing is written until Save.
      for (const name of ["View", "Edit", "Download"]) {
        expect(item(name)).toBeEnabled();
      }
      expect(item("Search")).toBeDisabled();
      expect(item("Hide track...")).toBeEnabled();
      expect(noItem("Delete...")).not.toBeInTheDocument();
      expect(screen.queryByText(/Image-based track/)).not.toBeInTheDocument();
    },
  );

  it.each([
    [
      "pgs",
      "Image-based track (PGS): the tools, Translate, View, Edit and Download need text. OCR to text reads it into an SRT; Extract to file copies it out as it is, for players.",
    ],
    [
      "vobsub",
      "Image-based track (VobSub): the tools, Translate, View, Edit and Download need text. OCR to text reads it into an SRT; Extract to file copies it out as it is, for players.",
    ],
    [
      "dvbsub",
      "Image-based track (DVB): the tools, Translate, View, Edit and Download need text, and OCR cannot read DVB tracks. Extract to file copies it out as it is, for players.",
    ],
  ])(
    "embedded image-based track (%s): OCR where it can read it, Extract to file and Hide",
    async (codec, note) => {
      const user = await open({ embeddedTrack: { codec } });

      expect(screen.getByText(note)).toBeInTheDocument();
      for (const name of [
        "Translate...",
        "View",
        "Edit",
        "Download",
        "Search",
      ]) {
        expect(item(name)).toBeDisabled();
      }
      await user.hover(item("Sync & Timing"));
      for (const name of [...SYNC_TOOLS, "Two-Point Fit..."]) {
        expect(
          await screen.findByRole("menuitem", { name, hidden: true }),
        ).toBeDisabled();
      }
      await user.hover(item("Cleanup & Style"));
      for (const name of CLEANUP_TOOLS) {
        expect(
          await screen.findByRole("menuitem", { name, hidden: true }),
        ).toBeDisabled();
      }
      expect(item("Extract to file")).toBeEnabled();
      expect(item("Hide track...")).toBeEnabled();
    },
  );

  it("a tool on an embedded row sends the row's codec", async () => {
    vi.mocked(api.subtitles.modify).mockClear();
    const user = await open({ embeddedTrack: { codec: "ass" } });

    await user.hover(item("Cleanup & Style"));
    await user.click(
      await screen.findByRole("menuitem", {
        name: "Remove HI Tags",
        hidden: true,
      }),
    );

    await waitFor(() => expect(api.subtitles.modify).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.subtitles.modify).mock.calls[0]).toEqual([
      "remove_HI",
      expect.objectContaining({ path: "", language: "en", codec: "ass" }),
    ]);
  });

  it("Extract to file sends the row with its codec", async () => {
    vi.mocked(api.subtitles.extractEmbedded).mockClear();
    const user = await open({ embeddedTrack: { codec: "pgs" } });

    await user.click(item("Extract to file"));

    await waitFor(() =>
      expect(api.subtitles.extractEmbedded).toHaveBeenCalledTimes(1),
    );
    expect(
      vi.mocked(api.subtitles.extractEmbedded).mock.calls[0][0],
    ).toMatchObject({
      id: 5,
      type: "movie",
      language: "en",
      path: "",
      codec: "pgs",
    });
  });
});

describe("SubtitleToolsMenu, View, Edit and Download on an embedded track", () => {
  // hidden: true dates from when jsdom's missing layout made Mantine hide
  // the dropdown. The test theme now turns that check off, so it only widens
  // the query and finds the rows either way.
  const item = (name: string) =>
    screen.findByRole("menuitem", { name, hidden: true });

  function showEmbedded(codec: string | null, onAction = vi.fn()) {
    customRender(
      <SubtitleToolsMenu
        selections={[selection("")]}
        embeddedTrack={{ codec }}
        trackLabel="English"
        onAction={onAction}
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );
    return onAction;
  }

  it.each(["View", "Edit", "Download"])(
    "hands %s on a text track to the row",
    async (name) => {
      const user = userEvent.setup();
      const onAction = showEmbedded("ass");

      await user.click(screen.getByRole("button", { name: "Tools" }));
      await user.click(await item(name));

      expect(onAction).toHaveBeenCalledWith(name.toLowerCase());
    },
  );

  it("shows View and Edit as unavailable where nothing can open them", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    customRender(
      <SubtitleToolsMenu
        selections={[selection("")]}
        canOpenInEditor={false}
        onAction={onAction}
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );

    await user.click(screen.getByRole("button", { name: "Tools" }));

    expect(await item("View")).toBeDisabled();
    expect(await item("Edit")).toBeDisabled();
    expect(await item("Download")).toBeEnabled();
  });

  it("explains an image-based track in one line", async () => {
    const user = userEvent.setup();
    showEmbedded("pgs");

    await user.click(screen.getByRole("button", { name: "Tools" }));
    await item("View");

    expect(screen.getAllByText(/Image-based track/)).toHaveLength(1);
  });
});

describe("SubtitleToolsMenu OCR to text", () => {
  const OCR_TOOLTIP =
    "Reads the image subtitles with Tesseract and writes an SRT next to the video. Italics are not preserved.";

  async function open(props: Partial<Parameters<typeof SubtitleToolsMenu>[0]>) {
    const user = userEvent.setup();
    customRender(
      <SubtitleToolsMenu
        selections={[selection("")]}
        onAction={vi.fn()}
        {...props}
      >
        <Button>Tools</Button>
      </SubtitleToolsMenu>,
    );
    await user.click(screen.getByRole("button", { name: "Tools" }));
    await screen.findByRole("menuitem", { name: "Cleanup & Style" });
    return user;
  }

  const menuItem = (name: string | RegExp) =>
    screen.getByRole("menuitem", { name, hidden: true });
  const noItem = (name: string) =>
    screen.queryByRole("menuitem", { name, hidden: true });

  beforeEach(() => {
    vi.mocked(api.subtitles.ocrEmbedded).mockClear();
  });

  it.each([["pgs"], ["vobsub"], ["hdmv_pgs_subtitle"], ["dvd_subtitle"]])(
    "is offered on a %s row, above Extract to file",
    async (codec) => {
      await open({ embeddedTrack: { codec } });

      const ocr = menuItem("OCR to text...");
      expect(ocr).toBeEnabled();
      expect(
        ocr.compareDocumentPosition(menuItem("Extract to file")) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    },
  );

  it.each([
    ["DVB", { embeddedTrack: { codec: "dvbsub" } }],
    ["an unknown codec", { embeddedTrack: { codec: null } }],
    ["a text track", { embeddedTrack: { codec: "subrip" } }],
    ["an external file", { selections: [selection("/m/a.en.srt")] }],
  ])("is absent on %s", async (_kind, props) => {
    await open(props);

    expect(noItem("OCR to text...")).not.toBeInTheDocument();
  });

  it("explains itself on hover", async () => {
    const user = await open({ embeddedTrack: { codec: "pgs" } });

    await user.hover(menuItem("OCR to text..."));

    expect(await screen.findByText(OCR_TOOLTIP)).toBeInTheDocument();
  });

  it("queues the job for the row with its codec, with no confirmation", async () => {
    const user = await open({ embeddedTrack: { codec: "vobsub" } });

    await user.click(menuItem("OCR to text..."));

    await waitFor(() =>
      expect(api.subtitles.ocrEmbedded).toHaveBeenCalledTimes(1),
    );
    expect(vi.mocked(api.subtitles.ocrEmbedded).mock.calls[0][0]).toMatchObject(
      {
        id: 5,
        type: "movie",
        language: "en",
        path: "",
        codec: "vobsub",
      },
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(
      await screen.findByText(
        "Reading the track into a.en.srt. Follow it in Jobs.",
      ),
    ).toBeInTheDocument();
  });

  describe("Translate from an embedded source", () => {
    const NOTE =
      "Reads the track with OCR first and saves the result as a subtitle file in your subtitle folder, named like downloaded subtitles, then translates it.";
    const source = (codec: string | null, extra: Partial<Subtitle> = {}) =>
      ({
        code2: "en",
        name: "English",
        path: null,
        hi: false,
        forced: false,
        codec,
        ...extra,
      }) as Subtitle;

    async function sourceOptions(user: ReturnType<typeof userEvent.setup>) {
      const combobox = screen.getByRole("combobox", {
        name: "Source subtitle",
      });
      await user.click(combobox);
      const dropdown = await waitFor(() => {
        // eslint-disable-next-line testing-library/no-node-access
        const el = document.getElementById(
          combobox.getAttribute("aria-controls") ?? "",
        );
        expect(el).not.toBeNull();
        return el!;
      });
      return {
        combobox,
        options: within(dropdown).getAllByRole("option", { hidden: true }),
      };
    }

    async function openMissing(
      sources: Subtitle[],
      mediaType: "movie" | "episode" | "sports" = "movie",
    ) {
      const user = userEvent.setup();
      customRender(
        <SubtitleToolsMenu
          selections={[]}
          missingLanguage={{
            code2: "hu",
            name: "Hungarian",
            hi: false,
            forced: false,
            path: null,
          }}
          translationSources={sources}
          mediaId={5}
          mediaType={mediaType}
          onAction={vi.fn()}
        >
          <Button>Tools</Button>
        </SubtitleToolsMenu>,
      );
      await user.click(screen.getByRole("button", { name: "Tools" }));
      await user.click(
        await screen.findByRole("menuitem", {
          name: "Translate...",
          hidden: true,
        }),
      );
      await screen.findByRole("dialog", { name: "Translate to Hungarian" });
      return user;
    }

    beforeEach(() => {
      vi.mocked(api.subtitles.modify).mockClear();
    });

    it.each([
      ["pgs", "PGS"],
      ["vobsub", "VobSub"],
    ])(
      "is enabled on a %s source and says it reads the track with OCR first",
      async (codec, label) => {
        await openMissing([source(codec)]);

        expect(
          screen.getByRole("combobox", { name: "Source subtitle" }),
        ).toHaveValue(`English (embedded ${label}, read with OCR)`);
        expect(screen.getByText(NOTE)).toBeInTheDocument();
        expect(screen.getByRole("button", { name: "Start" })).toBeEnabled();
      },
    );

    it.each([["hdmv_pgs_subtitle"], ["dvd_subtitle"], ["dvd"]])(
      "reads a %s source with OCR as well",
      async (codec) => {
        await openMissing([source(codec)]);

        const input = screen.getByRole("combobox", {
          name: "Source subtitle",
        }) as HTMLInputElement;
        expect(input.value).toMatch(/^English \(embedded .*, read with OCR\)$/);
        expect(screen.getByText(NOTE)).toBeInTheDocument();
      },
    );

    it("does not promise a file name or a folder the settings may change", async () => {
      await openMissing([
        source("pgs", { hi: true }),
        source("vobsub", { forced: true }),
        source("pgs"),
      ]);

      expect(screen.getByText(NOTE)).toBeInTheDocument();
      expect(screen.queryByText(/<video>/)).not.toBeInTheDocument();
      expect(screen.queryByText(/\.hi\b/)).not.toBeInTheDocument();
      expect(screen.queryByText(/next to the video/)).not.toBeInTheDocument();
    });

    it("keeps DVB disabled, with no text to read", async () => {
      const user = await openMissing([source("dvbsub")]);

      const { options } = await sourceOptions(user);
      const dvb = options.find((o) =>
        o.textContent?.includes("English (embedded DVB, no text)"),
      );
      expect(dvb).toHaveAttribute("aria-disabled", "true");
      expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
    });

    it("leaves a text or unknown source selectable, with no OCR note", async () => {
      const user = await openMissing([
        source("subrip"),
        source(null, { hi: true }),
      ]);

      const { options } = await sourceOptions(user);
      expect(options).toHaveLength(2);
      options.forEach((opt) =>
        expect(opt).not.toHaveAttribute("aria-disabled", "true"),
      );
      expect(screen.queryByText(/Reads the track with OCR/)).toBeNull();
    });

    it("disables an image source on a sports event and points to OCR to text", async () => {
      const user = await openMissing([source("pgs")], "sports");

      const { options } = await sourceOptions(user);
      const pgs = options.find((o) =>
        o.textContent?.includes("English (embedded PGS, read with OCR)"),
      );
      expect(pgs).toHaveAttribute("aria-disabled", "true");
      expect(
        screen.getByText(
          "Not available for sports events. Run OCR to text on this track first, then translate the file it writes.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
    });

    it("sends the selected source row's codec with the request", async () => {
      const user = await openMissing([source("pgs"), source("subrip")]);

      // Default prefers text over OCR; switch explicitly to PGS and submit.
      const { options } = await sourceOptions(user);
      await user.click(
        options.find((o) =>
          o.textContent?.includes("English (embedded PGS, read with OCR)"),
        )!,
      );
      await user.click(screen.getByRole("button", { name: "Start" }));

      await waitFor(() =>
        expect(api.subtitles.modify).toHaveBeenCalledTimes(1),
      );
      const [action, form] = vi.mocked(api.subtitles.modify).mock.calls[0];
      expect(action).toBe("translate");
      expect(form).toMatchObject({
        id: 5,
        type: "movie",
        language: "hu",
        path: "",
        // eslint-disable-next-line camelcase
        from_language: "en",
        codec: "pgs",
      });
    });

    it("sends no codec for a source row whose format is not known", async () => {
      const user = await openMissing([source(null)]);

      await user.click(screen.getByRole("button", { name: "Start" }));

      await waitFor(() =>
        expect(api.subtitles.modify).toHaveBeenCalledTimes(1),
      );
      const form = vi.mocked(api.subtitles.modify).mock.calls[0][1];
      expect(form.codec).toBeUndefined();
    });

    it("invokes edit action and renders extraActions divider on missing menu", async () => {
      const user = userEvent.setup();
      const onAction = vi.fn();
      customRender(
        <SubtitleToolsMenu
          selections={[]}
          missingLanguage={{
            code2: "hu",
            name: "Hungarian",
            hi: false,
            forced: false,
            path: null,
          }}
          mediaId={5}
          mediaType="movie"
          fileActions
          canSearch
          canUpload
          canOpenInEditor
          onAction={onAction}
          extraActions={<Menu.Item>Extra Missing Action</Menu.Item>}
        >
          <Button>Missing</Button>
        </SubtitleToolsMenu>,
      );

      await user.click(screen.getByRole("button", { name: "Missing" }));
      expect(
        await screen.findByRole("menuitem", {
          name: "Extra Missing Action",
          hidden: true,
        }),
      ).toBeInTheDocument();
      await user.click(
        await screen.findByRole("menuitem", {
          name: "Create in Editor",
          hidden: true,
        }),
      );
      expect(onAction).toHaveBeenCalledWith("edit");
    });

    it("opens TranslationModal when clicking direct Translate... on a regular track", async () => {
      const user = userEvent.setup();
      customRender(
        <SubtitleToolsMenu
          selections={[selection("/movies/a.en.srt")]}
          mediaId={5}
          mediaType="movie"
        >
          <Button>Tools</Button>
        </SubtitleToolsMenu>,
      );

      await user.click(screen.getByRole("button", { name: "Tools" }));
      await user.click(
        await screen.findByRole("menuitem", {
          name: "Translate...",
          hidden: true,
        }),
      );
      expect(await screen.findByRole("dialog")).toBeInTheDocument();
    });

    it("preserves selected subtitle filename in plugin action subtitleRef", async () => {
      const user = userEvent.setup();
      const listSpy = vi.spyOn(api.pluginTools, "list").mockResolvedValue({
        // eslint-disable-next-line camelcase -- API fixture
        subtitle_actions: [
          {
            // eslint-disable-next-line camelcase -- API fixture
            plugin_id: "ai_repair",
            id: "repair",
            label: "Repair subtitle",
            description: "Fix timing",
            op: "process",
            // eslint-disable-next-line camelcase -- API fixture
            media_types: ["movie"],
            // eslint-disable-next-line camelcase -- API fixture
            requires_existing_subtitle: true,
            group: "AI Repair",
            // eslint-disable-next-line camelcase -- API fixture
            supports_preview: false,
            formats: ["srt", "ass"],
            profiles: [],
          },
        ],
        // eslint-disable-next-line camelcase -- API fixture
        media_actions: [],
        // eslint-disable-next-line camelcase -- API fixture
        selectable_options: {},
        // eslint-disable-next-line camelcase -- API fixture
        option_slots: {},
      });
      const runSpy = vi
        .spyOn(api.pluginTools, "run")
        // eslint-disable-next-line camelcase -- API fixture
        .mockResolvedValue({ job_id: 77 });

      try {
        customRender(
          <SubtitleToolsMenu
            selections={[selection("/movies/movie.en.ass")]}
            mediaId={5}
            mediaType="movie"
          >
            <Button>Tools</Button>
          </SubtitleToolsMenu>,
        );

        await user.click(screen.getByRole("button", { name: "Tools" }));
        await user.hover(
          await screen.findByRole("menuitem", {
            name: "AI Repair",
            hidden: true,
          }),
        );
        await user.click(
          await screen.findByRole("menuitem", {
            name: "Repair subtitle",
            hidden: true,
          }),
        );
        const dialog = await screen.findByRole("dialog");
        await user.click(
          within(dialog).getByRole("button", { name: "Confirm" }),
        );
        await waitFor(() => expect(runSpy).toHaveBeenCalledTimes(1));
        expect(runSpy).toHaveBeenCalledWith(
          expect.objectContaining({
            // eslint-disable-next-line camelcase -- API payload
            subtitle_ref: {
              language: "en",
              hi: false,
              forced: false,
              filename: "movie.en.ass",
            },
          }),
        );
      } finally {
        listSpy.mockRestore();
        runSpy.mockRestore();
      }
    });
  });

  describe("provisional AI subtitle pin action", () => {
    it("shows Keep AI subtitle only when provisionalAi is true and triggers pin-provisional", async () => {
      const user = userEvent.setup();
      const onAction = vi.fn();

      customRender(
        <SubtitleToolsMenu
          selections={[selection("/movies/movie.en.srt")]}
          mediaId={5}
          mediaType="movie"
          provisionalAi
          onAction={onAction}
        >
          <Button>Tools</Button>
        </SubtitleToolsMenu>,
      );

      await user.click(screen.getByRole("button", { name: "Tools" }));
      const keepItem = await screen.findByRole("menuitem", {
        name: "Keep AI subtitle",
        hidden: true,
      });
      await user.click(keepItem);
      expect(onAction).toHaveBeenCalledWith("pin-provisional");
    });

    it("omits Keep AI subtitle for normal non-provisional sidecars", async () => {
      const user = userEvent.setup();

      customRender(
        <SubtitleToolsMenu
          selections={[selection("/movies/movie.en.srt")]}
          mediaId={5}
          mediaType="movie"
          onAction={vi.fn()}
        >
          <Button>Tools</Button>
        </SubtitleToolsMenu>,
      );

      await user.click(screen.getByRole("button", { name: "Tools" }));
      await screen.findByRole("menuitem", { name: /Delete/i, hidden: true });
      expect(
        screen.queryByRole("menuitem", {
          name: "Keep AI subtitle",
          hidden: true,
        }),
      ).not.toBeInTheDocument();
    });
  });
});

/* eslint-disable camelcase -- API fixtures use the server's field names. */
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import type { ArrInstance } from "@/apis/raw/arrInstances";
import type { MediaServerInstance } from "@/apis/raw/mediaServers";
import type { MediaSource } from "@/apis/raw/mediaSources";
import MediaSourcesBar from "@/pages/views/MediaSourcesBar";
import { customRender, screen, within } from "@/tests";
import server from "@/tests/mocks/node";

const arrInstances: ArrInstance[] = [
  {
    id: 1,
    kind: "sonarr",
    stable_key: "sonarr:1",
    name: "Sonarr Main",
    display_name: "Sonarr Main",
    ip: "127.0.0.1",
    port: 8989,
    base_url: "/",
    ssl: false,
    verify_ssl: true,
    http_timeout: 60,
    enabled: true,
    is_default: true,
    api_key_set: true,
    subtitle_settings: {},
    media_defaults: {},
    sports_settings: {},
    path_mappings: [],
  },
  {
    id: 2,
    kind: "radarr",
    stable_key: "radarr:2",
    name: "Radarr 4K",
    display_name: "Radarr 4K",
    ip: "127.0.0.1",
    port: 7878,
    base_url: "/",
    ssl: false,
    verify_ssl: true,
    http_timeout: 60,
    enabled: false,
    is_default: true,
    api_key_set: true,
    subtitle_settings: {},
    media_defaults: {},
    sports_settings: {},
    path_mappings: [],
  },
  {
    id: 3,
    kind: "sportarr",
    stable_key: "sportarr:3",
    name: "Sportarr",
    display_name: "Sportarr",
    ip: "127.0.0.1",
    port: 8686,
    base_url: "/",
    ssl: false,
    verify_ssl: true,
    http_timeout: 60,
    enabled: true,
    is_default: true,
    api_key_set: true,
    subtitle_settings: {},
    media_defaults: {},
    sports_settings: {},
    path_mappings: [],
  },
];

const folderSources: MediaSource[] = [
  {
    id: 10,
    kind: "folder",
    name: "Local NAS",
    enabled: true,
    scan_frequency_hours: 12,
    libraries: [
      {
        id: 101,
        locator: "/media/tv",
        content_kind: "series",
        profile_id: null,
        enabled: true,
        last_scan_status: "ok",
        last_scan_message: null,
      },
      {
        id: 102,
        locator: "/media/movies",
        content_kind: "movie",
        profile_id: null,
        enabled: true,
        last_scan_status: "ok",
        last_scan_message: null,
      },
    ],
  },
];

const jellyfinServer: MediaServerInstance = {
  id: "jf-1",
  kind: "jellyfin",
  name: "Home Jellyfin",
  enabled: true,
  url: "http://jellyfin.local:8096",
  verify_ssl: true,
  api_key_set: true,
  path_mappings: [],
  refresh_movies: true,
  refresh_episodes: true,
  options: {},
  external_url: "",
};

function setupHandlers(
  instances: ArrInstance[] = arrInstances,
  sources: MediaSource[] = folderSources,
  mediaServers: MediaServerInstance[] = [],
) {
  server.use(
    http.get("/api/system/arr-instances", () => HttpResponse.json(instances)),
    http.get("/api/system/media-sources", () =>
      HttpResponse.json({ data: sources }),
    ),
    http.get("/api/system/media-server-instances", ({ request }) => {
      const kind = new URL(request.url).searchParams.get("kind");
      return HttpResponse.json({
        data: kind
          ? mediaServers.filter((item) => item.kind === kind)
          : mediaServers,
      });
    }),
    http.get("/api/system/media-sources/server-libraries", () =>
      HttpResponse.json({
        data: [
          {
            id: "lib-tv",
            name: "TV Shows",
            content_kind: "series",
            roots: [{ server_path: "/tv", local_path: "/media/tv" }],
          },
        ],
      }),
    ),
    http.get("/api/system/languages/profiles", () => HttpResponse.json([])),
  );
}

describe("MediaSourcesBar", () => {
  it("shows only sources for the active media kind and opens configuration modals", async () => {
    const user = userEvent.setup();
    setupHandlers();

    customRender(<MediaSourcesBar mediaKind="series" />);

    const bar = screen.getByRole("region", { name: "Series sources" });
    expect(
      await within(bar).findByRole("button", { name: "Sonarr Main" }),
    ).toBeInTheDocument();
    expect(
      within(bar).getByRole("button", { name: "Local NAS" }),
    ).toBeInTheDocument();
    expect(
      within(bar).queryByRole("button", { name: "Radarr 4K" }),
    ).not.toBeInTheDocument();
    expect(
      within(bar).queryByRole("button", { name: "Sportarr" }),
    ).not.toBeInTheDocument();

    // Clicking an Arr chip opens InstanceFormModal pre-filled for editing.
    await user.click(within(bar).getByRole("button", { name: "Sonarr Main" }));
    const instanceDialog = await screen.findByRole("dialog");
    expect(
      within(instanceDialog).getByRole("textbox", { name: /Name/i }),
    ).toHaveValue("Sonarr Main");
    await user.keyboard("{Escape}");

    // Clicking a local folder chip opens its menu; Edit library opens SourceFormModal.
    await user.click(within(bar).getByRole("button", { name: "Local NAS" }));
    expect(
      await screen.findByRole("menuitem", { name: "Edit library" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Edit folder source" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Scan now" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Remove library" }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("menuitem", { name: "Edit library" }));
    const editDialog = await screen.findByRole("dialog", {
      name: "Edit library",
    });
    expect(
      within(editDialog).getByRole("textbox", { name: /Folder path/i }),
    ).toHaveValue("/media/tv");
  });

  it("preselects the page media kind when adding a local folder on empty or populated pages", async () => {
    const user = userEvent.setup();
    setupHandlers([], []);

    customRender(<MediaSourcesBar mediaKind="sports" />);

    expect(
      await screen.findByText(
        "No Sportarr, local folder, Jellyfin, or Emby sources configured.",
      ),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Add source" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Add local folder..." }),
    );

    const dialog = await screen.findByRole("dialog", {
      name: "Add folder source",
    });
    expect(
      within(dialog).getByRole("combobox", { name: "Content kind" }),
    ).toHaveValue("Sports");
  });

  it("offers adding a library to an existing folder source or creating a new Arr instance from Movies", async () => {
    const user = userEvent.setup();
    setupHandlers();

    customRender(<MediaSourcesBar mediaKind="movie" />);

    await screen.findByRole("button", { name: "Radarr 4K" });

    await user.click(screen.getByRole("button", { name: "Add source" }));
    expect(
      await screen.findByRole("menuitem", {
        name: "Add movies folder to Local NAS...",
      }),
    ).toBeInTheDocument();
    await user.click(
      screen.getByRole("menuitem", {
        name: "Add movies folder to Local NAS...",
      }),
    );

    const addLibDialog = await screen.findByRole("dialog", {
      name: "Add library",
    });
    expect(
      within(addLibDialog).getByRole("combobox", { name: "Content kind" }),
    ).toHaveValue("Movies");
    await user.keyboard("{Escape}");

    await user.click(screen.getByRole("button", { name: "Add source" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Add Radarr instance..." }),
    );
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("shows configured Jellyfin libraries with inline root editing and offers Jellyfin library addition", async () => {
    const user = userEvent.setup();
    const jfSources: MediaSource[] = [
      {
        id: 22,
        kind: "jellyfin",
        media_server_instance_id: "jf-1",
        name: "Home Jellyfin",
        enabled: true,
        scan_frequency_hours: 12,
        libraries: [
          {
            id: 201,
            locator: "lib-shows",
            name: "Anime",
            content_kind: "series",
            profile_id: null,
            enabled: true,
            last_scan_status: "ok",
            last_scan_message: null,
            roots: [{ server_path: "/srv/anime", local_path: "/local/anime" }],
          },
        ],
      },
    ];
    setupHandlers([], jfSources, [jellyfinServer]);

    customRender(<MediaSourcesBar mediaKind="series" />);

    const chip = await screen.findByRole("button", {
      name: "Home Jellyfin: Anime",
    });
    await user.click(chip);

    expect(
      await screen.findByRole("menuitem", { name: "Edit library roots" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Edit server connection" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Scan now" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Configure in Connections" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Remove library" }),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("menuitem", { name: "Edit library roots" }),
    );
    const rootsDialog = await screen.findByRole("dialog", {
      name: "Edit library roots",
    });
    expect(
      within(rootsDialog).getByRole("textbox", { name: /Server path 1/i }),
    ).toHaveValue("/srv/anime");
    await user.keyboard("{Escape}");

    await user.click(screen.getByRole("button", { name: "Add source" }));
    await user.click(
      await screen.findByRole("menuitem", {
        name: "Add library from Home Jellyfin...",
      }),
    );
    expect(
      await screen.findByRole("dialog", { name: "Add server library" }),
    ).toBeInTheDocument();
  });

  it("offers adding a Jellyfin or Emby server when none are configured", async () => {
    const user = userEvent.setup();
    setupHandlers([], [], []);

    customRender(<MediaSourcesBar mediaKind="movie" />);

    await screen.findByText(
      "No Radarr, local folder, Jellyfin, or Emby sources configured.",
    );

    await user.click(screen.getByRole("button", { name: "Add source" }));
    expect(
      await screen.findByRole("menuitem", { name: "Add Jellyfin server..." }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Add Emby server..." }),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("menuitem", { name: "Add Jellyfin server..." }),
    );
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("shows scan status and message in the chip tooltip for partial server and folder scans", async () => {
    const user = userEvent.setup();
    const sources: MediaSource[] = [
      {
        id: 2,
        kind: "jellyfin",
        media_server_instance_id: jellyfinServer.id,
        name: "Home Jellyfin",
        enabled: true,
        scan_frequency_hours: 12,
        libraries: [
          {
            id: 20,
            locator: "lib-uuid-123",
            name: "Movies",
            content_kind: "movie",
            profile_id: null,
            enabled: true,
            last_scan_status: "partial",
            last_scan_message: "1 path could not be read due to permissions",
            roots: [
              { server_path: "/srv/movies", local_path: "/local/movies" },
            ],
          },
        ],
      },
      {
        id: 3,
        kind: "folder",
        name: "Local Movies",
        enabled: true,
        scan_frequency_hours: 12,
        libraries: [
          {
            id: 21,
            locator: "/media/movies",
            content_kind: "movie",
            profile_id: null,
            enabled: true,
            last_scan_status: "root_missing",
            last_scan_message: "The folder is missing or unreadable.",
          },
        ],
      },
    ];
    setupHandlers([], sources, [jellyfinServer]);

    customRender(<MediaSourcesBar mediaKind="movie" />);
    const serverChip = await screen.findByRole("button", {
      name: "Home Jellyfin: Movies",
    });
    await user.hover(serverChip);
    expect(
      await screen.findByText(
        "Home Jellyfin: Movies (Partial scan: 1 path could not be read due to permissions)",
      ),
    ).toBeInTheDocument();

    await user.unhover(serverChip);
    const folderChip = screen.getByRole("button", { name: "Local Movies" });
    await user.hover(folderChip);
    expect(
      await screen.findByText(
        "Local Movies: /media/movies (Folder unavailable: The folder is missing or unreadable.)",
      ),
    ).toBeInTheDocument();
  });
});

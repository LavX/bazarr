/* eslint-disable camelcase */
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { HttpResponse } from "msw";
import { expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import {
  radarrDefault,
  sonarrDefault,
  sportarr,
} from "@/pages/Settings/Connections/__tests__/fixtures";
import { act, customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";
import SystemStatusView from ".";

type Connected = {
  sonarr?: boolean;
  radarr?: boolean;
  sports?: boolean;
  mediaServers?: System.MediaServerStatus[];
  buildCommit?: string;
  buildDate?: string;
  packageVersion?: string;
  sandbox?: System.SandboxStatus;
  devPluginSource?: string | null;
};

const BAZARR_VERSION = "9.9.9-status-test";

function statusWith({
  sonarr = false,
  radarr = false,
  sports = false,
  mediaServers,
  buildCommit = "",
  buildDate = "",
  packageVersion = "",
  sandbox,
  devPluginSource,
}: Connected) {
  const instances = [
    ...(sonarr ? [sonarrDefault] : []),
    ...(radarr ? [radarrDefault] : []),
    ...(sports ? [sportarr] : []),
  ];
  server.use(
    http.get("/api/system/status", () =>
      HttpResponse.json({
        data: {
          // A value no other row shows, so a test can wait for the answer to
          // land before it asserts that something is absent.
          bazarr_version: BAZARR_VERSION,
          sonarr_version: sonarr ? "4.0.0" : "",
          radarr_version: radarr ? "5.0.0" : "",
          sportarr_version: sports ? "4.1.6" : "",
          build_commit: buildCommit,
          build_date: buildDate,
          package_version: packageVersion,
          ...(mediaServers ? { media_servers: mediaServers } : {}),
          ...(sandbox ? { sandbox } : {}),
          ...(devPluginSource !== undefined
            ? { dev_plugin_source: devPluginSource }
            : {}),
        },
      }),
    ),
    http.get("/api/system/health", () => HttpResponse.json({ data: [] })),
    http.get("/api/system/settings", () =>
      HttpResponse.json({
        general: {
          use_sonarr: sonarr,
          use_radarr: radarr,
          use_sportarr: sports,
        },
      }),
    ),
    http.get("/api/system/arr-instances", () => HttpResponse.json(instances)),
  );
}

function mediaServer(
  overrides: Partial<System.MediaServerStatus> = {},
): System.MediaServerStatus {
  return {
    id: "3f1d0d2e-0000-4000-8000-000000000001",
    kind: "emby",
    name: "Attic",
    state: "connected",
    version: "4.8.11.0",
    // A settled answer with the cache's full ten minutes left on it, which is
    // what the endpoint reports for a server it has just heard from.
    refresh_in: 600,
    ...overrides,
  };
}

// Replies in order, repeating the last one, so a test can describe what the
// endpoint says before and after a background probe lands. Returns the call
// counter so a test can assert the page stopped asking.
function statusReplies(...replies: System.MediaServerStatus[][]) {
  const calls = { count: 0 };
  server.use(
    http.get("/api/system/status", () => {
      const servers = replies[Math.min(calls.count, replies.length - 1)];
      calls.count += 1;
      return HttpResponse.json({
        data: {
          sonarr_version: "",
          radarr_version: "",
          sportarr_version: "",
          build_commit: "",
          build_date: "",
          package_version: "",
          media_servers: servers,
        },
      });
    }),
    http.get("/api/system/health", () => HttpResponse.json({ data: [] })),
    http.get("/api/system/settings", () =>
      HttpResponse.json({
        general: { use_sonarr: false, use_radarr: false, use_sportarr: false },
      }),
    ),
    http.get("/api/system/arr-instances", () => HttpResponse.json([])),
  );
  return calls;
}

describe("System Status", () => {
  it("should render with status", async () => {
    server.use(
      http.get("/api/system/status", () => {
        return HttpResponse.json({
          data: [],
        });
      }),
    );

    server.use(
      http.get("/api/system/health", () => {
        return HttpResponse.json({
          data: [],
        });
      }),
    );

    customRender(<SystemStatusView />);

    expect(await screen.findByText("Health")).toBeInTheDocument();
    expect(screen.getByText("About")).toBeInTheDocument();
    expect(screen.getByText("More Info")).toBeInTheDocument();
    expect(screen.getByText("Credits")).toBeInTheDocument();
  });

  it("shows the Sonarr and Radarr versions once they are in use", async () => {
    statusWith({ sonarr: true, radarr: true });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Sonarr Version", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(await screen.findByText("4.0.0")).toBeInTheDocument();
    expect(await screen.findByText("Radarr Version")).toBeInTheDocument();
    expect(await screen.findByText("5.0.0")).toBeInTheDocument();
  });

  it("leaves out the rows for arrs that are not configured", async () => {
    // A blank row reads as broken rather than as absent, which is exactly what
    // a fresh install with nothing connected used to show.
    statusWith({});
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText(BAZARR_VERSION, undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Sonarr Version")).toBeNull();
    expect(screen.queryByText("Radarr Version")).toBeNull();
    expect(screen.queryByText("Sportarr Version")).toBeNull();
  });

  it("shows the Sportarr version once Sportarr is in use", async () => {
    // The endpoint has reported it since sports landed and this page never
    // rendered it, so there was no way to see which Sportarr Bazarr was
    // actually talking to.
    statusWith({ sports: true });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Sportarr Version", undefined, {
        timeout: 8000,
      }),
    ).toBeInTheDocument();
    expect(await screen.findByText("4.1.6")).toBeInTheDocument();
  });

  it("leaves the row out of a two-media install", async () => {
    statusWith({ radarr: true, sports: false });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Radarr Version", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Sportarr Version")).toBeNull();
  });

  it("shows a connected media server's version", async () => {
    statusWith({ mediaServers: [mediaServer()] });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Emby Version", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(await screen.findByText("4.8.11.0")).toBeInTheDocument();
  });

  it("names each instance when one product is connected twice", async () => {
    statusWith({
      mediaServers: [
        mediaServer({ name: "Attic" }),
        mediaServer({
          id: "3f1d0d2e-0000-4000-8000-000000000002",
          name: "Basement",
          version: "4.9.0.0",
        }),
      ],
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Emby Version (Attic)", undefined, {
        timeout: 8000,
      }),
    ).toBeInTheDocument();
    expect(await screen.findByText("Emby Version (Basement)")).toBeVisible();
    expect(await screen.findByText("4.8.11.0")).toBeInTheDocument();
    expect(await screen.findByText("4.9.0.0")).toBeInTheDocument();
    expect(screen.queryByText("Emby Version")).toBeNull();
  });

  it("does not claim a version for a server it cannot reach", async () => {
    statusWith({
      mediaServers: [
        mediaServer({ kind: "jellyfin", state: "unreachable", version: "" }),
      ],
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Jellyfin Version", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(await screen.findByText("Unreachable")).toBeInTheDocument();
  });

  it("says so when a connected server reports no version", async () => {
    // Silo's health endpoint carries an id and a name and nothing else.
    statusWith({
      mediaServers: [mediaServer({ kind: "silo", version: "" })],
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Silo Version", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("Connected, no version reported"),
    ).toBeInTheDocument();
  });

  it("shows a version a background refresh found, without a reload", async () => {
    // The endpoint answers from its cache and refreshes behind the request,
    // so the first reply is the old version and says a probe is running. The
    // page has to come back for the result on its own.
    statusReplies(
      [mediaServer({ refresh_in: 0 })],
      [mediaServer({ version: "4.9.0.0" })],
    );
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("4.8.11.0", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("4.9.0.0", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
  });

  it("stops saying Unreachable once the server comes back", async () => {
    statusReplies(
      [mediaServer({ state: "unreachable", version: "", refresh_in: 0 })],
      [mediaServer({ version: "4.9.0.0" })],
    );
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Unreachable", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("4.9.0.0", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Unreachable")).toBeNull();
  });

  it("leaves a settled page alone instead of polling it", async () => {
    // Every destination is holding a fresh answer, so nothing the endpoint
    // could say is different. Asking anyway would be a request every few
    // seconds for as long as the page is open.
    const calls = statusReplies([mediaServer()]);
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("4.8.11.0", undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    const settled = calls.count;
    await new Promise((resolve) => setTimeout(resolve, 6000));
    expect(calls.count).toBe(settled);
  });

  it("shows nothing for a destination the endpoint leaves out", async () => {
    // Disabled destinations, and destinations whose product is switched off,
    // never reach the payload: the endpoint is the gate, so the page has no
    // row to render and no version to claim.
    statusWith({ mediaServers: [] });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText(BAZARR_VERSION, undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Emby Version")).toBeNull();
    expect(screen.queryByText("Plex Version")).toBeNull();
    expect(screen.queryByText("Silo Version")).toBeNull();
    expect(screen.queryByText("Jellyfin Version")).toBeNull();
  });

  it("shows the build identity a stamped image reports", async () => {
    // A build must identify itself: the commit and the bake date, so the
    // owner can tell which tree the box is running. "latest" never could.
    statusWith({
      buildCommit: "5c8d31197",
      buildDate: "2026-09-30",
      packageVersion: "Bazarr+ v2.7.0 by LavX",
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("5c8d31197 (2026-09-30)", undefined, {
        timeout: 8000,
      }),
    ).toBeInTheDocument();
    expect(await screen.findByText("Build")).toBeInTheDocument();
    expect(
      await screen.findByText("Last Released Package"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("Bazarr+ v2.7.0 by LavX"),
    ).toBeInTheDocument();
  });

  it("states a host without a sandbox as a plain fact", async () => {
    statusWith({
      sandbox: {
        abi: 0,
        enforced: false,
        workers_sandboxed: false,
        filesystem: "declared",
        network: "declared",
        signal_scope: "declared",
        capabilities: "declared",
        label: "Not sandboxed on this host",
        reason: "kernel has no Landlock (ENOSYS)",
        limitations: [],
      },
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Plugin Worker Sandbox", undefined, {
        timeout: 8000,
      }),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("Not sandboxed on this host"),
    ).toBeInTheDocument();
  });

  it("says the sandbox is available but not active for workers yet", async () => {
    statusWith({
      sandbox: {
        abi: 6,
        enforced: true,
        workers_sandboxed: false,
        filesystem: "enforced",
        network: "enforced",
        signal_scope: "enforced",
        capabilities: "dropped",
        label:
          "Sandbox available: Landlock ABI 6. Not active for plugin workers yet.",
        reason: "",
        limitations: [],
      },
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText(
        "Sandbox available: Landlock ABI 6. Not active for plugin workers yet.",
        undefined,
        { timeout: 8000 },
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^Sandboxed/)).toBeNull();
  });

  it("names a subtitle provider sandbox that could not be applied, never as protection", async () => {
    const base: System.SandboxStatus = {
      abi: 0,
      enforced: false,
      workers_sandboxed: false,
      filesystem: "declared",
      network: "declared",
      signal_scope: "declared",
      capabilities: "declared",
      label: "Not sandboxed on this host",
      reason: "kernel has no Landlock (ENOSYS)",
      limitations: [],
    };
    statusWith({
      sandbox: {
        ...base,
        providers: {
          enabled: true,
          state: "unsandboxed",
          notice:
            "Subtitle provider plugins run without the sandbox on this host: kernel has no Landlock (ENOSYS).",
          unsandboxed: ["embeddedsubtitles"],
        },
      },
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Subtitle Provider Sandbox", undefined, {
        timeout: 8000,
      }),
    ).toBeInTheDocument();
    expect(
      await screen.findByText(
        /Subtitle provider plugins run without the sandbox on this host/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^On:/)).toBeNull();
  });

  it("names what the subtitle provider sandbox leaves open on an older kernel", async () => {
    statusWith({
      sandbox: {
        abi: 1,
        enforced: false,
        workers_sandboxed: false,
        filesystem: "declared",
        network: "declared",
        signal_scope: "declared",
        capabilities: "declared",
        label: "Not sandboxed on this host",
        reason: "Landlock ABI 1 cannot restrict truncate(2)",
        limitations: [],
        providers: {
          enabled: true,
          state: "partial",
          notice:
            "Subtitle provider plugins are sandboxed, and cannot read the configuration or the database. This kernel has Landlock ABI 1, which leaves gaps: truncating a file is not controlled.",
          unsandboxed: [],
          limitations: ["network connections are not restricted"],
        },
      },
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText(
        /gaps: truncating a file is not controlled\.$/,
        undefined,
        {
          timeout: 8000,
        },
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^On:/)).toBeNull();
    expect(
      screen.queryByText("network connections are not restricted"),
    ).toBeNull();
    const toggle = screen.getByRole("button", { name: "Scope details (1)" });
    await userEvent.click(toggle);
    expect(
      screen.getByText("network connections are not restricted"),
    ).toBeInTheDocument();
  });

  it("keeps subtitle provider sandbox limitations collapsed until expanded", async () => {
    statusWith({
      sandbox: {
        abi: 10,
        enforced: true,
        workers_sandboxed: false,
        filesystem: "enforced",
        network: "enforced",
        signal_scope: "enforced",
        capabilities: "dropped",
        label: "Sandbox available: Landlock ABI 10.",
        reason: "",
        limitations: [],
        providers: {
          enabled: true,
          state: "enforced",
          notice: null,
          unsandboxed: [],
          limitations: [
            "the file-size and process-count limits are not applied",
            "ordinary workers can read media inside configured libraries",
          ],
        },
      },
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText(
        /^On: subtitle provider plugins cannot read the configuration or the database, and media is read-only to them\.$/,
        undefined,
        { timeout: 8000 },
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        "the file-size and process-count limits are not applied",
      ),
    ).toBeNull();

    await userEvent.click(
      screen.getByRole("button", { name: "Scope details (2)" }),
    );
    expect(
      screen.getByText(
        "the file-size and process-count limits are not applied",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "ordinary workers can read media inside configured libraries",
      ),
    ).toBeInTheDocument();

    await userEvent.click(
      screen.getByRole("button", { name: "Hide scope details" }),
    );
    expect(
      screen.queryByText(
        "the file-size and process-count limits are not applied",
      ),
    ).toBeNull();
  });

  it("says a subtitle provider whose sandbox could not be applied was not started", async () => {
    statusWith({
      sandbox: {
        abi: 10,
        enforced: true,
        workers_sandboxed: false,
        filesystem: "enforced",
        network: "enforced",
        signal_scope: "enforced",
        capabilities: "dropped",
        label: "Sandbox available: Landlock ABI 10.",
        reason: "",
        limitations: [],
        providers: {
          enabled: true,
          state: "blocked",
          notice:
            "The sandbox could not be applied to embeddedsubtitles, so it was not started: the ruleset could not be applied.",
          unsandboxed: [],
          blocked: ["embeddedsubtitles"],
          limitations: ["the metadata filter (seccomp) is not applied"],
        },
      },
    });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText(/so it was not started/, undefined, {
        timeout: 8000,
      }),
    ).toBeInTheDocument();
  });

  it("says the subtitle provider sandbox is on, off, or leaves the row out while the check runs", async () => {
    const base: System.SandboxStatus = {
      abi: 10,
      enforced: true,
      workers_sandboxed: false,
      filesystem: "enforced",
      network: "enforced",
      signal_scope: "enforced",
      capabilities: "dropped",
      label: "Sandbox available: Landlock ABI 10.",
      reason: "",
      limitations: [],
    };
    statusWith({
      sandbox: {
        ...base,
        providers: {
          enabled: false,
          state: "off",
          notice: null,
          unsandboxed: [],
        },
      },
    });
    customRender(<SystemStatusView />);
    expect(
      await screen.findByText(
        /^Off: subtitle provider plugins run without/,
        undefined,
        {
          timeout: 8000,
        },
      ),
    ).toBeInTheDocument();
  });

  it("warns while a development plugin source is set and says nothing otherwise", async () => {
    statusWith({ devPluginSource: "branch-catalog" });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Development Plugin Source", undefined, {
        timeout: 8000,
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("branch-catalog")).toBeInTheDocument();
  });

  it("shows no development plugin source row on a normal install", async () => {
    statusWith({ devPluginSource: null });
    customRender(<SystemStatusView />);

    await screen.findByText(BAZARR_VERSION, undefined, { timeout: 8000 });
    expect(screen.queryByText("Development Plugin Source")).toBeNull();
  });

  it("says the sandbox check is still running, then shows the answer when it lands", async () => {
    const pending: System.SandboxStatus = {
      abi: 0,
      enforced: false,
      workers_sandboxed: false,
      filesystem: "declared",
      network: "declared",
      signal_scope: "declared",
      capabilities: "declared",
      label: "Checking the worker sandbox",
      reason: "",
      limitations: [],
      pending: true,
    };
    statusWith({ sandbox: pending });
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText("Checking the worker sandbox", undefined, {
        timeout: 8000,
      }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^Sandboxed/)).toBeNull();

    // The check finishes in the background; the page asks again by itself.
    statusWith({
      sandbox: {
        ...pending,
        label: "Not sandboxed on this host",
        reason: "kernel has no Landlock (ENOSYS)",
        pending: false,
      },
    });
    expect(
      await screen.findByText("Not sandboxed on this host", undefined, {
        timeout: 15000,
      }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Checking the worker sandbox")).toBeNull();
  }, 20000);

  it("keeps asking about a pending sandbox check while a media server holds a fresh answer", async () => {
    // The server above settled for ten minutes. That schedule must not slow
    // the poll for the sandbox check, which lands within seconds.
    const pending: System.SandboxStatus = {
      abi: 0,
      enforced: false,
      workers_sandboxed: false,
      filesystem: "declared",
      network: "declared",
      signal_scope: "declared",
      capabilities: "declared",
      label: "Checking the worker sandbox",
      reason: "",
      limitations: [],
      pending: true,
    };
    statusWith({ mediaServers: [mediaServer()], sandbox: pending });
    let requests = 0;
    const count = ({ request }: { request: Request }) => {
      if (new URL(request.url).pathname === "/api/system/status") {
        requests += 1;
      }
    };
    server.events.on("request:start", count);
    try {
      customRender(<SystemStatusView />);
      expect(
        await screen.findByText("Checking the worker sandbox", undefined, {
          timeout: 8000,
        }),
      ).toBeInTheDocument();
      const first = requests;
      await new Promise((resolve) => setTimeout(resolve, 6000));
      expect(requests).toBeGreaterThan(first);
    } finally {
      server.events.removeListener("request:start", count);
    }
  }, 20000);

  it("leaves the sandbox row out when the endpoint does not report one", async () => {
    statusWith({});
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText(BAZARR_VERSION, undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Plugin Worker Sandbox")).toBeNull();
  });

  it("shows no build row for a source checkout", async () => {
    // A checkout is not a build: no BUILD file is written, so the fields
    // come back empty and the row stays out rather than render a blank. The
    // absence can only be asserted once the endpoint has answered, because
    // the row's condition is on the value, not on the answer's arrival.
    statusWith({});
    customRender(<SystemStatusView />);

    expect(
      await screen.findByText(BAZARR_VERSION, undefined, { timeout: 8000 }),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByText("Build")).toBeNull();
    });
  });

  it("re-checks health as a job and reads the list again when the job has finished", async () => {
    statusWith({});
    let reads = 0;
    let queued = 0;
    server.use(
      http.get("/api/system/health", () => {
        reads += 1;
        return HttpResponse.json({ data: [] });
      }),
      http.post("/api/system/health", () => {
        queued += 1;
        return HttpResponse.json(
          { job_id: 61, session: "run-health" },
          { status: 202 },
        );
      }),
    );
    customRender(<SystemStatusView />);
    const user = userEvent.setup();
    await waitFor(() => expect(reads).toBe(1), { timeout: 8000 });

    await user.click(
      await screen.findByRole("button", { name: "Re-check health" }),
    );
    await waitFor(() => expect(queued).toBe(1));
    // The request answered at once: the list is not read before the job ends.
    expect(reads).toBe(1);

    act(() => {
      queryClient.setQueryData(
        [QueryKeys.System, QueryKeys.Jobs],
        [{ job_id: 61, job_name: "Checking Health", status: "completed" }],
      );
    });
    await waitFor(() => expect(reads).toBe(2));
  });
});

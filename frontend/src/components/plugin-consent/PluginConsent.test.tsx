/* eslint-disable camelcase -- transport names. */
import { FunctionComponent, useState } from "react";
import { fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { readFileSync } from "node:fs";
import { beforeEach, describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import { customRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import {
  installedTranslator,
  installSummary,
  plainSummary,
  quietDelta,
  updateDelta,
} from "./fixtures";
import type { PluginCostCaps } from "./InstallSummary";
import PluginConsent, { PluginConsentTarget } from "./PluginConsent";
import { installedFacts } from "./UpdateDelta";
import { usePluginConsentFlow } from "./usePluginConsentFlow";

let calls: Array<{ method: string; path: string; body: unknown }>;

const record = (method: string, path: string, body: unknown = null) => {
  calls.push({ method, path, body });
};

const installTarget: PluginConsentTarget = {
  action: "install",
  pluginId: "ai_translator",
  name: "AI Subtitle Translator",
  source: "official",
  version: "2.0.0",
};

const updateTarget: PluginConsentTarget = {
  action: "update",
  pluginId: "ai_translator",
  name: "AI Subtitle Translator",
};

/** The dialog on its own, opened by one button and nothing else around it. */
const Alone: FunctionComponent<{
  target: PluginConsentTarget;
  costCaps?: PluginCostCaps;
  onDone?: (target: PluginConsentTarget) => void;
}> = ({ target, costCaps, onDone }) => {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Ask
      </button>
      <PluginConsent
        target={open ? target : null}
        costCaps={costCaps}
        onClose={() => setOpen(false)}
        onDone={onDone}
      />
    </>
  );
};

/** The server's record of a job that ended badly, as the jobs cache holds it. */
const failJob = (jobId: number, message: string) =>
  queryClient.setQueryData(
    [QueryKeys.System, QueryKeys.Jobs],
    [
      {
        job_id: jobId,
        job_name: "Plugin",
        status: "failed",
        error: { reason: "failed", message },
      },
    ],
  );

beforeEach(() => {
  queryClient.clear();
  calls = [];
  server.use(
    http.get("/api/system/settings", () => HttpResponse.json({ general: {} })),
    http.get("/api/plugins/catalog/consent", ({ request }) => {
      record(
        "get",
        "install-consent",
        Object.fromEntries(new URL(request.url).searchParams),
      );
      return HttpResponse.json(installSummary);
    }),
    http.post("/api/plugins/installations", async ({ request }) => {
      record("post", "install", await request.json());
      return HttpResponse.json({ job_id: null }, { status: 202 });
    }),
    http.get("/api/plugins/updates/consent", () => {
      record("get", "update-consent");
      return HttpResponse.json(updateDelta);
    }),
    http.get("/api/plugins/installations/:id", () =>
      HttpResponse.json(installedTranslator),
    ),
    http.post("/api/plugins/updates/apply", async ({ request }) => {
      record("post", "apply", await request.json());
      return HttpResponse.json({ job_id: null }, { status: 202 });
    }),
  );
});

/** The list item inside a scope that holds the given text. */
const rowWith = (scope: HTMLElement, text: string) => {
  const found = within(scope)
    .getAllByRole("listitem")
    .find((item) => within(item).queryByText(text));
  if (!found) {
    throw new Error(`no row with ${text}`);
  }
  return found;
};

const open = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(screen.getByRole("button", { name: "Ask" }));
  const dialog = await screen.findByRole("dialog", {
    name: /AI Subtitle Translator\?/,
  });
  // The dialog fades in: what is asserted about its contents waits until it can be seen.
  await waitFor(() => expect(dialog).toBeVisible());
  return dialog;
};

describe("the install dialog, mounted alone", () => {
  it("shows every row of the closure the server describes", async () => {
    const user = userEvent.setup();
    customRender(
      <Alone
        target={installTarget}
        costCaps={{ jobCap: 2.5, monthCap: null }}
      />,
    );
    const dialog = await open(user);
    const group = (name: string) =>
      within(dialog).findByRole("group", { name });

    // Where it comes from, in Bazarr+'s own words for the source.
    const source = await group("Where it comes from");
    expect(within(source).getByText("Official catalog")).toBeVisible();
    expect(within(source).getByText(/which Bazarr\+ trusts/)).toBeVisible();

    expect(
      within(await group("Download size")).getByText("3.1 MB"),
    ).toBeVisible();

    // Permissions, each marked in words.
    const may = await group("What it may do");
    expect(within(may).getByText("Network access")).toBeVisible();
    expect(
      within(rowWith(may, "Network access")).getByText("Enforced"),
    ).toBeVisible();
    expect(
      within(rowWith(may, "Keep its own data folder")).getByText(
        "Declared only",
      ),
    ).toBeVisible();
    expect(
      within(may).getByText(/Declared only means the plugin says/),
    ).toBeVisible();

    // What leaves the machine: each origin.
    const leaves = await group("What leaves this machine");
    expect(within(leaves).getByText("https://openrouter.ai:443")).toBeVisible();
    expect(
      within(leaves).getByText("https://api.example.org:443"),
    ).toBeVisible();

    // A container image and Docker access, with the warning.
    const programs = await group("Programs and containers");
    expect(within(programs).getByText(/Runs a container image/)).toBeVisible();
    expect(within(programs).getByText(/root-equivalent/)).toBeVisible();

    // The closure member, with its own source and permissions.
    const also = await group("Also installed with it");
    expect(within(also).getByText(/Opencode back end 0.4.1/)).toBeVisible();
    expect(within(also).getByText("Some community source")).toBeVisible();
    expect(
      within(also).getByText(/Review it before you install/),
    ).toBeVisible();
    expect(within(also).getByText("Run programs it ships")).toBeVisible();

    expect(
      within(await group("Already installed")).getByText("host_cache"),
    ).toBeVisible();
    expect(
      within(
        await group("Needs something this install does not supply"),
      ).getByText("flaresolverr.v1"),
    ).toBeVisible();
    expect(
      within(await group("Memory")).getByText(/up to 1.5 GB/),
    ).toBeVisible();
    expect(
      within(await group("Spending")).getByText(
        "Cost caps right now: $2.50 per job, no cap set per month.",
      ),
    ).toBeVisible();
    expect(
      within(await group("Removing it")).getByText(/remove it at any time/),
    ).toBeVisible();
  });

  it("asks for the closure of the entry it was given and sends nothing before the person agrees", async () => {
    const user = userEvent.setup();
    customRender(<Alone target={installTarget} />);
    const dialog = await open(user);
    await within(dialog).findByRole("group", { name: "What it may do" });
    expect(calls).toEqual([
      {
        method: "get",
        path: "install-consent",
        body: { source: "official", id: "ai_translator", version: "2.0.0" },
      },
    ]);
    // Cancelling is leaving: no install request ever went out.
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(calls.map((call) => call.path)).toEqual(["install-consent"]);
  });

  it("sends the digest of the set it showed with the install", async () => {
    const user = userEvent.setup();
    let done: PluginConsentTarget | null = null;
    customRender(
      <Alone target={installTarget} onDone={(item) => (done = item)} />,
    );
    const dialog = await open(user);
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    await user.click(install);
    await waitFor(() =>
      expect(calls.map((call) => call.path)).toEqual([
        "install-consent",
        "install",
      ]),
    );
    expect(calls[1].body).toEqual({
      source: "official",
      id: "ai_translator",
      version: "2.0.0",
      consent: "sha256:aaaa",
    });
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(done).toEqual(installTarget);
  });

  it("shows a refusal in the server's words, and asks for the set again when it changed", async () => {
    let summary = installSummary;
    server.use(
      http.get("/api/plugins/catalog/consent", () => {
        record("get", "install-consent");
        return HttpResponse.json(summary);
      }),
      http.post("/api/plugins/installations", async ({ request }) => {
        const body = (await request.json()) as { consent: string };
        record("post", "install", body);
        if (body.consent === "sha256:aaaa") {
          // The catalog moved on between the dialog and the install.
          summary = { ...installSummary, digest: "sha256:bbbb" };
          return HttpResponse.json(
            "What this install would add has changed since it was shown to you. Review it again before you agree.",
            { status: 409 },
          );
        }
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );
    const user = userEvent.setup();
    customRender(<Alone target={installTarget} />);
    const dialog = await open(user);
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    await user.click(install);
    expect(
      await within(dialog).findByText(/has changed since it was shown to you/),
    ).toBeVisible();
    // The dialog is still up, with the new set read, and nothing was installed.
    await waitFor(() =>
      expect(
        calls.filter((call) => call.path === "install-consent"),
      ).toHaveLength(2),
    );
    await waitFor(() =>
      expect(
        within(dialog).getByRole("button", { name: "Install" }),
      ).toBeEnabled(),
    );
    expect(calls.filter((call) => call.path === "install")).toHaveLength(1);
    // Agreeing again sends the new digest.
    await user.click(within(dialog).getByRole("button", { name: "Install" }));
    await waitFor(() =>
      expect(calls.filter((call) => call.path === "install")).toHaveLength(2),
    );
    expect((calls.at(-1)?.body as { consent: string }).consent).toBe(
      "sha256:bbbb",
    );
  });

  it("shows another refusal as the server worded it and stays open", async () => {
    server.use(
      http.post("/api/plugins/installations", () =>
        HttpResponse.json("Install the AI Subtitle Translator first.", {
          status: 400,
        }),
      ),
    );
    const user = userEvent.setup();
    customRender(<Alone target={installTarget} />);
    const dialog = await open(user);
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    await user.click(install);
    expect(
      await within(dialog).findByText(
        "Install the AI Subtitle Translator first.",
      ),
    ).toBeVisible();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("says what it could not load, and offers to try again", async () => {
    let attempts = 0;
    server.use(
      http.get("/api/plugins/catalog/consent", () => {
        attempts += 1;
        return attempts === 1
          ? HttpResponse.json("The closure does not resolve on this host.", {
              status: 400,
            })
          : HttpResponse.json(plainSummary);
      }),
    );
    const user = userEvent.setup();
    customRender(<Alone target={installTarget} />);
    const dialog = await open(user);
    // The dialog may still be fading in when the answer arrives.
    const refusal = await within(dialog).findByText(
      "The closure does not resolve on this host.",
    );
    await waitFor(() => expect(refusal).toBeVisible());
    // Nothing can be agreed to that was not shown.
    expect(
      within(dialog).queryByRole("button", { name: "Install" }),
    ).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Try again" }));
    expect(
      await within(dialog).findByText("Nothing is sent from this machine."),
    ).toBeVisible();
    expect(
      within(dialog).getByRole("button", { name: "Install" }),
    ).toBeEnabled();
  });
});

describe("focus and keys", () => {
  it("starts on the heading, goes through the buttons in order, and returns to the button that opened it", async () => {
    const user = userEvent.setup();
    customRender(<Alone target={installTarget} />);
    const trigger = screen.getByRole("button", { name: "Ask" });
    const dialog = await open(user);
    const heading = within(dialog).getByText("Install AI Subtitle Translator?");
    await waitFor(() => expect(heading).toHaveFocus());
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    // Heading, then the close button, then Cancel, then Install: the one that agrees comes last.
    await user.tab();
    expect(within(dialog).getByRole("button", { name: "Close" })).toHaveFocus();
    await user.tab();
    expect(
      within(dialog).getByRole("button", { name: "Cancel" }),
    ).toHaveFocus();
    await user.tab();
    expect(install).toHaveFocus();
    // Tab stays inside the dialog.
    await user.tab();
    // eslint-disable-next-line testing-library/no-node-access -- asking where focus is.
    const focused = document.activeElement as HTMLElement;
    expect(dialog).toContainElement(focused);
    await user.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(calls.map((call) => call.path)).not.toContain("install");
  });

  it("agrees from the keyboard on the Install button", async () => {
    const user = userEvent.setup();
    customRender(<Alone target={installTarget} />);
    const dialog = await open(user);
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    install.focus();
    await user.keyboard("{Enter}");
    await waitFor(() =>
      expect(calls.map((call) => call.path)).toContain("install"),
    );
  });
});

describe("the update dialog", () => {
  it("shows the old release and the new one side by side, and sends the delta's digest", async () => {
    const user = userEvent.setup();
    customRender(<Alone target={updateTarget} />);
    const dialog = await open(user);
    const table = await within(dialog).findByRole("group", {
      name: "What changes",
    });
    expect(within(table).getByText("Installed now")).toBeVisible();
    expect(within(table).getByText("This update adds")).toBeVisible();
    expect(within(table).getByText("1.0.0")).toBeVisible();
    expect(within(table).getByText("1.1.0")).toBeVisible();
    // What it had stays in the first column; the second lists only what the update adds.
    expect(within(table).getByText("https://openrouter.ai:443")).toBeVisible();
    expect(within(table).getByText("https://api.deepl.com:443")).toBeVisible();
    expect(within(table).getByText("Network access")).toBeVisible();
    expect(within(table).getByText("Read your media folders")).toBeVisible();
    expect(within(table).getAllByText("Nothing new")).toHaveLength(1);
    await user.click(within(dialog).getByRole("button", { name: "Update" }));
    await waitFor(() =>
      expect(calls.map((call) => call.path)).toContain("apply"),
    );
    expect(calls.find((call) => call.path === "apply")?.body).toEqual({
      id: "ai_translator",
      consent: "sha256:delta",
    });
  });

  it("shows newly added external requirements and omits the section when empty", async () => {
    const user = userEvent.setup();
    const { unmount } = customRender(<Alone target={updateTarget} />);
    const plainDialog = await open(user);
    await within(plainDialog).findByRole("group", { name: "What changes" });
    expect(
      within(plainDialog).queryByRole("group", {
        name: "New host and external requirements",
      }),
    ).not.toBeInTheDocument();
    unmount();

    queryClient.clear();
    server.use(
      http.get("/api/plugins/updates/consent", () =>
        HttpResponse.json({
          ...quietDelta,
          needs_consent: true,
          added: {
            ...quietDelta.added,
            external_requirements: ["host.events.v1", "host.media.v1"],
          },
          digest: "sha256:reqs",
        }),
      ),
    );
    customRender(<Alone target={updateTarget} />);
    const dialog = await open(user);
    const reqs = await within(dialog).findByRole("group", {
      name: "New host and external requirements",
    });
    expect(within(reqs).getByText("host.events.v1")).toBeVisible();
    expect(within(reqs).getByText("host.media.v1")).toBeVisible();
    await user.click(within(dialog).getByRole("button", { name: "Update" }));
    await waitFor(() =>
      expect(calls.find((call) => call.path === "apply")?.body).toEqual({
        id: "ai_translator",
        consent: "sha256:reqs",
      }),
    );
  });

  it("shows newly added UI panels with readable labels and omits the section when empty", async () => {
    const user = userEvent.setup();
    const { unmount } = customRender(<Alone target={updateTarget} />);
    const plainDialog = await open(user);
    await within(plainDialog).findByRole("group", { name: "What changes" });
    expect(
      within(plainDialog).queryByRole("group", { name: "New UI panels" }),
    ).not.toBeInTheDocument();
    unmount();

    queryClient.clear();
    server.use(
      http.get("/api/plugins/updates/consent", () =>
        HttpResponse.json({
          ...quietDelta,
          needs_consent: true,
          added: {
            ...quietDelta.added,
            ui_panels: [
              "settings_panel",
              "media_panel",
              "media_panel:episode",
              "media_panel:sports_event",
              "page:overview",
              "dashboard_widget:queue",
              "toolbar_panel",
            ],
          },
          digest: "sha256:panels",
        }),
      ),
    );
    customRender(<Alone target={updateTarget} />);
    const dialog = await open(user);
    const panels = await within(dialog).findByRole("group", {
      name: "New UI panels",
    });
    expect(within(panels).getByText("Custom settings panel")).toBeVisible();
    expect(within(panels).getByText("Media detail panel")).toBeVisible();
    expect(within(panels).getByText("Episode detail panel")).toBeVisible();
    expect(within(panels).getByText("Sports event detail panel")).toBeVisible();
    expect(within(panels).getByText("Sidebar page (overview)")).toBeVisible();
    expect(within(panels).getByText("Dashboard widget (queue)")).toBeVisible();
    expect(within(panels).getByText("Toolbar panel")).toBeVisible();
    await user.click(within(dialog).getByRole("button", { name: "Update" }));
    await waitFor(() =>
      expect(calls.find((call) => call.path === "apply")?.body).toEqual({
        id: "ai_translator",
        consent: "sha256:panels",
      }),
    );
  });
});

describe("an update through the flow", () => {
  const Flow: FunctionComponent = () => {
    const { begin, dialog } = usePluginConsentFlow();
    return (
      <>
        <button type="button" onClick={() => void begin(updateTarget)}>
          Update it
        </button>
        {dialog}
      </>
    );
  };

  it("goes ahead on its own when the update adds nothing to consent to", async () => {
    server.use(
      http.get("/api/plugins/updates/consent", () => {
        record("get", "update-consent");
        return HttpResponse.json(quietDelta);
      }),
    );
    const user = userEvent.setup();
    customRender(<Flow />);
    await user.click(screen.getByRole("button", { name: "Update it" }));
    await waitFor(() =>
      expect(calls.map((call) => call.path)).toEqual([
        "update-consent",
        "apply",
      ]),
    );
    expect(calls[1].body).toEqual({
      id: "ai_translator",
      consent: "sha256:quiet",
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("opens the dialog, and sends nothing, when the update adds something", async () => {
    const user = userEvent.setup();
    customRender(<Flow />);
    await user.click(screen.getByRole("button", { name: "Update it" }));
    const dialog = await screen.findByRole("dialog", {
      name: /Update AI Subtitle Translator\?/,
    });
    await within(dialog).findByRole("group", { name: "What changes" });
    expect(calls.map((call) => call.path)).not.toContain("apply");
  });
});

describe("a refusal that comes from the job, not the request", () => {
  const stale =
    "This update needs your consent first: it contacts https://api.deepl.com:443.";

  it("reads an update's set again and sends the new digest on the next confirmation", async () => {
    let delta = updateDelta;
    let applies = 0;
    server.use(
      http.get("/api/plugins/updates/consent", () => {
        record("get", "update-consent");
        return HttpResponse.json(delta);
      }),
      http.post("/api/plugins/updates/apply", async ({ request }) => {
        const body = (await request.json()) as { consent: string };
        record("post", "apply", body);
        applies += 1;
        if (applies === 1) {
          // The catalog moved on while the dialog was open: accepted, then refused by the job.
          delta = { ...updateDelta, digest: "sha256:moved" };
          failJob(77, stale);
          return HttpResponse.json({ job_id: 77 }, { status: 202 });
        }
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );
    const user = userEvent.setup();
    customRender(<Alone target={updateTarget} />);
    const dialog = await open(user);
    const update = await within(dialog).findByRole("button", {
      name: "Update",
    });
    await waitFor(() => expect(update).toBeEnabled());
    await user.click(update);
    expect(await within(dialog).findByText(stale)).toBeVisible();
    // The set is read again, and the dialog stays up for the person to decide again.
    await waitFor(() =>
      expect(
        calls.filter((call) => call.path === "update-consent"),
      ).toHaveLength(2),
    );
    await waitFor(() =>
      expect(
        within(dialog).getByRole("button", { name: "Update" }),
      ).toBeEnabled(),
    );
    expect(calls.filter((call) => call.path === "apply")).toHaveLength(1);
    await user.click(within(dialog).getByRole("button", { name: "Update" }));
    await waitFor(() =>
      expect(calls.filter((call) => call.path === "apply")).toHaveLength(2),
    );
    expect(calls.filter((call) => call.path === "apply").at(-1)?.body).toEqual({
      id: "ai_translator",
      consent: "sha256:moved",
    });
  });

  it("shows an install job's own reason and reads the set again", async () => {
    server.use(
      http.post("/api/plugins/installations", async ({ request }) => {
        record("post", "install", await request.json());
        failJob(78, "Your proxy blocked the download.");
        return HttpResponse.json({ job_id: 78 }, { status: 202 });
      }),
    );
    const user = userEvent.setup();
    customRender(<Alone target={installTarget} />);
    const dialog = await open(user);
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    await user.click(install);
    expect(
      await within(dialog).findByText("Your proxy blocked the download."),
    ).toBeVisible();
    await waitFor(() =>
      expect(
        calls.filter((call) => call.path === "install-consent"),
      ).toHaveLength(2),
    );
  });
});

describe("what the dialog waits for and leaves out", () => {
  it("shows the spending line only for the plugin the caps are about", async () => {
    const user = userEvent.setup();
    customRender(
      <Alone
        target={installTarget}
        costCaps={{ jobCap: 1, monthCap: 5, pluginId: "google_translate" }}
      />,
    );
    const dialog = await open(user);
    await within(dialog).findByRole("group", { name: "What it may do" });
    expect(
      within(dialog).queryByRole("group", { name: "Spending" }),
    ).not.toBeInTheDocument();
  });

  it("does not say the installed release could not be read while it is still being read", async () => {
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => (release = resolve));
    server.use(
      http.get("/api/plugins/installations/:id", async () => {
        await held;
        return HttpResponse.json(installedTranslator);
      }),
    );
    const user = userEvent.setup();
    customRender(<Alone target={updateTarget} />);
    const dialog = await open(user);
    expect(await within(dialog).findByRole("status")).toBeVisible();
    // The delta has arrived, but the set is not on screen yet, so it cannot be agreed to.
    await waitFor(() =>
      expect(calls.map((call) => call.path)).toContain("update-consent"),
    );
    expect(
      within(dialog).getByRole("button", { name: "Update" }),
    ).toBeDisabled();
    expect(
      within(dialog).queryByRole("group", { name: "What changes" }),
    ).not.toBeInTheDocument();
    release();
    const table = await within(dialog).findByRole("group", {
      name: "What changes",
    });
    await waitFor(() =>
      expect(
        within(dialog).getByRole("button", { name: "Update" }),
      ).toBeEnabled(),
    );
    expect(
      within(table).queryByText(/could not be read/),
    ).not.toBeInTheDocument();
  });

  it("says so when the installed release cannot be read", async () => {
    server.use(
      http.get(
        "/api/plugins/installations/:id",
        () => new HttpResponse(null, { status: 500 }),
      ),
    );
    const user = userEvent.setup();
    customRender(<Alone target={updateTarget} />);
    const dialog = await open(user);
    expect(
      await within(dialog).findByText(/installed release could not be read/),
    ).toBeVisible();
  });
});

describe("a subtitle provider through the flow", () => {
  const Flow: FunctionComponent = () => {
    const { begin, dialog } = usePluginConsentFlow();
    return (
      <>
        <button
          type="button"
          onClick={() =>
            void begin({ ...installTarget, kind: "subtitle_provider" })
          }
        >
          Install it
        </button>
        {dialog}
      </>
    );
  };

  it("opens the dialog even when only providers are in the set, and installs on confirmation", async () => {
    server.use(
      http.get("/api/plugins/catalog/consent", () =>
        HttpResponse.json({
          ...plainSummary,
          members: plainSummary.members.map((member) => ({
            ...member,
            kind: "subtitle_provider",
          })),
        }),
      ),
    );
    const user = userEvent.setup();
    customRender(<Flow />);
    await user.click(screen.getByRole("button", { name: "Install it" }));
    const dialog = await screen.findByRole("dialog");
    expect(calls.map((call) => call.path)).not.toContain("install");
    const agree = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(agree).toBeEnabled());
    await user.click(agree);
    await waitFor(() =>
      expect(calls.map((call) => call.path)).toContain("install"),
    );
    expect(calls.at(-1)?.body).toEqual({
      source: "official",
      id: "ai_translator",
      version: "2.0.0",
      consent: "sha256:plain",
    });
  });

  it("opens the dialog when the set adds a plugin of another kind", async () => {
    const user = userEvent.setup();
    customRender(<Flow />);
    await user.click(screen.getByRole("button", { name: "Install it" }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(calls.map((call) => call.path)).not.toContain("install");
  });
});

describe("local package consent", () => {
  it("requests local package consent summary, shows unreviewed source copy, and submits with consent digest", async () => {
    const file = new File(["zip-bytes"], "custom-plugin.zip", {
      type: "application/zip",
    });
    const localSummary = {
      ...installSummary,
      plugin: {
        id: "custom_plugin",
        name: "Custom Plugin",
        version: "1.0.0",
        kind: "translator",
      },
      members: [
        {
          ...installSummary.members[0],
          id: "custom_plugin",
          name: "Custom Plugin",
          version: "1.0.0",
          source: {
            id: null,
            name: "Local package",
            official: false,
            trusted: false,
            local: true,
          },
        },
      ],
      digest: "sha256:local-digest",
    };
    server.use(
      http.post("/api/plugins/installations/local/consent", async () => {
        record("post", "local-consent");
        return HttpResponse.json(localSummary);
      }),
      http.post("/api/plugins/installations/local", async ({ request }) => {
        const body = await request.text();
        record("post", "local-install", {
          hasDigest: body.includes("sha256:local-digest"),
          hasFileField: body.includes('name="file"'),
        });
        return HttpResponse.json({ job_id: null }, { status: 202 });
      }),
    );

    const user = userEvent.setup();
    customRender(
      <Alone
        target={{
          action: "install_local",
          pluginId: "custom-plugin",
          name: "Custom Plugin",
          file,
        }}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Ask" }));
    const dialog = await screen.findByRole("dialog", {
      name: /Install Custom Plugin\?/,
    });
    await waitFor(() => expect(dialog).toBeVisible());
    expect(
      await within(dialog).findByText(
        "An uploaded local package. Its code has not been reviewed.",
      ),
    ).toBeVisible();
    const agree = within(dialog).getByRole("button", { name: "Install" });
    await waitFor(() => expect(agree).toBeEnabled());
    await user.click(agree);
    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "post",
        path: "local-install",
        body: { hasDigest: true, hasFileField: true },
      }),
    );
  });
});

describe("the narrow layout of the update table", () => {
  // jsdom does no layout, so this reads the stylesheet: at phone width the table has two columns and
  // the empty corner cell has to leave the grid, or every heading lands over the wrong column.
  it("hides the empty corner cell where the table drops to two columns", () => {
    const css = readFileSync(
      "src/components/plugin-consent/PluginConsent.module.scss",
      "utf8",
    );
    const narrow = css.slice(css.indexOf("@media (max-width: 36em)"));
    expect(narrow).toMatch(
      /grid-template-columns:\s*minmax\(0, 1fr\) minmax\(0, 1fr\)/,
    );
    expect(narrow).toMatch(/\.corner\s*\{[^}]*display:\s*none/);
  });
});

describe("running an install job in the background", () => {
  it("shows live job progress and lets the user close the dialog into Jobs", async () => {
    server.use(
      http.post("/api/plugins/installations", async ({ request }) => {
        record("post", "install", await request.json());
        return HttpResponse.json({ job_id: 505 }, { status: 202 });
      }),
      http.get("/api/system/jobs", () =>
        HttpResponse.json({
          data: [
            {
              job_id: 505,
              job_name: "Installing plugin AI Subtitle Translator",
              status: "running",
              is_progress: true,
              progress_value: 2,
              progress_max: 6,
              progress_message: "Downloading plugin bundle",
            },
          ],
        }),
      ),
    );

    const user = userEvent.setup();
    customRender(<Alone target={installTarget} />);
    const dialog = await open(user);
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    await user.click(install);

    expect(
      await within(dialog).findByText("Downloading plugin bundle"),
    ).toBeVisible();
    const backgroundBtn = within(dialog).getByRole("button", {
      name: "Run in background",
    });
    await user.click(backgroundBtn);

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("tracks plugin ids in backgroundIds from Run in background until the job settles", async () => {
    let jobStatus: "running" | "completed" = "running";
    server.use(
      http.post("/api/plugins/installations", async ({ request }) => {
        record("post", "install", await request.json());
        return HttpResponse.json({ job_id: 506 }, { status: 202 });
      }),
      http.get("/api/system/jobs", () =>
        HttpResponse.json({
          data: [
            {
              job_id: 506,
              job_name: "Installing plugin AI Subtitle Translator",
              status: jobStatus,
              is_progress: true,
              progress_value: jobStatus === "completed" ? 6 : 2,
              progress_max: 6,
              progress_message:
                jobStatus === "completed" ? "Installed" : "Installing",
            },
          ],
        }),
      ),
    );

    const FlowHost = () => {
      const flow = usePluginConsentFlow();
      return (
        <>
          <button type="button" onClick={() => void flow.begin(installTarget)}>
            Start
          </button>
          <span data-testid="bg-ids">{[...flow.backgroundIds].join(",")}</span>
          {flow.dialog}
        </>
      );
    };

    const user = userEvent.setup();
    customRender(<FlowHost />);
    await user.click(screen.getByRole("button", { name: "Start" }));
    const dialog = await screen.findByRole("dialog");
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    await user.click(install);

    const backgroundBtn = await within(dialog).findByRole("button", {
      name: "Run in background",
    });
    await user.click(backgroundBtn);

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId("bg-ids")).toHaveTextContent("ai_translator");

    jobStatus = "completed";
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [
        {
          job_id: 506,
          job_name: "Installing plugin AI Subtitle Translator",
          status: "completed",
          is_progress: true,
          progress_value: 6,
          progress_max: 6,
          progress_message: "Installed",
        },
      ],
    );
    await waitFor(() =>
      expect(screen.getByTestId("bg-ids")).toHaveTextContent(""),
    );
  });

  it("clears backgroundIds when a background job fails", async () => {
    let jobStatus: "running" | "failed" = "running";
    server.use(
      http.post("/api/plugins/installations", () =>
        HttpResponse.json({ job_id: 507 }, { status: 202 }),
      ),
      http.get("/api/system/jobs", () =>
        HttpResponse.json({
          data: [
            {
              job_id: 507,
              job_name: "Installing plugin AI Subtitle Translator",
              status: jobStatus,
              is_progress: true,
              progress_value: 1,
              progress_max: 6,
              progress_message: "Downloading",
              error:
                jobStatus === "failed"
                  ? { reason: "failed", message: "Download failed" }
                  : undefined,
            },
          ],
        }),
      ),
    );

    const FlowHost = () => {
      const flow = usePluginConsentFlow();
      return (
        <>
          <button type="button" onClick={() => void flow.begin(installTarget)}>
            Start
          </button>
          <span data-testid="bg-ids">{[...flow.backgroundIds].join(",")}</span>
          {flow.dialog}
        </>
      );
    };

    const user = userEvent.setup();
    customRender(<FlowHost />);
    await user.click(screen.getByRole("button", { name: "Start" }));
    const dialog = await screen.findByRole("dialog");
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    await user.click(install);

    await user.click(
      await within(dialog).findByRole("button", {
        name: "Run in background",
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("bg-ids")).toHaveTextContent("ai_translator"),
    );

    jobStatus = "failed";
    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [
        {
          job_id: 507,
          job_name: "Installing plugin AI Subtitle Translator",
          status: "failed",
          is_progress: true,
          progress_value: 1,
          progress_max: 6,
          progress_message: "Downloading",
          error: { reason: "failed", message: "Download failed" },
        },
      ],
    );
    await waitFor(() =>
      expect(screen.getByTestId("bg-ids")).toHaveTextContent(""),
    );
  });

  it("ignores rapid double-clicks on Run in background without leaking backgroundIds", async () => {
    server.use(
      http.post("/api/plugins/installations", () =>
        HttpResponse.json({ job_id: 508 }, { status: 202 }),
      ),
      http.get("/api/system/jobs", () =>
        HttpResponse.json({
          data: [
            {
              job_id: 508,
              job_name: "Installing plugin AI Subtitle Translator",
              status: "running",
              is_progress: true,
              progress_value: 2,
              progress_max: 6,
              progress_message: "Installing",
            },
          ],
        }),
      ),
    );

    const FlowHost = () => {
      const flow = usePluginConsentFlow();
      return (
        <>
          <button type="button" onClick={() => void flow.begin(installTarget)}>
            Start
          </button>
          <span data-testid="bg-ids">{[...flow.backgroundIds].join(",")}</span>
          {flow.dialog}
        </>
      );
    };

    const user = userEvent.setup();
    customRender(<FlowHost />);
    await user.click(screen.getByRole("button", { name: "Start" }));
    const dialog = await screen.findByRole("dialog");
    const install = await within(dialog).findByRole("button", {
      name: "Install",
    });
    await waitFor(() => expect(install).toBeEnabled());
    await user.click(install);

    const backgroundBtn = await within(dialog).findByRole("button", {
      name: "Run in background",
    });
    // Two synchronous clicks before React commits close must register only one run.
    fireEvent.click(backgroundBtn);
    fireEvent.click(backgroundBtn);

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId("bg-ids")).toHaveTextContent("ai_translator");

    queryClient.setQueryData(
      [QueryKeys.System, QueryKeys.Jobs],
      [
        {
          job_id: 508,
          job_name: "Installing plugin AI Subtitle Translator",
          status: "completed",
          is_progress: true,
          progress_value: 6,
          progress_max: 6,
          progress_message: "Installed",
        },
      ],
    );
    await waitFor(() =>
      expect(screen.getByTestId("bg-ids")).toHaveTextContent(""),
    );
  });
});

describe("installedFacts", () => {
  it("sorts deduplicated destinations alphabetically with localeCompare", () => {
    const facts = installedFacts({
      ...installedTranslator,
      manifest: {
        permissions: ["network"],
        endpoints: ["https://zeta.example:443", "https://alpha.example:443"],
        settings: {
          backend_types: {
            openai: {
              endpoints: [
                "https://beta.example:443",
                "https://alpha.example:443",
              ],
            },
          },
        },
      },
    });
    expect(facts?.destinations).toEqual([
      "https://alpha.example:443",
      "https://beta.example:443",
      "https://zeta.example:443",
    ]);
  });
});

describe("consent-load failure callback", () => {
  it("reports catalogConsent HTTP failure via onError when closed", async () => {
    server.use(
      http.get("/api/plugins/catalog/consent", () =>
        HttpResponse.json(
          { message: "Signed feed unavailable" },
          { status: 503 },
        ),
      ),
    );
    const onError = vi.fn();
    const onClose = vi.fn();
    const user = userEvent.setup();
    customRender(
      <PluginConsent
        target={installTarget}
        onClose={onClose}
        onError={onError}
      />,
    );

    const dialog = await screen.findByRole("dialog", {
      name: /Install AI Subtitle Translator\?/,
    });
    expect(
      await within(dialog).findByText("Signed feed unavailable"),
    ).toBeVisible();

    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(onError).toHaveBeenCalledWith(
      installTarget,
      "Signed feed unavailable",
    );
    expect(onClose).toHaveBeenCalled();
  });
});

/* eslint-disable camelcase -- API fixtures retain transport field names. */
import { cleanNotifications, showNotification } from "@mantine/notifications";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import queryClient from "@/apis/queries";
import { QueryKeys } from "@/apis/queries/keys";
import NotificationDrawer from "@/App/NotificationDrawer";
import { AllProviders } from "@/providers";
import { act, rawRender, screen, waitFor, within } from "@/tests";
import server from "@/tests/mocks/node";
import {
  claimJobCompletion,
  dismissJobOutcome,
  isJobCompletionClaimed,
  notifyJobOutcome,
  observeJobSession,
  registerJobAction,
  releaseJobClaim,
} from ".";

vi.mock("@mantine/notifications", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@mantine/notifications")>();
  return { ...actual, showNotification: vi.fn(actual.showNotification) };
});

let nextId = 5000;

function job(overrides: Partial<System.Jobs>): System.Jobs {
  return {
    job_id: ++nextId,
    job_name: `Example job ${nextId}`,
    status: "completed",
    last_run_time: new Date().toISOString(),
    is_progress: false,
    is_signalr: false,
    progress_value: 0,
    progress_max: 0,
    progress_message: "",
    error: null,
    action: null,
    retryable: false,
    retry_of: null,
    origin: "scheduled",
    stopped: false,
    ...overrides,
  };
}

function toast(name: string) {
  return screen
    .getAllByRole("alert")
    .find((alert) => within(alert).queryByText(name))!;
}

beforeEach(() => cleanNotifications());

describe("standard job outcome notification", () => {
  it("announces a failure once with its message, and a routine completion not at all", async () => {
    rawRender(<AllProviders>{null}</AllProviders>);
    const failed = job({
      status: "failed",
      error: { reason: "timeout", message: "The provider took too long." },
    });
    act(() => {
      notifyJobOutcome(failed);
      notifyJobOutcome(failed);
      notifyJobOutcome(job({ status: "completed" }));
    });
    expect(await screen.findByText(failed.job_name)).toBeInTheDocument();
    expect(screen.getAllByText(failed.job_name)).toHaveLength(1);
    expect(
      within(toast(failed.job_name)).getByText("The provider took too long."),
    ).toBeInTheDocument();
    // Not retryable, so no Retry is offered.
    expect(
      within(toast(failed.job_name)).queryByRole("button", { name: "Retry" }),
    ).toBeNull();
    expect(screen.queryByText(/Example job .* completed/)).toBeNull();
    expect(screen.getAllByRole("alert")).toHaveLength(1);
  });

  it("announces a job the user started themselves, once, with its message", async () => {
    rawRender(<AllProviders>{null}</AllProviders>);
    const done = job({ origin: "user", progress_message: "Ready" });
    act(() => {
      notifyJobOutcome(done);
      notifyJobOutcome(done);
    });
    expect(await screen.findByText(done.job_name)).toBeInTheDocument();
    expect(screen.getAllByText(done.job_name)).toHaveLength(1);
    expect(within(toast(done.job_name)).getByText("Ready")).toBeInTheDocument();
    expect(screen.getAllByRole("alert")).toHaveLength(1);
  });

  it("keeps quiet a completion with no known starter, one the scheduler ran, a job that ended at Stop, and one cancelled outright", () => {
    rawRender(<AllProviders>{null}</AllProviders>);
    act(() => {
      notifyJobOutcome(
        job({ origin: null, progress_message: "Somebody else" }),
      );
      notifyJobOutcome(
        job({ origin: "scheduled", progress_message: "Routine" }),
      );
      notifyJobOutcome(
        job({
          origin: "user",
          stopped: true,
          progress_message: "Cancelled by user",
        }),
      );
      notifyJobOutcome(
        job({
          status: "cancelled",
          origin: "user",
          progress_message: "Cancelled by user",
        }),
      );
    });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps quiet on completion while the onboarding wizard is open", () => {
    rawRender(<AllProviders>{null}</AllProviders>);
    document.documentElement.setAttribute("data-bz-setup", "");
    try {
      act(() => {
        notifyJobOutcome(
          job({ origin: "user", progress_message: "Recalculating missing" }),
        );
      });
      expect(screen.queryByRole("alert")).toBeNull();
    } finally {
      document.documentElement.removeAttribute("data-bz-setup");
    }
  });

  it("offers a completed job's action through the handler registered for its kind", async () => {
    const handler = vi.fn();
    const unregister = registerJobAction("example.view", handler);
    rawRender(<AllProviders>{null}</AllProviders>);
    const done = job({
      progress_message: "Ready",
      action: { kind: "example.view", label: "View", id: 7 },
    });
    act(() => notifyJobOutcome(done));
    const user = userEvent.setup();
    await screen.findByText(done.job_name);
    await user.click(
      within(toast(done.job_name)).getByRole("button", { name: "View" }),
    );
    expect(handler).toHaveBeenCalledWith(done.action, done);
    unregister();
    // An action nobody can run is not offered.
    const orphan = job({ action: { kind: "example.view", label: "View" } });
    act(() => notifyJobOutcome(orphan));
    expect(screen.queryByText(orphan.job_name)).toBeNull();
  });

  it("retries a retryable failure through the standard jobs API", async () => {
    const retried: string[] = [];
    server.use(
      http.post("/api/system/jobs", ({ request }) => {
        const params = new URL(request.url).searchParams;
        retried.push(`${params.get("id")}:${params.get("action")}`);
        return HttpResponse.json({ job_id: 1 });
      }),
    );
    rawRender(<AllProviders>{null}</AllProviders>);
    const failed = job({
      status: "failed",
      retryable: true,
      error: { reason: "provider_error", message: "Provider error." },
    });
    act(() => notifyJobOutcome(failed));
    const user = userEvent.setup();
    await screen.findByText(failed.job_name);
    await user.click(
      within(toast(failed.job_name)).getByRole("button", { name: "Retry" }),
    );
    await waitFor(() => expect(retried).toEqual([`${failed.job_id}:retry`]));
  });
});

it("shows a failed job's error and its Retry in the Jobs drawer", async () => {
  const failed = job({
    status: "failed",
    retryable: true,
    error: { reason: "invalid_subtitle", message: "Not a usable subtitle." },
  });
  server.use(
    http.get("/api/system/jobs", () => HttpResponse.json({ data: [failed] })),
  );
  queryClient.setQueryData([QueryKeys.System, QueryKeys.Jobs], [failed]);
  rawRender(
    <AllProviders>
      <NotificationDrawer opened onClose={() => undefined} />
    </AllProviders>,
  );
  const drawer = await screen.findByRole("dialog");
  expect(
    within(drawer).getByText("Not a usable subtitle."),
  ).toBeInTheDocument();
  expect(within(drawer).getByRole("button", { name: "Retry" })).toBeEnabled();
});

it("leaves a completion its feature handles unannounced, and keeps its action in the Jobs drawer", async () => {
  const handler = vi.fn();
  const handled = new Set<number>();
  const unregister = registerJobAction("example.save", handler, {
    handlesCompletion: (candidate) => handled.has(candidate.job_id),
  });
  const own = job({
    progress_message: "Ready to save",
    action: { kind: "example.save", label: "Save", ticket: 1 },
  });
  const earlier = job({
    progress_message: "Ready to save",
    action: { kind: "example.save", label: "Save", ticket: 2 },
  });
  handled.add(own.job_id);
  server.use(
    http.get("/api/system/jobs", () =>
      HttpResponse.json({ data: [own, earlier] }),
    ),
  );
  queryClient.setQueryData([QueryKeys.System, QueryKeys.Jobs], [own, earlier]);
  rawRender(
    <AllProviders>
      <NotificationDrawer opened onClose={() => undefined} />
    </AllProviders>,
  );
  act(() => {
    notifyJobOutcome(own);
    notifyJobOutcome(earlier);
  });
  // Only the job nobody is handling is announced with its action.
  await screen.findByText(earlier.job_name, { selector: "[role=alert] *" });
  expect(
    screen
      .getAllByRole("alert")
      .some((alert) => within(alert).queryByText(own.job_name)),
  ).toBe(false);
  const drawer = await screen.findByRole("dialog");
  const saves = within(drawer).getAllByRole("button", { name: "Save" });
  expect(saves).toHaveLength(2);
  const user = userEvent.setup();
  await user.click(saves[0]);
  await waitFor(() => expect(handler).toHaveBeenCalledTimes(1));
  unregister();
});

it("takes back a completion announced before its feature claimed the job", async () => {
  const unregister = registerJobAction("example.late", vi.fn());
  rawRender(<AllProviders>{null}</AllProviders>);
  const done = job({
    progress_message: "Ready",
    action: { kind: "example.late", label: "Open" },
  });
  act(() => notifyJobOutcome(done));
  await screen.findByText(done.job_name);
  act(() => dismissJobOutcome(done.job_id));
  await waitFor(() => expect(screen.queryByText(done.job_name)).toBeNull());
  // And it is not announced again.
  act(() => notifyJobOutcome(done));
  expect(screen.queryByText(done.job_name)).toBeNull();
  unregister();
});

it("claims a completion once, and keys the claim by backend session", () => {
  const id = ++nextId;
  expect(claimJobCompletion(id, "run-a")).toBe(true);
  expect(claimJobCompletion(id, "run-a")).toBe(false);
  // The same id in another backend run is another job.
  expect(isJobCompletionClaimed(id, "run-b")).toBe(false);
  expect(claimJobCompletion(id, "run-b")).toBe(true);
});

it("keeps a claim across a reconnect to the same backend and drops it on a restart", () => {
  const id = ++nextId;
  observeJobSession("run-1");
  expect(claimJobCompletion(id, "run-1")).toBe(true);
  // A transient reconnect reports the same session: nothing is forgotten.
  expect(observeJobSession("run-1")).toBe("same");
  expect(isJobCompletionClaimed(id, "run-1")).toBe(true);
  expect(claimJobCompletion(id, "run-1")).toBe(false);
  // A restart reports a new one. The old run's claims are gone, and its ids
  // are about to be reused by unrelated jobs.
  expect(observeJobSession("run-2")).toBe("changed");
  expect(isJobCompletionClaimed(id, "run-1")).toBe(false);
  expect(isJobCompletionClaimed(id, "run-2")).toBe(false);
  expect(claimJobCompletion(id, "run-2")).toBe(true);
});

it("adopts a claim made before the session was known into the first session", async () => {
  // The session is only unknown before the socket first answers, so this runs
  // on a fresh copy of the module.
  vi.resetModules();
  const fresh = await import(".");
  const id = ++nextId;
  expect(fresh.claimJobCompletion(id)).toBe(true);
  expect(fresh.observeJobSession("run-first")).toBe("first");
  expect(fresh.isJobCompletionClaimed(id, "run-first")).toBe(true);
  expect(fresh.isJobCompletionClaimed(id)).toBe(true);
});

it("keeps quiet a completion its feature claimed before the job finished", () => {
  rawRender(<AllProviders>{null}</AllProviders>);
  // The editor's sync drives its own outcome: it claims the queued job's
  // completion when it starts, so the user who pressed Sync hears about the
  // finish once, from the editor itself, not from the standard outcome too.
  const own = job({ progress_message: "Sync complete", origin: "user" });
  act(() => claimJobCompletion(own.job_id));
  act(() => notifyJobOutcome(own));
  expect(screen.queryByText(own.job_name)).toBeNull();
});

it("keeps quiet a claimed finish a socket reconnect interrupted, with no renewal needed", () => {
  rawRender(<AllProviders>{null}</AllProviders>);
  // A transient jobs-socket reconnect mid-sync reaches the same backend, so
  // the claim the sync panel made stays, and the finish landing right after
  // the reconnect is still owned by the panel.
  observeJobSession("run-claimed");
  const own = job({
    progress_message: "Sync complete",
    origin: "user",
    session: "run-claimed",
  });
  act(() => claimJobCompletion(own.job_id, "run-claimed"));
  expect(observeJobSession("run-claimed")).toBe("same");
  act(() => notifyJobOutcome(own));
  expect(screen.queryByText(own.job_name)).toBeNull();
});

it("does not mistake a new backend's job for the claimed one that shared its id", async () => {
  rawRender(<AllProviders>{null}</AllProviders>);
  // The backend restarted mid-sync and its id counter began again: the new
  // job that reuses the claimed id is announced like any other.
  observeJobSession("run-before");
  const id = ++nextId;
  act(() => claimJobCompletion(id, "run-before"));
  expect(observeJobSession("run-after")).toBe("changed");
  const unrelated = job({
    job_id: id,
    progress_message: "Done",
    origin: "user",
    session: "run-after",
  });
  act(() => notifyJobOutcome(unrelated));
  await screen.findByText(unrelated.job_name);
});

it("announces the late finish of a job its feature gave up following", async () => {
  rawRender(<AllProviders>{null}</AllProviders>);
  // An editor sync can outlast its panel's patience: once the poll gives up
  // and releases the claim, the job's late finish belongs to the standard
  // outcome again, so it is announced instead of lost in silence.
  const own = job({ progress_message: "Sync complete", origin: "user" });
  act(() => claimJobCompletion(own.job_id));
  act(() => releaseJobClaim(own.job_id));
  act(() => notifyJobOutcome(own));
  expect(await screen.findByText(own.job_name)).toBeInTheDocument();
});

it.each([
  ["warning", "yellow"],
  ["error", "red"],
  [null, "green"],
] as const)(
  "maps completed user job severity %s to notification color %s",
  (severity, expectedColor) => {
    vi.mocked(showNotification).mockClear();
    rawRender(<AllProviders>{null}</AllProviders>);
    const finished = job({
      origin: "user",
      progress_message: "Scan finished",
      severity,
    });
    act(() => notifyJobOutcome(finished));
    expect(showNotification).toHaveBeenCalledWith(
      expect.objectContaining({ color: expectedColor }),
    );
  },
);

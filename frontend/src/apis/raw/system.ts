import BaseApi from "./base";
import client from "./client";

export const sourceSearchRoute = {
  show: "series",
  movie: "movies",
  league: "sports",
} as const;

/**
 * Whether a 2xx body is the settings object at all.
 *
 * The client accepts any 2xx answer, and the settings query never goes stale
 * on its own. A body that is not the settings object (an HTML page from a
 * proxy or a redirect, an empty answer) would otherwise sit in the cache as if
 * it were one, with every section and computed field missing, until a reload.
 */
export function isSettingsBody(value: unknown): value is Settings {
  if (typeof value !== "object" || value === null || Array.isArray(value))
    return false;
  const general = (value as { general?: unknown }).general;
  return (
    typeof general === "object" && general !== null && !Array.isArray(general)
  );
}

class SystemApi extends BaseApi {
  constructor() {
    super("/system");
  }

  private async performAction(action: string) {
    await this.post("", undefined, { action });
  }

  async login(username: string, password: string) {
    await this.post(
      "/account",
      { username, password },
      { action: "login" },
      { signingIn: true },
    );
  }

  async logout() {
    await this.post(
      "/account",
      undefined,
      { action: "logout" },
      { signingOut: true },
    );
    // Recorded only once the server has accepted the logout. A refused logout
    // (basic auth answers 406) leaves the session as it was.
    client.markSignedOut();
  }

  // Verifies the password the way login does, for a short-lived confirmation
  // that gated actions (plugin installs, the post-processing command, the
  // login settings, a backup restore) require on top of being signed in.
  // A wrong password and the throttle are answered inside the prompt itself,
  // so the shared client is asked to stay quiet for them: one failure, one
  // message, not a toast on top of the modal's inline one.
  async confirmPassword(username: string, password: string) {
    await this.post("/account/confirm", { username, password }, undefined, {
      silentError: true,
    });
  }

  async shutdown() {
    return this.performAction("shutdown");
  }

  async restart() {
    return this.performAction("restart");
  }

  async settings() {
    const response = await this.get<unknown>("/settings");
    // Refused as an error, so readers get the retry path, not a settings
    // object with its sections missing.
    if (!isSettingsBody(response))
      throw new Error("The settings response could not be read.");
    return response;
  }

  async updateSettings(data: LooseObject) {
    // Convert cleared (null) values to the string "null" so the backend maps
    // them to None and disables the corresponding setting (auth.type, proxy.type,
    // anti_captcha_provider, subzero color). createFormdata() in base.ts skips
    // null, which would otherwise leave the old value untouched on save. We send
    // "null" (not "") because it is in the backend's empty_values and is coerced
    // to None, whereas "" is preserved as-is and rejected by the is_in validators
    // on those keys. This matches the pre-FormData-null-skip behavior. Leave
    // undefined and all other values (including arrays) as-is.
    const sanitized: LooseObject = {};
    for (const key in data) {
      const value = data[key];
      sanitized[key] = value === null ? "null" : value;
    }
    await this.post("/settings", sanitized);
  }

  async languages(history = false, includeSources = false) {
    const response = await this.get<Language.Server[]>("/languages", {
      history,
      sources: includeSources ? 1 : undefined,
    });
    return response;
  }

  async audioLanguages(includeSources = false) {
    const response = await this.get<{ code2: string; name: string }[]>(
      "/languages/audio",
      { sources: includeSources ? 1 : undefined },
    );
    return response;
  }

  async languagesProfileList() {
    const response = await this.get<Language.Profile[]>("/languages/profiles");
    return response;
  }

  async status() {
    const response = await this.get<DataWrapper<System.Status>>("/status");
    return response.data;
  }

  async backups() {
    const response = await this.get<DataWrapper<System.Backups[]>>("/backups");
    return response.data;
  }

  async createBackups() {
    await this.post("/backups");
  }

  async uploadBackups(file: File) {
    const form = new FormData();
    form.append("file", file, file.name);
    // postRaw with multipart/form-data so axios sends a real
    // multipart/form-data payload (with boundary) and Flask populates request.files.
    await this.postRaw("/backups/upload", form, undefined, {
      "Content-Type": "multipart/form-data",
    });
  }

  async restoreBackups(filename: string) {
    const response = await this.patch<{ restart: boolean; message: string }>(
      "/backups",
      { filename },
    );
    return response.data;
  }

  async deleteBackups(filename: string) {
    await this.delete("/backups", { filename });
  }

  async health() {
    const response = await this.get<DataWrapper<System.Health[]>>("/health");
    return response.data;
  }

  /** Queue the health re-check. Answers at once with the job doing it. */
  async recheckHealth() {
    const response = await this.post<{
      job_id: number | null;
      session?: string;
    }>("/health");
    return response.data;
  }

  // One page of the log, newest first, with the total that matches.
  async logs(query: System.LogQuery) {
    return this.get<System.LogPage>("/logs", {
      limit: query.limit,
      offset: query.offset,
      level: query.level,
      contains: query.contains || undefined,
      // eslint-disable-next-line camelcase -- the server's parameter name
      baseline_total: query.baselineTotal,
    });
  }

  async jobs(id?: number, status?: string) {
    const response = await this.get<DataWrapper<System.Jobs[]>>("/jobs", {
      id,
      status,
    });
    return response.data;
  }

  /**
   * What a job published for the caller that queued it, such as the rows of a
   * search. It is never part of the jobs list or its socket events.
   */
  async jobResult<T>(id: number, signal?: AbortSignal) {
    return this.get<System.JobResult<T>>("/jobs/result", { id }, signal);
  }

  async deleteJobs(id: number) {
    await this.delete("/jobs", { id });
  }

  async clearJobs(queueName: string) {
    await this.patch("/jobs", { queueName });
  }

  async actionOnJobs(id: number, action: string) {
    await this.post("/jobs", undefined, {
      id,
      action,
    });
  }

  /** Queue a failed, retryable job again; answers with the new job's id. */
  async retryJob(id: number) {
    const response = await this.post<{ job_id: number }>("/jobs", undefined, {
      id,
      action: "retry",
    });
    return response.data.job_id;
  }

  async releases() {
    const response = await this.get<DataWrapper<ReleaseInfo[]>>("/releases");
    return response.data;
  }

  async deleteLogs() {
    await this.delete("/logs");
  }

  async announcements() {
    const response =
      await this.get<DataWrapper<System.Announcements[]>>("/announcements");
    return response.data;
  }

  async addAnnouncementsDismiss(hash: string) {
    await this.post<DataWrapper<System.Announcements[]>>("/announcements", {
      hash,
    });
  }

  async confirmLegacyTranslatorStopped(notice: string) {
    await this.post<void>("/announcements/legacy-translator-stopped", {
      notice,
    });
  }

  async tasks() {
    const response = await this.get<DataWrapper<System.Task[]>>("/tasks");
    return response.data;
  }

  async runTask(taskid: string) {
    await this.post("/tasks", { taskid });
  }

  async testNotification(url: string) {
    await this.patch("/notifications", { url });
  }

  async testWebhook() {
    const response =
      await this.post<DataWrapper<{ success: boolean; message: string }>>(
        "/webhooks/test",
      );
    return response.data;
  }

  async testLapse(url: string, path: string) {
    const response = await this.post<
      DataWrapper<{ success: boolean; message: string }>
    >("/lapse/test", { url, path });
    return response.data.data;
  }

  async search(query: string, includeSources = false) {
    const response = await this.get<ItemSearchResult[]>("/searches", {
      query,
      sources: includeSources ? 1 : undefined,
    });
    return response;
  }
}

const systemApi = new SystemApi();
export default systemApi;

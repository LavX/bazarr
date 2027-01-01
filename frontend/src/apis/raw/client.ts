import { showNotification } from "@mantine/notifications";
import Axios, { AxiosError, AxiosInstance, CancelTokenSource } from "axios";
import type { SilentRequestConfig } from "@/apis/raw/base";
import { notification } from "@/modules/notification";
import { forgetPasswordConfirmation } from "@/modules/passwordConfirm";
import socketio from "@/modules/socketio";
import { Environment } from "@/utilities";
import { LOG } from "@/utilities/console";
import { emitPermissionDenied, setAuthenticated } from "@/utilities/event";
import { inlineErrorsRequested } from "./inlineWrites";

declare module "axios" {
  interface AxiosRequestConfig {
    // Set by withInlineErrors: the caller shows this request's failure itself.
    inlineErrors?: boolean;
    // Set by a sign-out request: its own answer never announces a sign-in.
    signingOut?: boolean;
    // Set by a login request: the one answer that may announce a sign-in while
    // the sign-out block is in place.
    signingIn?: boolean;
    // Set by unauthenticated public probes (e.g. passkey login options on /login):
    // a 200 answer from these never announces a sign-in or connects Socket.IO.
    publicProbe?: boolean;
    // Stamped on a login request when it is dispatched: the logout generation
    // it left under. Only a login whose generation is still current lifts the
    // sign-out block.
    signingInGeneration?: number;
  }
}

function GetErrorMessage(data: unknown, defaultMsg = "Unknown error"): string {
  if (typeof data === "string") {
    return data;
  } else if (typeof data === "object" && data !== null) {
    const obj = data as Record<string, unknown>;
    if (typeof obj.error === "string") return obj.error;
    if (typeof obj.message === "string") return obj.message;
  }
  return defaultMsg;
}

class BazarrClient {
  axios!: AxiosInstance;
  source!: CancelTokenSource;
  bIsAuthenticated: boolean;
  // Set by markSignedOut, lifted by a successful login.
  bSignInBlocked: boolean;
  // Counts accepted logouts. A login that was dispatched before one of them
  // belongs to the session that logout revoked.
  logoutGeneration: number;

  constructor() {
    this.bIsAuthenticated = false;
    this.bSignInBlocked = false;
    this.logoutGeneration = 0;
    const baseUrl = `${Environment.baseUrl}/api/`;

    this.initialize(baseUrl, Environment.apiKey);
    socketio.initialize();
  }

  initialize(url: string, apikey?: string) {
    LOG("info", "initializing BazarrClient with baseUrl", url);

    this.axios = Axios.create({
      baseURL: url,
    });

    this.axios.defaults.headers.post["Content-Type"] = "application/json";
    this.axios.defaults.headers.common["X-API-KEY"] = apikey ?? "AUTH_NEEDED";

    this.source = Axios.CancelToken.source();

    // Synchronous, so it runs inside the call that sends the request, which
    // is where withInlineErrors can see it. An asynchronous interceptor anywhere
    // in the chain would make every one of them run later.
    this.axios.interceptors.request.use(
      (config) => {
        config.cancelToken = this.source.token;
        if (config.signingIn === true) {
          config.signingInGeneration = this.logoutGeneration;
        }
        if (inlineErrorsRequested()) {
          config.inlineErrors = true;
        }
        return config;
      },
      undefined,
      { synchronous: true },
    );

    this.axios.interceptors.response.use(
      (resp) => {
        if (resp.status >= 200 && resp.status < 300) {
          // A login answer lifts the block first, so that it can announce. A
          // login that left before the latest accepted logout answers late
          // for a session that is already revoked, so it lifts nothing.
          if (
            resp.config?.signingIn === true &&
            resp.config.signingInGeneration === this.logoutGeneration
          ) {
            this.bSignInBlocked = false;
          }
          // Nothing announces a sign-in while the block is in place, and a
          // sign-out's own answer never does.
          if (
            !this.bIsAuthenticated &&
            !this.bSignInBlocked &&
            resp.config?.signingOut !== true &&
            resp.config?.publicProbe !== true
          ) {
            this.bIsAuthenticated = true;
            setAuthenticated(true);
          }
          return Promise.resolve(resp);
        } else {
          const error: BackendError = {
            code: resp.status,
            message: GetErrorMessage(resp.data),
          };
          this.handleError(error, resp.config?.inlineErrors === true);
          return Promise.reject(
            new AxiosError(
              error.message,
              undefined,
              resp.config,
              resp.request,
              resp,
            ),
          );
        }
      },
      (error: AxiosError) => {
        if (Axios.isCancel(error)) {
          return Promise.reject(error);
        }
        // A confirmation refusal voids the remembered window, so the next
        // gated action prompts again instead of believing it is confirmed
        // (after a restart, or when the server's window is shorter).
        if (
          error.response?.status === 403 &&
          (error.response?.data as { code?: string } | undefined)?.code ===
            "confirm_password"
        ) {
          forgetPasswordConfirmation();
        }
        // A blob response (file downloads) carries its error body as a Blob,
        // which cannot be read synchronously: give it a status-based message
        // (never the disconnect sentinel, which would suppress the 401
        // handling below) and let the caller surface the real reason.
        const data = error.response?.data;
        const isBlobBody = typeof Blob !== "undefined" && data instanceof Blob;
        const message = isBlobBody
          ? `Error ${error.response?.status ?? 500}`
          : GetErrorMessage(data, "You have disconnected from the server");

        const backendError: BackendError = {
          code: error.response?.status ?? 500,
          message,
        };

        error.message = backendError.message;
        const responseBody =
          !isBlobBody && typeof data === "object" && data !== null
            ? (data as {
                code?: unknown;
                reason?: unknown;
                permission?: unknown;
              })
            : undefined;
        // A request flagged silentError owns its own user-facing failure for
        // these two statuses (the password confirm modal answers 403 and 429
        // inline), so the shared handler stays quiet rather than toasting on
        // top of the modal's message. Any other status still toasts.
        const silentByRequest =
          (error.config as SilentRequestConfig | undefined)?.silentError ===
            true &&
          (backendError.code === 403 || backendError.code === 429);
        const isPermissionRefusal =
          backendError.code === 403 &&
          responseBody?.code !== "confirm_password" &&
          (responseBody?.reason === "forbidden" ||
            responseBody?.permission !== undefined);
        if (isPermissionRefusal && !silentByRequest) {
          emitPermissionDenied(
            typeof responseBody?.permission === "string"
              ? responseBody.permission
              : null,
            backendError.message,
          );
        }
        this.handleError(
          backendError,
          isBlobBody ||
            error.config?.inlineErrors === true ||
            silentByRequest ||
            isPermissionRefusal,
        );

        return Promise.reject(error);
      },
    );
  }

  // Called once the server has accepted a logout. Until a login dispatched
  // after it succeeds, no answer announces a sign-in, so requests already on
  // their way and the polls that keep running cannot undo the sign-out. A login
  // that was already on its way is one of them. The logout request's own answer
  // is excluded by signingOut, since it arrives before this call.
  markSignedOut() {
    this.logoutGeneration += 1;
    this.bSignInBlocked = true;
    this.bIsAuthenticated = false;
  }

  handleError(error: BackendError, silent = false) {
    const { code, message } = error;

    // Backend not ready yet: suppress everything, don't trigger auth changes
    if (
      code === 0 ||
      code === 502 ||
      code === 503 ||
      message === "You have disconnected from the server" ||
      message === "Network Error" ||
      message === "Backend is starting up"
    ) {
      LOG("warning", "Backend unreachable, suppressing error");
      return;
    }

    switch (code) {
      case 401:
        this.bIsAuthenticated = false;
        setAuthenticated(false);
        return;
      case 409:
      case 412:
        // Skip notification, let the caller handle via onError / .catch()
        return;
    }

    LOG("error", "A error has occurred", code);
    if (silent) {
      // The caller owns the user-facing message (e.g. blob downloads read
      // the error body asynchronously); avoid a duplicate generic toast.
      return;
    }
    showNotification(notification.error(`Error ${code}`, message));
  }

  setApiKey(apikey: string) {
    this.axios.defaults.headers.common["X-API-KEY"] = apikey;
    if (typeof window !== "undefined" && window.Bazarr) {
      window.Bazarr.apiKey = apikey;
    }
  }

  reconnectSocket() {
    socketio.reconnect();
  }
}

const client = new BazarrClient();
export default client;

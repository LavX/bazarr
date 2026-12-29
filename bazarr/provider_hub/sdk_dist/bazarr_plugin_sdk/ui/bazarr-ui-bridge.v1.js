"use strict";

/*
 * Bazarr+ Plugin UI Bridge (v1)
 *
 * Zero-dependency ES2020 browser helper for sandboxed plugin UI iframes
 * (sandbox="allow-scripts", no allow-same-origin). Exposes window.BazarrPluginUI.
 * Never reads browser storage or cookies and avoids inline scripts or eval.
 */
(function (global) {
  const PROTOCOL_VERSION = 1;
  const BRIDGE_VERSION = "0.3.0";
  const DEFAULT_INIT_TIMEOUT_MS = 15000;
  const DEFAULT_RPC_TIMEOUT_MS = 60000;
  const CSS_VAR_NAME_RE = /^--[a-zA-Z0-9_-]{1,64}$/;
  const MAX_CSS_VALUE_LEN = 256;

  // Pairs of [legacyShortVar, canonicalBzVar] matching the Bazarr+ host theme.
  const TOKEN_ALIASES = [
    ["--bg", "--bz-surface-base"],
    ["--surface", "--bz-surface-raised"],
    ["--card", "--bz-surface-card"],
    ["--card-hover", "--bz-surface-card-hover"],
    ["--text", "--bz-text-primary"],
    ["--text-secondary", "--bz-text-secondary"],
    ["--muted", "--bz-text-tertiary"],
    ["--accent", "--bz-action-bg"],
    ["--accent-hover", "--bz-action-hover"],
    ["--accent-fg", "--bz-action-fg"],
    ["--info", "--bz-stat-queued"],
    ["--success", "--bz-stat-completed"],
    ["--warning", "--bz-stat-processing"],
    ["--danger", "--bz-stat-failed"],
    ["--shadow", "--bz-shadow-float"],
  ];

  function isPlainObject(value) {
    return Boolean(value) && typeof value === "object" && !Array.isArray(value);
  }

  function isSafeCssValue(value) {
    if (typeof value !== "string" || !value.length || value.length > MAX_CSS_VALUE_LEN) {
      return false;
    }
    if (/[;{}\x00\r\n]/.test(value)) {
      return false;
    }
    const lower = value.toLowerCase();
    if (lower.includes("url(") || lower.includes("expression(") || lower.includes("@import")) {
      return false;
    }
    return true;
  }

  function normalizeTheme(raw) {
    const source = isPlainObject(raw) ? raw : {};
    const colorScheme = source.colorScheme === "light" ? "light" : "dark";
    const tokens = Object.create(null);
    const vars = Object.create(null);

    const ingest = (bag) => {
      if (!isPlainObject(bag)) return;
      for (const key of Object.keys(bag)) {
        const value = bag[key];
        if (!CSS_VAR_NAME_RE.test(key) || !isSafeCssValue(value)) {
          continue;
        }
        tokens[key] = value;
        vars[key] = value;
      }
    };

    ingest(source.vars);
    ingest(source.tokens);

    for (const [shortName, bzName] of TOKEN_ALIASES) {
      if (tokens[bzName] && !vars[shortName]) {
        vars[shortName] = tokens[bzName];
        tokens[shortName] = tokens[bzName];
      } else if (vars[shortName] && !tokens[bzName]) {
        tokens[bzName] = vars[shortName];
        vars[bzName] = vars[shortName];
      }
    }

    const plainTokens = Object.assign({}, tokens);
    const plainVars = Object.assign({}, vars);
    return { colorScheme, tokens: plainTokens, vars: plainVars };
  }

  function applyThemeToDocument(theme) {
    const doc = global.document;
    const root = doc && doc.documentElement;
    if (!root) return;
    root.setAttribute("data-color-scheme", theme.colorScheme);
    if (root.style) {
      try {
        root.style.colorScheme = theme.colorScheme;
      } catch (_err) {
        // Ignore read-only style stubs.
      }
      for (const key of Object.keys(theme.tokens)) {
        root.style.setProperty(key, theme.tokens[key]);
      }
    }
  }

  const VALID_PANEL_KINDS = new Set(["settings", "media", "page", "dashboard_widget"]);

  function normalizeInit(msg) {
    const pluginId = typeof msg.pluginId === "string" ? msg.pluginId : "";
    return {
      protocolVersion: typeof msg.protocolVersion === "number" ? msg.protocolVersion : PROTOCOL_VERSION,
      hostVersion: typeof msg.hostVersion === "string" ? msg.hostVersion : null,
      sdkVersion: typeof msg.sdkVersion === "string" ? msg.sdkVersion : null,
      pluginId,
      name: typeof msg.name === "string" && msg.name.trim() ? msg.name.trim() : pluginId,
      kind: typeof msg.kind === "string" ? msg.kind : "",
      version: typeof msg.version === "string" ? msg.version : "",
      enabled: Boolean(msg.enabled),
      available: Boolean(msg.available),
      configured: Boolean(msg.configured),
      reason: typeof msg.reason === "string" ? msg.reason : "",
      panelKind:
        typeof msg.panelKind === "string" && VALID_PANEL_KINDS.has(msg.panelKind)
          ? msg.panelKind
          : "settings",
      panelId: typeof msg.panelId === "string" && msg.panelId ? msg.panelId : null,
      target: isPlainObject(msg.target) ? Object.assign({}, msg.target) : null,
      theme: normalizeTheme(msg.theme),
      config: isPlainObject(msg.config) ? Object.assign({}, msg.config) : {},
      secretsConfigured: isPlainObject(msg.secretsConfigured)
        ? Object.assign({}, msg.secretsConfigured)
        : {},
      trusted: msg.trusted === true,
      schema: isPlainObject(msg.schema)
        ? msg.schema
        : isPlainObject(msg.settingsPage)
          ? msg.settingsPage
          : null,
    };
  }

  function makeRpcError(message, code, details) {
    const err = new Error(typeof message === "string" && message ? message : "Plugin RPC failed.");
    err.name = "BazarrPluginUIError";
    if (typeof code === "string" && code) {
      err.code = code;
    }
    if (details !== undefined) {
      err.details = details;
    }
    return err;
  }

  let activeConnectPromise = null;

  function connect(opts) {
    if (activeConnectPromise !== null) {
      return activeConnectPromise;
    }
    const options = isPlainObject(opts) ? opts : {};
    const targetOrigin = typeof options.targetOrigin === "string" && options.targetOrigin
      ? options.targetOrigin
      : "*";
    const autoApplyTheme = options.autoApplyTheme !== false;
    const initTimeoutMs =
      typeof options.timeoutMs === "number" && options.timeoutMs > 0
        ? options.timeoutMs
        : DEFAULT_INIT_TIMEOUT_MS;
    const rpcTimeoutMs =
      typeof options.rpcTimeoutMs === "number" && options.rpcTimeoutMs > 0
        ? options.rpcTimeoutMs
        : DEFAULT_RPC_TIMEOUT_MS;

    const parentWindow = global.parent;
    if (!parentWindow || typeof parentWindow.postMessage !== "function") {
      return Promise.reject(makeRpcError("No parent window is available for BazarrPluginUI.", "no_parent"));
    }

    let destroyed = false;
    let initialized = false;
    let hostPort = null;
    let seq = 0;
    let initTimer = null;
    const pending = new Map();
    const themeListeners = new Set();
    const updateListeners = new Set();
    let state = null;

    let resolveInit = null;
    let rejectInit = null;
    const readyPromise = new Promise((resolve, reject) => {
      resolveInit = resolve;
      rejectInit = reject;
    });
    activeConnectPromise = readyPromise;

    function announceReady() {
      if (destroyed) {
        return;
      }
      // Only the static non-sensitive ready announcement uses window.postMessage;
      // all subsequent RPC and bridge traffic travels strictly over hostPort.
      parentWindow.postMessage(
        { type: "bazarr:plugin-ui-ready", protocolVersion: PROTOCOL_VERSION },
        targetOrigin,
      );
    }

    function post(message) {
      if (destroyed || hostPort === null) {
        return false;
      }
      hostPort.postMessage(message);
      return true;
    }

    function sendRpc(message, timeoutOverride) {
      if (destroyed) {
        return Promise.reject(makeRpcError("Plugin UI bridge has been destroyed.", "destroyed"));
      }
      if (hostPort === null) {
        return Promise.reject(
          makeRpcError("Host MessagePort channel is not connected.", "not_connected"),
        );
      }
      seq += 1;
      const id = "bzui_" + seq;
      const effectiveTimeout =
        typeof timeoutOverride === "number" && timeoutOverride > 0
          ? timeoutOverride
          : rpcTimeoutMs;
      return new Promise((resolve, reject) => {
        const timer = global.setTimeout(() => {
          pending.delete(id);
          reject(makeRpcError("Timed out waiting for host response.", "timeout"));
        }, effectiveTimeout);
        pending.set(id, { resolve, reject, timer });
        post(Object.assign({}, message, { id }));
      });
    }

    function notify(listeners, payload) {
      for (const listener of Array.from(listeners)) {
        try {
          listener(payload);
        } catch (_err) {
          // Isolate listener errors so other subscribers still receive updates.
        }
      }
    }

    function cleanup(rejectError) {
      if (destroyed) {
        return;
      }
      destroyed = true;
      if (activeConnectPromise === readyPromise) {
        activeConnectPromise = null;
      }
      if (initTimer !== null) {
        global.clearTimeout(initTimer);
        initTimer = null;
      }
      if (typeof global.removeEventListener === "function") {
        global.removeEventListener("message", onMessage);
      }
      if (hostPort !== null) {
        hostPort.onmessage = null;
        if (typeof hostPort.close === "function") {
          hostPort.close();
        }
        hostPort = null;
      }
      for (const entry of pending.values()) {
        global.clearTimeout(entry.timer);
        entry.reject(rejectError);
      }
      pending.clear();
      themeListeners.clear();
      updateListeners.clear();
      if (!initialized && rejectInit) {
        rejectInit(rejectError);
        rejectInit = null;
        resolveInit = null;
      }
    }

    function buildBridge() {
      const bridge = {
        get init() {
          return Object.assign({}, state);
        },
        get protocolVersion() {
          return state.protocolVersion;
        },
        get hostVersion() {
          return state.hostVersion;
        },
        get sdkVersion() {
          return state.sdkVersion;
        },
        get pluginId() {
          return state.pluginId;
        },
        get name() {
          return state.name;
        },
        get kind() {
          return state.kind;
        },
        get version() {
          return state.version;
        },
        get enabled() {
          return state.enabled;
        },
        get available() {
          return state.available;
        },
        get configured() {
          return state.configured;
        },
        get reason() {
          return state.reason;
        },
        get panelKind() {
          return state.panelKind;
        },
        get panelId() {
          return state.panelId;
        },
        get target() {
          return state.target ? Object.assign({}, state.target) : null;
        },
        get theme() {
          return {
            colorScheme: state.theme.colorScheme,
            tokens: Object.assign({}, state.theme.tokens),
            vars: Object.assign({}, state.theme.vars),
          };
        },
        get config() {
          return Object.assign({}, state.config);
        },
        get secretsConfigured() {
          return Object.assign({}, state.secretsConfigured);
        },
        get trusted() {
          return state.trusted;
        },
        get schema() {
          return state.schema;
        },

        save(config, saveOptions) {
          const extra = isPlainObject(saveOptions) ? saveOptions : {};
          const payload = {
            type: "bazarr:plugin-settings-save",
            config: isPlainObject(config) ? config : {},
          };
          if (isPlainObject(extra.secrets)) {
            payload.secrets = extra.secrets;
          }
          if (Array.isArray(extra.clearSecrets)) {
            payload.clearSecrets = extra.clearSecrets.filter((item) => typeof item === "string");
          }
          return sendRpc(payload, extra.timeoutMs).then((data) => {
            if (isPlainObject(data)) {
              if (isPlainObject(data.config)) state.config = Object.assign({}, data.config);
              if (isPlainObject(data.secretsConfigured)) {
                state.secretsConfigured = Object.assign({}, data.secretsConfigured);
              }
              if (typeof data.enabled === "boolean") state.enabled = data.enabled;
              if (typeof data.available === "boolean") state.available = data.available;
              if (typeof data.configured === "boolean") state.configured = data.configured;
              if (typeof data.reason === "string") state.reason = data.reason;
              if (typeof data.trusted === "boolean") state.trusted = data.trusted;
            }
            return data;
          });
        },

        test(config) {
          const draft = isPlainObject(config) ? config : state.config;
          return sendRpc({
            type: "bazarr:plugin-settings-test",
            config: draft,
          });
        },

        callAction(action, params, config) {
          if (typeof action !== "string" || !action) {
            return Promise.reject(makeRpcError("action must be a non-empty string.", "invalid_request"));
          }
          const payload = {
            type: "bazarr:plugin-settings-action",
            actionId: action,
            config: isPlainObject(config) ? config : state.config,
          };
          if (params !== undefined) {
            payload.params = isPlainObject(params) ? params : {};
          }
          return sendRpc(payload);
        },

        getOptions(field, values) {
          if (typeof field !== "string" || !field) {
            return Promise.reject(makeRpcError("field must be a non-empty string.", "invalid_request"));
          }
          return sendRpc({
            type: "bazarr:plugin-settings-options",
            field,
            config: isPlainObject(values) ? values : state.config,
          });
        },

        callPanelAction(action, params) {
          if (typeof action !== "string" || !action) {
            return Promise.reject(makeRpcError("action must be a non-empty string.", "invalid_request"));
          }
          // The host binds target from the mounted detail page; never pass target from the iframe.
          return sendRpc({
            type: "bazarr:plugin-panel-action",
            action,
            params: isPlainObject(params) ? params : {},
          });
        },

        toast(message, kind, title) {
          const text = typeof message === "string" ? message : String(message == null ? "" : message);
          if (!text) return;
          const level = typeof kind === "string" && kind ? kind : "info";
          const payload = {
            type: "bazarr:plugin-toast",
            message: text,
            kind: level,
            level,
          };
          if (typeof title === "string" && title) {
            payload.title = title;
          }
          post(payload);
        },

        setDirty(dirty) {
          post({
            type: "bazarr:plugin-dirty",
            dirty: Boolean(dirty),
          });
        },

        download(filename, content, mimeType) {
          const payload = {
            type: "bazarr:plugin-download",
            filename: typeof filename === "string" ? filename : "",
            content,
          };
          if (typeof mimeType === "string" && mimeType) {
            payload.mimeType = mimeType;
          }
          post(payload);
        },

        onThemeChange(fn) {
          if (typeof fn !== "function" || destroyed) {
            return () => {};
          }
          themeListeners.add(fn);
          return () => {
            themeListeners.delete(fn);
          };
        },

        onUpdate(fn) {
          if (typeof fn !== "function" || destroyed) {
            return () => {};
          }
          updateListeners.add(fn);
          return () => {
            updateListeners.delete(fn);
          };
        },

        destroy() {
          cleanup(makeRpcError("Plugin UI bridge destroyed.", "destroyed"));
        },
      };
      return bridge;
    }

    function applyUpdate(msg) {
      if (!state) return;
      if (isPlainObject(msg.config)) state.config = Object.assign({}, msg.config);
      if (isPlainObject(msg.secretsConfigured)) {
        state.secretsConfigured = Object.assign({}, msg.secretsConfigured);
      }
      if (isPlainObject(msg.target)) state.target = Object.assign({}, msg.target);
      if (msg.target === null) state.target = null;
      if (typeof msg.enabled === "boolean") state.enabled = msg.enabled;
      if (typeof msg.available === "boolean") state.available = msg.available;
      if (typeof msg.configured === "boolean") state.configured = msg.configured;
      if (typeof msg.reason === "string") state.reason = msg.reason;
      if (typeof msg.trusted === "boolean") state.trusted = msg.trusted;
      if (typeof msg.name === "string" && msg.name.trim()) state.name = msg.name.trim();
      if (typeof msg.version === "string") state.version = msg.version;
      if (isPlainObject(msg.schema)) state.schema = msg.schema;
      if (isPlainObject(msg.settingsPage)) state.schema = msg.settingsPage;
      if (isPlainObject(msg.theme)) {
        state.theme = normalizeTheme(msg.theme);
        if (autoApplyTheme) applyThemeToDocument(state.theme);
      }
      notify(updateListeners, Object.assign({}, state));
    }

    function handlePortMessage(event) {
      if (destroyed || !event) {
        return;
      }
      handleMessage(event.data, null);
    }

    function onMessage(event) {
      if (destroyed || hostPort !== null) {
        return;
      }
      if (!event || event.source !== parentWindow) {
        return;
      }
      handleMessage(event.data, event.ports);
    }

    function handleMessage(msg, ports) {
      if (!isPlainObject(msg) || typeof msg.type !== "string") {
        return;
      }

      if (msg.type === "bazarr:plugin-ui-init" || msg.type === "bazarr:plugin-init") {
        if (!initialized) {
          initialized = true;
          if (initTimer !== null) {
            global.clearTimeout(initTimer);
            initTimer = null;
          }
          if (ports && ports.length > 0 && ports[0] && typeof ports[0].postMessage === "function") {
            hostPort = ports[0];
            hostPort.onmessage = handlePortMessage;
            if (typeof hostPort.start === "function") {
              hostPort.start();
            }
            if (typeof global.removeEventListener === "function") {
              global.removeEventListener("message", onMessage);
            }
          }
          state = normalizeInit(msg);
          if (autoApplyTheme) {
            applyThemeToDocument(state.theme);
          }
          if (resolveInit) {
            resolveInit(buildBridge());
            resolveInit = null;
            rejectInit = null;
          }
        } else {
          applyUpdate(msg);
        }
        return;
      }

      if (msg.type === "bazarr:plugin-theme" || msg.type === "bazarr:plugin-ui-theme") {
        if (!state) return;
        state.theme = normalizeTheme(msg.theme || msg);
        if (autoApplyTheme) {
          applyThemeToDocument(state.theme);
        }
        notify(themeListeners, {
          colorScheme: state.theme.colorScheme,
          tokens: Object.assign({}, state.theme.tokens),
          vars: Object.assign({}, state.theme.vars),
        });
        return;
      }

      if (msg.type === "bazarr:plugin-update" || msg.type === "bazarr:plugin-ui-update") {
        applyUpdate(msg);
        return;
      }

      if (msg.type === "bazarr:plugin-rpc-result") {
        const id = msg.id;
        if ((typeof id !== "string" && typeof id !== "number") || !pending.has(String(id))) {
          return;
        }
        const entry = pending.get(String(id));
        pending.delete(String(id));
        global.clearTimeout(entry.timer);
        if (msg.ok === true) {
          entry.resolve(msg.data);
        } else {
          entry.reject(makeRpcError(msg.error, msg.code, msg.details));
        }
      }
    }

    try {
      global.addEventListener("message", onMessage);
      initTimer = global.setTimeout(() => {
        if (!initialized && !destroyed) {
          cleanup(makeRpcError("Timed out waiting for host bazarr:plugin-ui-init handshake.", "timeout"));
        }
      }, initTimeoutMs);
      announceReady();
    } catch (err) {
      cleanup(err);
    }
    return readyPromise;
  }

  global.BazarrPluginUI = Object.freeze({
    protocolVersion: PROTOCOL_VERSION,
    version: BRIDGE_VERSION,
    connect,
  });
})(typeof window !== "undefined" ? window : globalThis);

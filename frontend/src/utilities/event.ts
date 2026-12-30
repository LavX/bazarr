type CustomEventDetail<T> = T extends CustomEvent<infer D> ? D : never;

function createEvent<
  K extends keyof WindowEventMap,
  P extends CustomEventDetail<WindowEventMap[K]>,
>(event: K, payload: P) {
  return new CustomEvent<P>(event, { bubbles: true, detail: payload });
}

export function setAuthenticated(authenticated: boolean) {
  const event = createEvent("app-auth-changed", { authenticated });
  window.dispatchEvent(event);
}

export function setOnlineStatus(online: boolean) {
  const event = createEvent("app-online-status", { online });
  window.dispatchEvent(event);
}

export function emitPermissionDenied(
  permission: string | null,
  message: string,
) {
  const event = createEvent("app-permission-denied", { permission, message });
  window.dispatchEvent(event);
}

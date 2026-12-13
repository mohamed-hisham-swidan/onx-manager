import { create } from "zustand";
import { useOperationStore } from "@/operations/stores/operationStore";
import { resetAuthenticatedApi } from "../services/api";
import { queryClient, queryKeys } from "../services/queryClient";
import { useActivityStore } from "./activityStore";
import { useLastUsedServerStore } from "./lastUsedServerStore";
import { useProvisionProgressStore } from "./provisionProgressStore";
import type { CurrentUserResponse, LoginRequest, LoginResponse } from "../types";

const LEGACY_STORAGE_KEY = "onx_auth";
const AUTH_SYNC_STORAGE_KEY = "onx:auth:sync";
const AUTH_LOCK_PREFIX = "onx-auth-session";
const LIFECYCLE_CLEANUP_SYMBOL = Symbol.for("onx.authStore.lifecycleCleanup");

export type AuthHydrationState = "unknown" | "authenticated" | "anonymous";
export type AuthSyncSignalType = "logout" | "session-updated" | "refresh";

interface AuthSyncMarker {
  rev: string;
  type: AuthSyncSignalType;
}

export interface AuthSessionIdentity {
  userId: string;
  authType: string;
  sessionId: string | null;
}

export interface AuthSessionSnapshot {
  generation: number;
  userId: string | null;
  authType: string | null;
  sessionId: string | null;
  syncRevision: string | null;
  syncSignalType: AuthSyncSignalType | null;
}

function cleanupLegacyAuthStorage(): void {
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.removeItem(LEGACY_STORAGE_KEY);
    }
  } catch {
    // Ignore storage access failures in restricted environments
  }
}

cleanupLegacyAuthStorage();

function generateRevisionToken(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const randA = Math.random().toString(36).slice(2, 10);
  const randB = Math.random().toString(36).slice(2, 10);
  return `${Date.now().toString(36)}-${randA}${randB}`;
}

function isValidSyncSignalType(value: unknown): value is AuthSyncSignalType {
  return value === "logout" || value === "session-updated" || value === "refresh";
}

function readSyncMarker(): AuthSyncMarker | null {
  try {
    if (typeof localStorage === "undefined") {
      return null;
    }
    const raw = localStorage.getItem(AUTH_SYNC_STORAGE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    if (
      parsed &&
      typeof parsed.rev === "string" &&
      parsed.rev.length > 0 &&
      isValidSyncSignalType(parsed.type)
    ) {
      return { rev: parsed.rev, type: parsed.type };
    }
  } catch {
    // Ignore malformed or restricted storage reads
  }
  return null;
}

let lastObservedSyncRev: string | null = readSyncMarker()?.rev ?? null;
let lastObservedSyncType: AuthSyncSignalType | null = readSyncMarker()?.type ?? null;

function publishSyncSignal(type: AuthSyncSignalType): string {
  const rev = generateRevisionToken();
  lastObservedSyncRev = rev;
  lastObservedSyncType = type;
  try {
    if (typeof localStorage !== "undefined") {
      const payload: AuthSyncMarker = { rev, type };
      localStorage.setItem(AUTH_SYNC_STORAGE_KEY, JSON.stringify(payload));
    }
  } catch {
    // Ignore storage write failures in restricted environments
  }
  return rev;
}

function getSessionIdentity(user: CurrentUserResponse | null): AuthSessionIdentity | null {
  if (!user || !user.user_id) {
    return null;
  }
  return {
    userId: user.user_id,
    authType: user.auth_type ?? "unknown",
    sessionId: user.session_id ?? null,
  };
}

function isSameSessionIdentity(
  a: AuthSessionIdentity | null,
  b: AuthSessionIdentity | null,
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.userId === b.userId && a.authType === b.authType && a.sessionId === b.sessionId;
}

function getSameOrigin(): string {
  if (typeof window !== "undefined" && window.location && window.location.origin) {
    return window.location.origin;
  }
  return "http://localhost:8000";
}

function buildSameOriginUrl(path: string): string {
  const origin = getSameOrigin();
  const url = new URL(path, origin);
  if (url.origin !== origin) {
    throw new Error("Cross-origin auth request blocked");
  }
  return url.toString();
}

function sameOriginFetch(
  path: string,
  init: RequestInit & { requestKind?: "user" | "poll" } = {},
): Promise<Response> {
  const { requestKind, ...fetchInit } = init;
  const url = buildSameOriginUrl(path);
  const headers = new Headers(fetchInit.headers);
  headers.set("X-ONX-Intent", "1");
  if (requestKind === "poll") {
    headers.set("X-ONX-Request-Kind", "poll");
  }
  if (fetchInit.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  return fetch(url, {
    ...fetchInit,
    headers,
    credentials: "same-origin",
    cache: "no-store",
    redirect: "error",
  });
}

async function parseErrorMessage(res: Response, fallback: string): Promise<string> {
  try {
    const body = (await res.json()) as Record<string, unknown>;
    if (typeof body?.error === "string" && body.error.trim()) return body.error.trim();
    if (typeof body?.message === "string" && body.message.trim()) return body.message.trim();
    if (typeof body?.detail === "string" && body.detail.trim()) return body.detail.trim();
    if (body?.detail && typeof body.detail === "object") {
      const detailObj = body.detail as Record<string, unknown>;
      if (typeof detailObj.message === "string" && detailObj.message.trim()) {
        return detailObj.message.trim();
      }
      if (typeof detailObj.error === "string" && detailObj.error.trim()) {
        return detailObj.error.trim();
      }
    }
  } catch {
    // Ignore non-JSON error payloads
  }
  return fallback;
}

// Per-origin serialization: in-tab promise queue + cross-tab Web Locks API when available.
let inTabLockTail: Promise<void> = Promise.resolve();

function getOriginLockName(): string {
  return `${AUTH_LOCK_PREFIX}:${getSameOrigin()}`;
}

// HTTP LAN origins lack Web Locks. A short-lived claim also recovers after a tab closes.
async function withRefreshLease(fn: (ownsLease?: () => boolean) => Promise<boolean>): Promise<boolean> {
  const key = `${getOriginLockName()}:refresh`;
  const owner = generateRevisionToken();
  const ttl = 30_000;
  const deadline = Date.now() + ttl;
  let claim: string;
  try {
    for (;;) {
      const now = Date.now();
      const expires = Number(localStorage.getItem(key)?.split(":")[0]);
      if (!(expires > now && expires <= now + ttl)) {
        claim = `${now + ttl}:${owner}`;
        localStorage.setItem(key, claim);
        // Let simultaneous contenders publish before checking ownership.
        await new Promise((resolve) => setTimeout(resolve, 30));
        if (localStorage.getItem(key) === claim) break;
      }
      if (now >= deadline) return false;
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
  } catch {
    // Without shared storage we cannot safely rotate a single-use cookie.
    return false;
  }
  try {
    return await fn(() => {
      if (localStorage.getItem(key) !== claim || Number(claim.split(":")[0]) <= Date.now()) return false;
      claim = `${Date.now() + ttl}:${owner}`;
      localStorage.setItem(key, claim);
      return localStorage.getItem(key) === claim;
    });
  } finally {
    try {
      if (localStorage.getItem(key) === claim) localStorage.removeItem(key);
    } catch {
      // Storage became inaccessible; the claim will expire.
    }
  }
}

async function withOriginAuthLock<T>(
  fn: (ownsLease?: () => boolean) => Promise<T>,
  fallback?: (run: typeof fn) => Promise<T>,
): Promise<T> {
  const runUnderWebLock = async (): Promise<T> => {
    const locks =
      typeof navigator !== "undefined" &&
      navigator.locks &&
      typeof navigator.locks.request === "function"
        ? navigator.locks
        : null;

    if (locks) {
      return locks.request(getOriginLockName(), { mode: "exclusive" }, async () => fn());
    }
    return fallback ? fallback(fn) : fn();
  };

  const previous = inTabLockTail;
  let release!: () => void;
  inTabLockTail = new Promise<void>((resolve) => {
    release = resolve;
  });

  await previous;
  try {
    return await runUnderWebLock();
  } finally {
    release();
  }
}

interface ProbeMeResult {
  status: number;
  user: CurrentUserResponse | null;
}

async function probeMe(options?: { requestKind?: "user" | "poll" }): Promise<ProbeMeResult> {
  const res = await sameOriginFetch("/api/v1/auth/me", {
    method: "GET",
    requestKind: options?.requestKind,
  });
  if (!res.ok) {
    return { status: res.status, user: null };
  }
  const user = (await res.json()) as CurrentUserResponse;
  return { status: res.status, user };
}

function clearSensitiveCaches(): void {
  resetAuthenticatedApi();
  queryClient.clear();
  useActivityStore.getState().clear();
  useProvisionProgressStore.getState().clear();
  useOperationStore.getState().reset();
  useLastUsedServerStore.getState().clear();
}

function syncUserQueryCache(user: CurrentUserResponse | null): void {
  if (user) {
    queryClient.setQueryData(["currentUser"], user);
    queryClient.setQueryData(queryKeys.auth.me, user);
  } else {
    queryClient.removeQueries({ queryKey: ["currentUser"] });
    queryClient.removeQueries({ queryKey: queryKeys.auth.me });
  }
}

let inFlightHydrate: Promise<boolean> | null = null;
let inFlightRefresh: Promise<boolean> | null = null;
let inFlightReconcile: Promise<boolean> | null = null;

export interface AuthState {
  isAuthenticated: boolean;
  authStatus: AuthHydrationState;
  user: CurrentUserResponse | null;
  refreshed: boolean;
  lastRefreshedAt: number | null;
  authGeneration: number;
  hydrateAuth: (options?: { force?: boolean }) => Promise<boolean>;
  login: (credentials: LoginRequest) => Promise<LoginResponse>;
  logout: () => Promise<void>;
  refreshAuth: () => Promise<boolean>;
  clearLocalSession: () => void;
  revokeCurrentSession: (sessionId: string) => Promise<void>;
}

let triggerReconcileFromSignal: (() => void) | null = null;
let triggerWakeReconcile: (() => void) | null = null;

function clearLocalSessionInternal(): void {
  cleanupLegacyAuthStorage();
  clearSensitiveCaches();
  useAuthStore.setState((state) => ({
    isAuthenticated: false,
    authStatus: "anonymous",
    user: null,
    refreshed: false,
    lastRefreshedAt: null,
    authGeneration: state.authGeneration + 1,
  }));
}

function reconcileSyncMarkerFromStorage(options?: { scheduleRemoteReprobe?: boolean }): AuthSyncMarker | null {
  const latest = readSyncMarker();
  if (!latest) {
    return null;
  }
  if (latest.rev === lastObservedSyncRev) {
    return latest;
  }
  lastObservedSyncRev = latest.rev;
  lastObservedSyncType = latest.type;

  if (latest.type === "logout") {
    clearLocalSessionInternal();
  } else if (options?.scheduleRemoteReprobe !== false) {
    triggerReconcileFromSignal?.();
  }
  return latest;
}

export function getAuthSessionSnapshot(): AuthSessionSnapshot {
  reconcileSyncMarkerFromStorage({ scheduleRemoteReprobe: true });
  const state = useAuthStore.getState();
  return {
    generation: state.authGeneration,
    userId: state.user?.user_id ?? null,
    authType: state.user?.auth_type ?? null,
    sessionId: state.user?.session_id ?? null,
    syncRevision: lastObservedSyncRev,
    syncSignalType: lastObservedSyncType,
  };
}

export const useAuthStore = create<AuthState>((set, get) => {
  const clearLocalSession = () => {
    clearLocalSessionInternal();
  };

  const revokeCurrentSession = (sessionId: string) => withOriginAuthLock(async () => {
    reconcileSyncMarkerFromStorage({ scheduleRemoteReprobe: false });
    if (get().user?.session_id !== sessionId) {
      throw new Error("The current browser session has changed.");
    }
    const res = await sameOriginFetch(`/api/v1/auth/sessions/${encodeURIComponent(sessionId)}`, {
      method: "DELETE",
    });
    if (!res.ok) throw new Error(await parseErrorMessage(res, "Session revocation failed."));
    publishSyncSignal("logout");
    clearLocalSessionInternal();
  });

  const isFenced = (expectedGeneration: number, expectedSyncRev: string | null): boolean => {
    reconcileSyncMarkerFromStorage({ scheduleRemoteReprobe: true });
    if (get().authGeneration !== expectedGeneration) {
      return true;
    }
    if (lastObservedSyncRev !== expectedSyncRev) {
      return true;
    }
    return false;
  };

  const applyAuthenticatedUser = (
    user: CurrentUserResponse,
    expectedGeneration: number,
    expectedSyncRev: string | null,
    options?: { markRefreshed?: boolean; forceGenerationBump?: boolean },
  ): boolean => {
    if (isFenced(expectedGeneration, expectedSyncRev)) {
      return false;
    }

    const current = get();
    const prevIdentity = getSessionIdentity(current.user);
    const nextIdentity = getSessionIdentity(user);

    const switchedKnownAuthority =
      prevIdentity !== null && !isSameSessionIdentity(prevIdentity, nextIdentity);
    const transitionedFromAnonymous =
      current.authStatus === "anonymous" && nextIdentity !== null;
    const shouldBumpGeneration = Boolean(
      options?.forceGenerationBump || switchedKnownAuthority || transitionedFromAnonymous,
    );

    if (switchedKnownAuthority || options?.forceGenerationBump) {
      clearSensitiveCaches();
    }

    syncUserQueryCache(user);

    let applied = false;
    set((state) => {
      if (state.authGeneration !== expectedGeneration || lastObservedSyncRev !== expectedSyncRev) {
        return state;
      }
      applied = true;
      return {
        isAuthenticated: true,
        authStatus: "authenticated",
        user,
        refreshed: options?.markRefreshed
          ? true
          : shouldBumpGeneration
            ? false
            : state.refreshed,
        lastRefreshedAt: options?.markRefreshed
          ? Date.now()
          : shouldBumpGeneration
            ? null
            : state.lastRefreshedAt,
        authGeneration: shouldBumpGeneration
          ? state.authGeneration + 1
          : state.authGeneration,
      };
    });

    return applied;
  };

  const refreshUnderLock = async (
    expectedGeneration: number,
    expectedSyncRev: string | null,
    options?: { requestKind?: "user" | "poll" },
  ): Promise<boolean> => {
    return withOriginAuthLock(async (ownsLease) => {
      if (isFenced(expectedGeneration, expectedSyncRev)) {
        return false;
      }

      // Re-probe /me first under the lock in case another tab already rotated cookies.
      try {
        const recheck = await probeMe({ requestKind: options?.requestKind });
        if (isFenced(expectedGeneration, expectedSyncRev)) {
          return false;
        }
        if (recheck.status === 200 && recheck.user) {
          return applyAuthenticatedUser(recheck.user, expectedGeneration, expectedSyncRev, {
            markRefreshed: true,
          });
        }
        if (recheck.status === 403) {
          clearLocalSession();
          return false;
        }
        if (recheck.status !== 401) {
          return false;
        }
      } catch {
        return false;
      }

      // Still 401 under lock: perform single cookie refresh POST.
      try {
        if (ownsLease && !ownsLease()) return false;
        const refreshRes = await sameOriginFetch("/api/v1/auth/refresh", {
          method: "POST",
          requestKind: options?.requestKind,
        });
        if (isFenced(expectedGeneration, expectedSyncRev)) {
          return false;
        }
        if (!refreshRes.ok) {
          if (refreshRes.status === 401 || refreshRes.status === 403) {
            clearLocalSession();
          }
          return false;
        }
      } catch {
        return false;
      }

      if (isFenced(expectedGeneration, expectedSyncRev)) {
        return false;
      }

      // Validate refreshed session against live /me authority.
      try {
        const verified = await probeMe({ requestKind: options?.requestKind });
        if (isFenced(expectedGeneration, expectedSyncRev)) {
          return false;
        }
        if (verified.status === 200 && verified.user) {
          const publishedRev = publishSyncSignal("refresh");
          return applyAuthenticatedUser(verified.user, expectedGeneration, publishedRev, {
            markRefreshed: true,
          });
        }
        if (verified.status === 401 || verified.status === 403) {
          clearLocalSession();
        }
        return false;
      } catch {
        return false;
      }
    }, withRefreshLease);
  };

  const reconcileSessionFromServer = async (options?: {
    requestKind?: "user" | "poll";
    allowRefreshWhenAuthenticated?: boolean;
  }): Promise<boolean> => {
    reconcileSyncMarkerFromStorage({ scheduleRemoteReprobe: false });
    if (inFlightReconcile) {
      return inFlightReconcile;
    }

    const startGen = get().authGeneration;
    const startRev = lastObservedSyncRev;
    const wasAuthenticated = get().isAuthenticated;

    const task = (async (): Promise<boolean> => {
      try {
        const result = await probeMe({ requestKind: options?.requestKind ?? "poll" });
        if (isFenced(startGen, startRev)) {
          return false;
        }
        if (result.status === 200 && result.user) {
          return applyAuthenticatedUser(result.user, startGen, startRev);
        }
        if (result.status === 401) {
          if (wasAuthenticated && options?.allowRefreshWhenAuthenticated !== false) {
            return await refreshUnderLock(startGen, startRev, {
              requestKind: options?.requestKind ?? "poll",
            });
          }
          if (wasAuthenticated) {
            clearLocalSession();
            return false;
          }
          if (get().authStatus === "unknown" && !isFenced(startGen, startRev)) {
            set({
              isAuthenticated: false,
              authStatus: "anonymous",
              user: null,
            });
          }
          return false;
        }
        if (result.status === 403) {
          clearLocalSession();
          return false;
        }
        // 5xx or unexpected non-auth status: preserve current session (transport/server recovery).
        return get().isAuthenticated;
      } catch {
        // Transport failure does not imply confirmed logout.
        return get().isAuthenticated;
      } finally {
        inFlightReconcile = null;
      }
    })();

    inFlightReconcile = task;
    return task;
  };

  triggerReconcileFromSignal = () => {
    const revision = lastObservedSyncRev;
    const reconcile = () => {
      if (lastObservedSyncRev !== revision || lastObservedSyncType === "logout") return;
      void reconcileSessionFromServer({
        requestKind: "poll",
        allowRefreshWhenAuthenticated: false,
      });
    };
    if (inFlightReconcile) void inFlightReconcile.then(reconcile);
    else reconcile();
  };

  triggerWakeReconcile = () => {
    void reconcileSessionFromServer({
      requestKind: "poll",
      allowRefreshWhenAuthenticated: true,
    });
  };

  return {
    isAuthenticated: false,
    authStatus: "unknown",
    user: null,
    refreshed: false,
    lastRefreshedAt: null,
    authGeneration: 0,

    clearLocalSession,
    revokeCurrentSession,

    hydrateAuth: async (options?: { force?: boolean }) => {
      reconcileSyncMarkerFromStorage({ scheduleRemoteReprobe: false });
      const current = get();
      if (!options?.force && current.authStatus !== "unknown") {
        return current.isAuthenticated;
      }
      if (inFlightHydrate) {
        return inFlightHydrate;
      }

      const startGen = get().authGeneration;
      const startRev = lastObservedSyncRev;
      const task = (async (): Promise<boolean> => {
        try {
          const initial = await probeMe();
          if (isFenced(startGen, startRev)) {
            return false;
          }
          if (initial.status === 200 && initial.user) {
            return applyAuthenticatedUser(initial.user, startGen, startRev);
          }
          if (initial.status === 401) {
            const refreshed = await refreshUnderLock(startGen, startRev);
            if (!refreshed && !isFenced(startGen, startRev) && get().authStatus === "unknown") {
              set({
                isAuthenticated: false,
                authStatus: "anonymous",
                user: null,
              });
            }
            return refreshed;
          }
          if (initial.status === 403) {
            clearLocalSession();
            return false;
          }
          if (!isFenced(startGen, startRev) && get().authStatus === "unknown") {
            set({
              isAuthenticated: false,
              authStatus: "anonymous",
              user: null,
            });
          }
          return false;
        } catch {
          if (!isFenced(startGen, startRev) && get().authStatus === "unknown") {
            set({
              isAuthenticated: false,
              authStatus: "anonymous",
              user: null,
            });
          }
          return false;
        } finally {
          inFlightHydrate = null;
        }
      })();

      inFlightHydrate = task;
      return task;
    },

    login: async (credentials: LoginRequest) => {
      return withOriginAuthLock(async () => {
        reconcileSyncMarkerFromStorage({ scheduleRemoteReprobe: false });
        const startRev = lastObservedSyncRev;
        const startGen = get().authGeneration;

        const res = await sameOriginFetch("/api/v1/auth/login", {
          method: "POST",
          body: JSON.stringify(credentials),
        });

        if (!res.ok) {
          const msg = await parseErrorMessage(res, `Login failed (${res.status})`);
          throw new Error(msg);
        }

        const loginData = (await res.json()) as LoginResponse;

        // Validate live cookie session via /api/v1/auth/me before declaring authenticated.
        const me = await probeMe();
        if (isFenced(startGen, startRev)) {
          throw new Error("Session changed during sign-in. Try again.");
        }
        if (me.status !== 200 || !me.user) {
          clearLocalSession();
          throw new Error("Session cookie verification failed after sign-in.");
        }

        const publishedRev = publishSyncSignal("session-updated");
        applyAuthenticatedUser(me.user, startGen, publishedRev, {
          forceGenerationBump: true,
        });
        return loginData;
      });
    },

    refreshAuth: async () => {
      reconcileSyncMarkerFromStorage({ scheduleRemoteReprobe: false });
      if (inFlightRefresh) {
        return inFlightRefresh;
      }
      const startGen = get().authGeneration;
      const startRev = lastObservedSyncRev;
      const task = (async (): Promise<boolean> => {
        try {
          return await refreshUnderLock(startGen, startRev);
        } finally {
          inFlightRefresh = null;
        }
      })();

      inFlightRefresh = task;
      return task;
    },

    logout: async () => {
      await withOriginAuthLock(async () => {
        const res = await sameOriginFetch("/api/v1/auth/logout", {
          method: "POST",
        });

        // 2xx or 401 (already unauthenticated on server) confirms session is revoked.
        // Any other error (e.g. 5xx) must NOT pretend the server signed out.
        if (!res.ok && res.status !== 401) {
          const msg = await parseErrorMessage(res, `Logout failed (${res.status})`);
          throw new Error(msg);
        }

        publishSyncSignal("logout");
        clearLocalSession();
      });
    },
  };
});

function handleStorageEvent(event: StorageEvent): void {
  if (event.key !== null && event.key !== AUTH_SYNC_STORAGE_KEY) {
    return;
  }
  const latest = readSyncMarker();
  if (!latest) {
    lastObservedSyncRev = null;
    lastObservedSyncType = null;
    return;
  }
  reconcileSyncMarkerFromStorage({ scheduleRemoteReprobe: true });
}

function handleWakeEvent(): void {
  const prevRev = lastObservedSyncRev;
  const latest = reconcileSyncMarkerFromStorage({ scheduleRemoteReprobe: false });
  if (latest && latest.rev !== prevRev) {
    if (latest.type === "logout") {
      return;
    }
    triggerReconcileFromSignal?.();
    return;
  }
  if (useAuthStore.getState().authStatus !== "unknown") {
    void (async () => {
      if (inFlightHydrate || inFlightRefresh || inFlightReconcile) {
        return;
      }
      // Coalesced non-touch live /me check (and non-touch refresh if needed) on wake.
      triggerWakeReconcile?.();
    })();
  }
}

function handleVisibilityChange(): void {
  if (typeof document !== "undefined" && document.visibilityState === "visible") {
    handleWakeEvent();
  }
}

export function disposeAuthSyncListeners(): void {
  const globalStore = globalThis as Record<PropertyKey, unknown>;
  const cleanup = globalStore[LIFECYCLE_CLEANUP_SYMBOL];
  if (typeof cleanup === "function") {
    (cleanup as () => void)();
    delete globalStore[LIFECYCLE_CLEANUP_SYMBOL];
  }
}

function installAuthSyncListeners(): void {
  disposeAuthSyncListeners();
  if (typeof window === "undefined" || typeof window.addEventListener !== "function") {
    return;
  }

  window.addEventListener("storage", handleStorageEvent);
  window.addEventListener("focus", handleWakeEvent);
  window.addEventListener("online", handleWakeEvent);
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", handleVisibilityChange);
  }

  const cleanup = () => {
    window.removeEventListener("storage", handleStorageEvent);
    window.removeEventListener("focus", handleWakeEvent);
    window.removeEventListener("online", handleWakeEvent);
    if (typeof document !== "undefined" && typeof document.removeEventListener === "function") {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    }
  };

  (globalThis as Record<PropertyKey, unknown>)[LIFECYCLE_CLEANUP_SYMBOL] = cleanup;
}

installAuthSyncListeners();

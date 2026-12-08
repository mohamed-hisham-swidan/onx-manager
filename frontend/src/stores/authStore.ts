import { create } from "zustand";
import { useOperationStore } from "@/operations/stores/operationStore";
import { resetAuthenticatedApi } from "../services/api";
import { queryClient, queryKeys } from "../services/queryClient";
import { useActivityStore } from "./activityStore";
import { useLastUsedServerStore } from "./lastUsedServerStore";
import { useProvisionProgressStore } from "./provisionProgressStore";
import type { CurrentUserResponse, LoginRequest, LoginResponse } from "../types";

const LEGACY_STORAGE_KEY = "onx_auth";
const AUTH_LOCK_PREFIX = "onx-auth-session";

export type AuthHydrationState = "unknown" | "authenticated" | "anonymous";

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

function sameOriginFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const url = buildSameOriginUrl(path);
  const headers = new Headers(init.headers);
  headers.set("X-ONX-Intent", "1");
  if (init.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  return fetch(url, {
    ...init,
    headers,
    credentials: "same-origin",
    cache: "no-store",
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

async function withOriginAuthLock<T>(fn: () => Promise<T>): Promise<T> {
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
    return fn();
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

async function probeMe(): Promise<ProbeMeResult> {
  const res = await sameOriginFetch("/api/v1/auth/me", { method: "GET" });
  if (!res.ok) {
    return { status: res.status, user: null };
  }
  const user = (await res.json()) as CurrentUserResponse;
  return { status: res.status, user };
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
}

export const useAuthStore = create<AuthState>((set, get) => {
  const clearLocalSession = () => {
    cleanupLegacyAuthStorage();
    resetAuthenticatedApi();
    queryClient.clear();
    useActivityStore.getState().clear();
    useProvisionProgressStore.getState().clear();
    useOperationStore.getState().reset();
    useLastUsedServerStore.getState().clear();
    set((state) => ({
      isAuthenticated: false,
      authStatus: "anonymous",
      user: null,
      refreshed: false,
      lastRefreshedAt: null,
      authGeneration: state.authGeneration + 1,
    }));
  };

  const applyAuthenticatedUser = (
    user: CurrentUserResponse,
    generation: number,
    options?: { markRefreshed?: boolean },
  ): boolean => {
    if (get().authGeneration !== generation) {
      return false;
    }
    const prevUserId = get().user?.user_id ?? null;
    if (prevUserId && user.user_id && prevUserId !== user.user_id) {
      queryClient.clear();
    }
    syncUserQueryCache(user);
    set((state) => {
      if (state.authGeneration !== generation) {
        return state;
      }
      return {
        isAuthenticated: true,
        authStatus: "authenticated",
        user,
        refreshed: options?.markRefreshed ? true : state.refreshed,
        lastRefreshedAt: options?.markRefreshed ? Date.now() : state.lastRefreshedAt,
      };
    });
    return get().authGeneration === generation;
  };

  const refreshUnderLock = async (expectedGeneration: number): Promise<boolean> => {
    return withOriginAuthLock(async () => {
      if (get().authGeneration !== expectedGeneration) {
        return false;
      }

      // Re-probe /me first under the lock in case another tab already rotated cookies.
      try {
        const recheck = await probeMe();
        if (get().authGeneration !== expectedGeneration) {
          return false;
        }
        if (recheck.status === 200 && recheck.user) {
          return applyAuthenticatedUser(recheck.user, expectedGeneration, { markRefreshed: true });
        }
        if (recheck.status !== 401) {
          return false;
        }
      } catch {
        return false;
      }

      // Without an origin-wide lock, concurrent tabs could consume the same cookie.
      if (typeof navigator === "undefined" || !navigator.locks?.request) {
        clearLocalSession();
        return false;
      }

      // Still 401 under lock: perform single cookie refresh POST.
      try {
        const refreshRes = await sameOriginFetch("/api/v1/auth/refresh", {
          method: "POST",
        });
        if (get().authGeneration !== expectedGeneration) {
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

      if (get().authGeneration !== expectedGeneration) {
        return false;
      }

      // Validate refreshed session against live /me authority.
      try {
        const verified = await probeMe();
        if (get().authGeneration !== expectedGeneration) {
          return false;
        }
        if (verified.status === 200 && verified.user) {
          return applyAuthenticatedUser(verified.user, expectedGeneration, { markRefreshed: true });
        }
        if (verified.status === 401 || verified.status === 403) {
          clearLocalSession();
        }
        return false;
      } catch {
        return false;
      }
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

    hydrateAuth: async (options?: { force?: boolean }) => {
      const current = get();
      if (!options?.force && current.authStatus !== "unknown") {
        return current.isAuthenticated;
      }
      if (inFlightHydrate) {
        return inFlightHydrate;
      }

      const startGen = get().authGeneration;
      const task = (async (): Promise<boolean> => {
        try {
          const initial = await probeMe();
          if (get().authGeneration !== startGen) {
            return false;
          }
          if (initial.status === 200 && initial.user) {
            return applyAuthenticatedUser(initial.user, startGen);
          }
          if (initial.status === 401) {
            const refreshed = await refreshUnderLock(startGen);
            if (!refreshed && get().authGeneration === startGen && get().authStatus === "unknown") {
              set({
                isAuthenticated: false,
                authStatus: "anonymous",
                user: null,
              });
            }
            return refreshed;
          }
          if (get().authGeneration === startGen) {
            set({
              isAuthenticated: false,
              authStatus: "anonymous",
              user: null,
            });
          }
          return false;
        } catch {
          if (get().authGeneration === startGen) {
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
        const res = await sameOriginFetch("/api/v1/auth/login", {
          method: "POST",
          body: JSON.stringify(credentials),
        });

        if (!res.ok) {
          const msg = await parseErrorMessage(res, `Login failed (${res.status})`);
          throw new Error(msg);
        }

        const loginData = (await res.json()) as LoginResponse;

        // Advance generation so any stale in-flight hydrate/refresh cannot overwrite this login.
        let nextGen = 0;
        set((state) => {
          nextGen = state.authGeneration + 1;
          return { authGeneration: nextGen };
        });

        // Validate live cookie session via /api/v1/auth/me before declaring authenticated.
        const me = await probeMe();
        if (me.status !== 200 || !me.user) {
          clearLocalSession();
          throw new Error("Session cookie verification failed after sign-in.");
        }

        applyAuthenticatedUser(me.user, nextGen);
        return loginData;
      });
    },

    refreshAuth: async () => {
      if (inFlightRefresh) {
        return inFlightRefresh;
      }
      const startGen = get().authGeneration;
      const task = (async (): Promise<boolean> => {
        try {
          return await refreshUnderLock(startGen);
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

        clearLocalSession();
      });
    },
  };
});

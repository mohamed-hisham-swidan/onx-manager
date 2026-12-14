import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const user = { user_id: "owner-1", username: "owner" };
const ok = (body: unknown) => Response.json(body);
const unauthorized = () => Response.json({ error: "Not signed in" }, { status: 401 });

// Dynamic imports exercise the fresh store and listener setup after each vi.resetModules().
beforeEach(() => {
  vi.resetModules();
  localStorage.clear();
  vi.stubGlobal("fetch", vi.fn());
});
afterEach(() => vi.unstubAllGlobals());

function remoteSignal(type: "logout" | "session-updated", rev: string) {
  const key = "onx:auth:sync";
  const newValue = JSON.stringify({ type, rev });
  localStorage.setItem(key, newValue);
  window.dispatchEvent(new StorageEvent("storage", { key, newValue }));
}

describe("browser auth store", () => {
  it("discards old stored bearer credentials and hydrates from the live cookie session", async () => {
    localStorage.setItem("onx_auth", JSON.stringify({ accessToken: "legacy" }));
    vi.mocked(fetch).mockResolvedValueOnce(ok(user));
    const { useAuthStore } = await import("./authStore");
    expect(localStorage.getItem("onx_auth")).toBeNull();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(await useAuthStore.getState().hydrateAuth()).toBe(true);
    expect(useAuthStore.getState().user).toEqual(user);
    expect(fetch).toHaveBeenCalledWith(expect.stringMatching(/\/auth\/me$/), expect.objectContaining({ credentials: "same-origin" }));
  });

  it("refreshes once on HTTP LAN, replacing an expired lease and releasing it", async () => {
    vi.stubGlobal("navigator", { locks: undefined });
    const key = `onx-auth-session:${location.origin}:refresh`;
    localStorage.setItem(key, "1:closed-tab");
    vi.mocked(fetch)
      .mockResolvedValueOnce(unauthorized())
      .mockResolvedValueOnce(ok({}))
      .mockResolvedValueOnce(ok(user));
    const { useAuthStore } = await import("./authStore");
    const { refreshAuth } = useAuthStore.getState();
    expect(await Promise.all([refreshAuth(), refreshAuth()])).toEqual([true, true]);
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith("/auth/refresh"))).toHaveLength(1);
    expect(useAuthStore.getState().user).toEqual(user);
    expect(localStorage.getItem(key)).toBeNull();
  });

  it("waits for another tab and reuses its refreshed session without a second POST", async () => {
    vi.stubGlobal("navigator", { locks: undefined });
    const key = `onx-auth-session:${location.origin}:refresh`;
    localStorage.setItem(key, `${Date.now() + 10000}:other`);
    vi.mocked(fetch).mockResolvedValueOnce(ok(user));
    const { useAuthStore } = await import("./authStore");
    const result = useAuthStore.getState().refreshAuth();
    await Promise.resolve();
    expect(localStorage.getItem(key)).toContain(":other");
    localStorage.removeItem(key);
    expect(await result).toBe(true);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(vi.mocked(fetch).mock.calls[0][0]).toMatch(/\/auth\/me$/);
  });

  it("does not rotate a cookie without Web Locks or shared storage", async () => {
    vi.stubGlobal("navigator", { locks: undefined });
    vi.stubGlobal("localStorage", undefined);
    vi.mocked(fetch).mockImplementation(async () => unauthorized());
    const { useAuthStore } = await import("./authStore");
    expect(await useAuthStore.getState().hydrateAuth()).toBe(false);
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith("/auth/refresh"))).toBe(false);
  });

  it("does not clear visible auth state or cached data when logout fails", async () => {
    vi.mocked(fetch).mockResolvedValueOnce(ok(user)).mockRejectedValueOnce(new Error("offline"));
    const { useAuthStore } = await import("./authStore");
    await useAuthStore.getState().hydrateAuth();
    await expect(useAuthStore.getState().logout()).rejects.toThrow("offline");
    expect(useAuthStore.getState().user).toEqual(user);
  });

  it("confirmed logout clears cached data and local activity", async () => {
    vi.mocked(fetch).mockResolvedValueOnce(ok(user)).mockResolvedValueOnce(ok({ logged_out: true }));
    const { useAuthStore } = await import("./authStore");
    const { queryClient } = await import("../services/queryClient");
    const { useActivityStore } = await import("./activityStore");
    await useAuthStore.getState().hydrateAuth();
    queryClient.setQueryData(["servers", "list"], [{ server_id: "srv-1" }]);
    useActivityStore.getState().addEvent({ event_type: "ServerStartedEvent", server_id: "srv-1", timestamp: Date.now() });
    await useAuthStore.getState().logout();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(queryClient.getQueryData(["servers", "list"])).toBeUndefined();
    expect(useActivityStore.getState().events).toEqual([]);
  });

  it("does not restore a session from a probe that completes after cross-tab logout", async () => {
    let settle!: (response: Response) => void;
    vi.mocked(fetch).mockImplementationOnce(() => new Promise((resolve) => { settle = resolve; }));
    const { useAuthStore } = await import("./authStore");
    const hydrate = useAuthStore.getState().hydrateAuth();
    remoteSignal("logout", "next-session-revision");
    settle(ok(user));
    expect(await hydrate).toBe(false);
    expect(useAuthStore.getState()).toMatchObject({ authStatus: "anonymous", user: null });
  });

  it("rejects a late sign-in after a newer cross-tab logout", async () => {
    let settle!: (response: Response) => void;
    vi.mocked(fetch)
      .mockResolvedValueOnce(ok({ authenticated: true }))
      .mockImplementationOnce(() => new Promise((resolve) => { settle = resolve; }));
    const { useAuthStore } = await import("./authStore");
    const login = useAuthStore.getState().login({ username: "owner", password: "local-test" });
    const outcome = expect(login).rejects.toThrow("Session changed");
    await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    remoteSignal("logout", "logout-after-probe");
    settle(ok(user));
    await outcome;
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
  });
});

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const user = { user_id: "owner-1", username: "owner" };
const ok = (body: unknown) => Response.json(body);
const unauthorized = () => Response.json({ error: "Not signed in" }, { status: 401 });

beforeEach(() => {
  vi.resetModules();
  localStorage.clear();
  vi.stubGlobal("fetch", vi.fn());
});
afterEach(() => vi.unstubAllGlobals());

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

  it("does not rotate a cookie without a browser-wide lock", async () => {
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
});

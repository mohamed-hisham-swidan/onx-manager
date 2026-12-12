import { describe, it, expect, afterEach } from "vitest";
import {
  filterAndSortServers,
  readInitialViewMode,
  resolveJoinAddress,
  SERVERS_VIEW_MODE_STORAGE_KEY,
  type ServerLiveTelemetry,
} from "./serversUtils";
import type { ServerResponse } from "@/server_manager/types";

function makeServer(overrides: Partial<ServerResponse> = {}): ServerResponse {
  return {
    server_id: "srv-1",
    name: "Test Server",
    server_type: "purpur",
    minecraft_version: "1.21.11",
    status: "running",
    group_id: "default",
    port: 25565,
    motd: "Welcome",
    max_players: 20,
    gamemode: "survival",
    difficulty: "normal",
    mode: "simple",
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-01T00:00:00Z",
    ...overrides,
  };
}

describe("resolveJoinAddress", () => {
  const originalLocation = window.location;

  afterEach(() => {
    Object.defineProperty(window, "location", {
      value: originalLocation,
      configurable: true,
    });
  });

  it("prefers public_address when present", () => {
    const result = resolveJoinAddress(
      makeServer({
        public_address: "play.example.gg:25565",
        deployment_host: "172.17.0.2",
      }),
    );
    expect(result).toEqual({
      address: "play.example.gg:25565",
      isPublic: true,
    });
  });

  it.each(["0.0.0.0", "::", "[::]", "*", "172.17.0.2", "172.18.4.12", "172.31.255.1", undefined])(
    "falls back to localhost:port locally when deployment_host is %s",
    (host) => {
      Object.defineProperty(window, "location", {
        value: { ...originalLocation, hostname: "localhost" },
        configurable: true,
      });

      const result = resolveJoinAddress(makeServer({ deployment_host: host, port: 25567 }));
      expect(result).toEqual({
        address: "localhost:25567",
        isPublic: false,
      });
    },
  );

  it("uses remote window.location.hostname when accessed over LAN/VPS and deployment_host is Docker bridge IP", () => {
    Object.defineProperty(window, "location", {
      value: { ...originalLocation, hostname: "panel.myvps.net" },
      configurable: true,
    });

    const result = resolveJoinAddress(
      makeServer({ deployment_host: "172.17.0.2", port: 25565 }),
    );
    expect(result).toEqual({
      address: "panel.myvps.net:25565",
      isPublic: false,
    });
  });

  it("preserves explicit non-bridge deployment_host", () => {
    const result = resolveJoinAddress(
      makeServer({ deployment_host: "192.168.1.50", port: 25566 }),
    );
    expect(result).toEqual({
      address: "192.168.1.50:25566",
      isPublic: false,
    });
  });
});

describe("filterAndSortServers exposure filtering and usage sorting", () => {
  const baseOptions = {
    search: "",
    statusFilter: "all",
    loaderFilter: "all",
    modeFilter: "all",
    sortKey: "name" as const,
  };

  function makeServers(): ServerResponse[] {
    return [
      makeServer({
        server_id: "srv-pub",
        name: "Alpha",
        public_address: "play.example.com:25565",
        active_branch: "feat-x",
      }),
      makeServer({ server_id: "srv-local", name: "Beta" }),
      makeServer({ server_id: "srv-blank", name: "Gamma", public_address: "   " }),
    ];
  }

  it("filters by exposure: public addresses only vs no public address", () => {
    const publicOnly = filterAndSortServers(makeServers(), {
      ...baseOptions,
      exposureFilter: "public",
    });
    expect(publicOnly.map((s) => s.server_id)).toEqual(["srv-pub"]);

    const localOnly = filterAndSortServers(makeServers(), {
      ...baseOptions,
      exposureFilter: "local",
    });
    expect(localOnly.map((s) => s.server_id)).toEqual(["srv-local", "srv-blank"]);

    const all = filterAndSortServers(makeServers(), { ...baseOptions, exposureFilter: "all" });
    expect(all.map((s) => s.server_id)).toEqual(["srv-pub", "srv-local", "srv-blank"]);

    const omitted = filterAndSortServers(makeServers(), baseOptions);
    expect(omitted.map((s) => s.server_id)).toEqual(["srv-pub", "srv-local", "srv-blank"]);
  });

  it("searches public address and active branch, not just name", () => {
    const byAddress = filterAndSortServers(makeServers(), {
      ...baseOptions,
      search: "play.example",
    });
    expect(byAddress.map((s) => s.server_id)).toEqual(["srv-pub"]);

    const byBranch = filterAndSortServers(makeServers(), {
      ...baseOptions,
      search: "feat-x",
    });
    expect(byBranch.map((s) => s.server_id)).toEqual(["srv-pub"]);

    const byName = filterAndSortServers(makeServers(), { ...baseOptions, search: "beta" });
    expect(byName.map((s) => s.server_id)).toEqual(["srv-local"]);
  });

  it("sorts by CPU then RAM usage descending, with missing metrics last", () => {
    const telemetry = (cpuPercent: number | null, ramUsedMb: number | null): ServerLiveTelemetry => ({
      players: null,
      tps: null,
      ramUsedMb,
      ramLimitMb: null,
      cpuPercent,
      hasLiveMetrics: cpuPercent != null,
    });
    const metricsByServerId: Record<string, ServerLiveTelemetry> = {
      "srv-pub": telemetry(10, 100),
      "srv-local": telemetry(90, 50),
    };

    const byCpu = filterAndSortServers(makeServers(), {
      ...baseOptions,
      sortKey: "cpu",
      metricsByServerId,
    });
    expect(byCpu.map((s) => s.server_id)).toEqual(["srv-local", "srv-pub", "srv-blank"]);

    const byUsage = filterAndSortServers(makeServers(), {
      ...baseOptions,
      sortKey: "usage",
      metricsByServerId,
    });
    expect(byUsage.map((s) => s.server_id)).toEqual(["srv-pub", "srv-local", "srv-blank"]);
  });
});

describe("readInitialViewMode persistence", () => {
  afterEach(() => {
    window.localStorage.clear();
  });

  it("defaults to grid when nothing is stored", () => {
    expect(readInitialViewMode()).toBe("grid");
  });

  it("restores a persisted list view", () => {
    window.localStorage.setItem(SERVERS_VIEW_MODE_STORAGE_KEY, "list");
    expect(readInitialViewMode()).toBe("list");
  });

  it("restores a persisted grid view and rejects unknown values", () => {
    window.localStorage.setItem(SERVERS_VIEW_MODE_STORAGE_KEY, "grid");
    expect(readInitialViewMode()).toBe("grid");

    window.localStorage.setItem(SERVERS_VIEW_MODE_STORAGE_KEY, "table");
    expect(readInitialViewMode()).toBe("grid");
  });

  it("honours a custom storage key", () => {
    window.localStorage.setItem("custom-view-key", "list");
    expect(readInitialViewMode("custom-view-key")).toBe("list");
    expect(readInitialViewMode()).toBe("grid");
  });
});

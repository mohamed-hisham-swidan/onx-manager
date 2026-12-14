import { QueryClient } from "@tanstack/react-query";
import type { MarketplaceFacets } from "@/types";

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 10_000,
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

export const queryKeys = {
  servers: {
    all: ["servers"] as const,
    list: () => ["servers", "list"] as const,
    detail: (id: string, branch?: string) =>
      branch && branch !== "main"
        ? (["servers", "detail", id, branch] as const)
        : (["servers", "detail", id] as const),
  },
  backups: {
    all: ["backups"] as const,
    list: (serverId?: string, tier?: string) => ["backups", "list", serverId, tier] as const,
    detail: (id: string) => ["backups", "detail", id] as const,
  },
  schedules: {
    all: ["schedules"] as const,
    list: () => ["schedules", "list"] as const,
  },
  plugins: {
    all: ["plugins"] as const,
    list: (serverId: string, branch?: string) => ["plugins", "list", serverId, branch ?? "main"] as const,
    detail: (serverId: string, pluginId: string, branch?: string) =>
      ["plugins", "detail", serverId, pluginId, branch ?? "main"] as const,
    marketplace: {
      search: (
        serverId: string,
        query: string,
        projectType?: string,
        offset = 0,
        loader?: string,
        sort = "relevance",
        gameVersion?: string,
        compatibleOnly = false,
        branch?: string,
        facets?: MarketplaceFacets,
      ) =>
        [
          "plugins",
          "marketplace",
          "search",
          serverId,
          query,
          projectType ?? "plugin",
          offset,
          loader ?? "all",
          sort,
          gameVersion ?? "all",
          facets,
          compatibleOnly,
          branch ?? null,
        ] as const,
      // Global (no server_id) marketplace search — distinct from the server-scoped `search` key to avoid cache collisions.
      global: (
        query: string,
        projectType?: string,
        offset = 0,
        loader?: string,
        sort = "relevance",
        gameVersion?: string,
        facets?: MarketplaceFacets,
      ) =>
        [
          "plugins",
          "marketplace",
          "global",
          query,
          projectType ?? "plugin",
          offset,
          loader ?? "all",
          sort,
          gameVersion ?? "all",
          facets,
        ] as const,
      project: (projectId: string) => ["plugins", "marketplace", "project", projectId] as const,
      projectVersions: (projectId: string, offset = 0) => ["plugins", "marketplace", "project-versions", projectId, offset] as const,
      versions: (serverId: string, projectId: string, offset = 0, branch?: string) =>
        ["plugins", "marketplace", "versions", serverId, projectId, offset, branch ?? null] as const,
    },
  },
  auth: {
    me: ["auth", "me"] as const,
    apiKeys: ["auth", "api-keys"] as const,
  },
  users: {
    all: ["users"] as const,
    list: () => ["users", "list"] as const,
    detail: (id: string) => ["users", "detail", id] as const,
  },
  monitoring: {
    metrics: (serverId?: string, branch?: string) =>
      branch && branch !== "main"
        ? ["monitoring", "metrics", serverId, branch] as const
        : ["monitoring", "metrics", serverId] as const,
  },
  health: {
    daemon: () => ["health", "daemon"] as const,
    dashboard: () => ["health", "dashboard"] as const,
    serverStatus: (serverId: string) => ["health", "status", serverId] as const,
  },
  operations: {
    list: (limit = 15) => ["operations", "list", limit] as const,
  },
  activity: {
    server: (serverId: string) => ["servers", "activity", serverId] as const,
  },
  console: {
    history: (serverId: string, branch?: string) =>
      ["console", "history", serverId, branch ?? "main"] as const,
    crashReports: (serverId: string) => ["console", "crash-reports", serverId] as const,
  },
  settings: {
    all: ["settings"] as const,
  },
  files: {
    all: ["files"] as const,
    list: (serverId: string, path: string, branch?: string) => ["files", "list", serverId, path, branch ?? null] as const,
    content: (serverId: string, path: string, branch?: string) => ["files", "content", serverId, path, branch ?? null] as const,
    logsList: (serverId: string, branch?: string) => ["files", "logs", "list", serverId, branch ?? null] as const,
    logsContent: (serverId: string, path: string, branch?: string) => ["files", "logs", "content", serverId, path, branch ?? null] as const,
    liveStateList: (serverId: string, path: string) => ["files", "live-state", "list", serverId, path] as const,
    liveStateContent: (serverId: string, path: string) => ["files", "live-state", "content", serverId, path] as const,
  },
  versioning: {
    branches: (serverId: string) => ["versioning", "branches", serverId] as const,
    commits: (serverId: string) => ["versioning", "commits", serverId] as const,
    commitsByBranch: (serverId: string, branchName: string) =>
      ["versioning", "commits", serverId, branchName] as const,
    tags: (serverId: string) => ["versioning", "tags", serverId] as const,
    refresh: (serverId: string) => ["versioning", "refresh", serverId] as const,
    settings: (serverId: string) => ["versioning", "settings", serverId] as const,
    liveChanges: (serverId: string, branchName: string) =>
      ["versioning", "live-changes", serverId, branchName] as const,
    diff: (serverId: string, fromRef: string, toRef: string) =>
      ["versioning", "diff", serverId, fromRef, toRef] as const,
    classCSnapshots: (serverId: string) => ["versioning", "class-c", "snapshots", serverId] as const,
    dynamicClassC: (serverId: string) => ["versioning", "class-c", "dynamic", serverId] as const,
    secrets: (serverId: string) => ["versioning", "secrets", serverId] as const,
    dataTemplates: (serverId: string) => ["versioning", "data-templates", serverId] as const,
    branchRuntime: (serverId: string, branchName: string) =>
      ["versioning", "branch-runtime", serverId, branchName] as const,
    branchConsole: (serverId: string, branchName: string) =>
      ["versioning", "branch-console", serverId, branchName] as const,
    branchActivity: (serverId: string, branchName: string) =>
      ["versioning", "branch-activity", serverId, branchName] as const,
    githubStatus: (serverId: string) =>
      ["versioning", "github", "status", serverId] as const,
    githubWebhookDeliveries: (serverId: string, limit = 50) =>
      ["versioning", "github", "webhook-deliveries", serverId, limit] as const,
  },
  exposure: {
    all: ["exposure"] as const,
    panel: () => ["exposure", "panel"] as const,
    agent: () => ["exposure", "agent"] as const,
    server: (serverId: string, branch?: string) =>
      ["exposure", "server", serverId, branch ?? "main"] as const,
    targets: (serverId: string, branch?: string) =>
      ["exposure", "targets", serverId, branch ?? "main"] as const,
    ports: (serverId: string) => ["exposure", "ports", serverId] as const,
  },
  p55: {
    curseforgeIntegration: () =>
      ["settings", "integrations", "curseforge"] as const,
    lecEntries: () => ["lec", "entries"] as const,
    cacheUsage: () => ["lec", "usage"] as const,
    serverSettings: (serverId: string) =>
      ["servers", "p55-settings", serverId] as const,
    upgrades: (serverId: string) =>
      ["servers", "upgrades", serverId] as const,
    upgradeDetail: (serverId: string, upgradeId: string) =>
      ["servers", "upgrades", serverId, upgradeId] as const,
  },
  software: {
    versions: (softwareType: string) => ["software", "versions", softwareType] as const,
  },
};

/**
 * Shared cache invalidation helper for server-mutating lifecycle operations
 * (Modpack install, Change Version / Safe Upgrade, Live Refresh, Rollback).
 */
export async function invalidateServerMutationQueries(
  client: QueryClient | null | undefined,
  serverId: string,
  branch?: string | null,
): Promise<void> {
  if (!client || !serverId) return;
  const tasks: Array<Promise<unknown>> = [
    client.invalidateQueries({ queryKey: queryKeys.servers.all }),
    client.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId) }),
    client.invalidateQueries({ queryKey: ["plugins", "list", serverId] }),
    client.invalidateQueries({ queryKey: queryKeys.versioning.branches(serverId) }),
    client.invalidateQueries({ queryKey: ["versioning", "branch-runtime", serverId] }),
    client.invalidateQueries({ queryKey: queryKeys.versioning.commits(serverId) }),
    client.invalidateQueries({ queryKey: queryKeys.versioning.refresh(serverId) }),
    client.invalidateQueries({ queryKey: ["versioning", "live-changes", serverId] }),
    client.invalidateQueries({ queryKey: queryKeys.files.all }),
    client.invalidateQueries({ queryKey: ["operations", "list"] }),
    client.invalidateQueries({ queryKey: queryKeys.p55.upgrades(serverId) }),
    client.invalidateQueries({ queryKey: queryKeys.p55.lecEntries() }),
    client.invalidateQueries({ queryKey: queryKeys.p55.cacheUsage() }),
    client.invalidateQueries({ queryKey: queryKeys.activity.server(serverId) }),
    client.invalidateQueries({ queryKey: queryKeys.backups.all }),
  ];

  if (branch && branch !== "main") {
    tasks.push(
      client.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId, branch) }),
      client.invalidateQueries({ queryKey: queryKeys.plugins.list(serverId, branch) }),
      client.invalidateQueries({
        queryKey: queryKeys.versioning.branchRuntime(serverId, branch),
      }),
      client.invalidateQueries({
        queryKey: queryKeys.versioning.liveChanges(serverId, branch),
      }),
    );
  }

  await Promise.all(tasks);
}

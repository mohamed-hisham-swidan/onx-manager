import { useDeferredValue, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useServersList } from "@/server_manager/hooks/useServers";
import {
  usePluginsList,
  useEnablePlugin,
  useDisablePlugin,
  useUninstallPlugin,
  useUploadPluginOrMod,
} from "@/server_manager/hooks/usePlugins";
import { useFleetPermissions } from "@/server_manager/components/servers/serversUtils";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { getServerCapabilities } from "@/server_manager/utils/serverCapabilities";
import { PageHeader } from "@/components/ui/PageHeader";
import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";
import { FullAreaDropOverlay } from "@/components/ui/FullAreaDropOverlay";
import { SearchInput } from "@/components/ui/SearchInput";
import { EmptyState, ErrorState } from "@/components/ui/States";
import { TableSkeleton } from "@/components/Skeleton";
import { ViewModeToggle } from "@/components/ui/ViewModeToggle";
import { RescanInstalledAddonsButton } from "@/server_manager/components/addons/RescanInstalledAddonsButton";
import { AddonBranchBanner } from "@/server_manager/components/addons/AddonBranchBanner";
import { useAddonBranchActions } from "@/server_manager/components/addons/useAddonBranchActions";
import { useServerActiveOperation } from "@/operations/hooks/useServerActiveOperation";
import {
  InstalledAddon,
  InstalledAddonToggle,
  InstalledAddonUninstall,
  InstalledAddonsCollection,
} from "@/server_manager/components/addons/InstalledAddonsCollection";
import {
  isInstalledAddonEnabled,
  useInstalledAddonViewMode,
} from "@/server_manager/components/addons/installedAddonState";
import { toast } from "@/stores/toastStore";
import { createAuthenticatedApi } from "@/services/api";
import { useLastUsedServerStore } from "@/stores/lastUsedServerStore";
import type { PluginResponse } from "@/types";

const PAGE_SIZE = 15;
const VIEW_MODE_STORAGE_KEY = "onx_plugins_view_mode";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "Action failed";
}

export interface ParsedPluginMetadata {
  title: string;
  version: string;
  author: string;
  loaders: string[];
}

function formatPluginTitle(raw: string): string {
  if (!raw) return "";
  const parts = raw.split(/[-_]+/).filter(Boolean);
  if (parts.length === 0) return raw;
  return parts
    .map((p) => {
      const lower = p.toLowerCase();
      if (lower === "veinminer") return "VeinMiner";
      if (lower === "viaversion") return "ViaVersion";
      if (lower === "worldedit") return "WorldEdit";
      if (lower === "worldguard") return "WorldGuard";
      if (lower === "essentialsx") return "EssentialsX";
      // If already mixed case (e.g. McMMO, ViaBackwards), preserve
      if (p !== lower && p !== p.toUpperCase()) {
        return p;
      }
      if (p === lower) {
        return p.charAt(0).toUpperCase() + p.slice(1);
      }
      return p;
    })
    .join(" ");
}

// eslint-disable-next-line react-refresh/only-export-components
export function parsePluginMetadata(plugin: PluginResponse): ParsedPluginMetadata {
  const rawName = plugin.name?.trim() || "";
  const rawFilename = plugin.filename || (plugin as { file_name?: string | null }).file_name || "";
  const isSemverLike = /^v?\d+(\.\d+)+/i.test(rawName);
  const endsWithJar = /\.jar(?:\.disabled)?$/i.test(rawName);
  const isSuspiciousName = !rawName || isSemverLike || endsWithJar;

  let title = rawName;
  let version = plugin.version || "";

  if (isSuspiciousName && rawFilename) {
    let clean = rawFilename.replace(/\.disabled$/i, "").replace(/\.jar$/i, "");
    clean = clean.replace(/[-_](spigot|paper|purpur|bukkit|fabric|forge)$/i, "");
    const match = clean.match(/^(.*?)[-_+ ]v?(\d+(?:\.\d+)*(?:-[\w.]+)?)$/i);
    if (match) {
      title = formatPluginTitle(match[1]);
      if (!version || version === "unknown") {
        version = match[2];
      }
    } else {
      title = formatPluginTitle(clean);
    }
  } else if (isSuspiciousName && !rawFilename) {
    if (endsWithJar) {
      let clean = rawName.replace(/\.disabled$/i, "").replace(/\.jar$/i, "");
      clean = clean.replace(/[-_](spigot|paper|purpur|bukkit|fabric|forge)$/i, "");
      const match = clean.match(/^(.*?)[-_+ ]v?(\d+(?:\.\d+)*(?:-[\w.]+)?)$/i);
      if (match) {
        title = formatPluginTitle(match[1]);
        if (!version || version === "unknown") version = match[2];
      } else {
        title = formatPluginTitle(clean);
      }
    } else if (isSemverLike) {
      title = `Plugin ${rawName}`;
      if (!version || version === "unknown") version = rawName;
    }
  }

  // Ensure title is never empty or bare semver
  if (!title || /^v?\d+(\.\d+)+$/i.test(title)) {
    title = rawFilename
      ? formatPluginTitle(rawFilename.replace(/\.disabled$/i, "").replace(/\.jar$/i, ""))
      : "Unnamed Plugin";
  }

  const author = plugin.author?.trim() || "";

  // Derive loaders
  const loaders: string[] = [];
  if (plugin.loader) {
    loaders.push(plugin.loader.charAt(0).toUpperCase() + plugin.loader.slice(1));
  }
  const searchStr = `${rawFilename} ${rawName}`.toLowerCase();
  if (searchStr.includes("paper") && !loaders.some((l) => l.toLowerCase() === "paper")) {
    loaders.push("Paper");
  }
  if (searchStr.includes("purpur") && !loaders.some((l) => l.toLowerCase() === "purpur")) {
    loaders.push("Purpur");
  }
  if (searchStr.includes("spigot") && !loaders.some((l) => l.toLowerCase() === "spigot")) {
    loaders.push("Spigot");
  }
  if (searchStr.includes("bukkit") && !loaders.some((l) => l.toLowerCase() === "bukkit")) {
    loaders.push("Bukkit");
  }

  return {
    title,
    version,
    author,
    loaders,
  };
}

function SourceBadge({ plugin }: { plugin: PluginResponse }) {
  if (plugin.source === "modrinth") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-accent-primary/20 px-2 py-0.5 text-xs font-medium text-accent-primary border border-accent-primary/30">
        <Icon name="external" size={12} />
        Marketplace
      </span>
    );
  }
  if (plugin.source === "detected") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-surface-page px-2 py-0.5 text-xs font-medium text-text-secondary border border-border-default">
        Detected on disk
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 rounded-full bg-status-warning-bg px-2 py-0.5 text-xs font-medium text-status-warning border border-status-warning/30">
      Manual
    </span>
  );
}

export function PluginListPage() {
  const { serverId: routeServerId } = useParams<{ serverId: string }>();
  const navigate = useNavigate();
  const { data: servers } = useServersList();
  const lastUsedServerId = useLastUsedServerStore((s) => s.lastUsedServerId);
  const [touched, setTouched] = useState(false);
  const [selectedServerId, setSelectedServerId] = useState("");
  const [currentPage, setCurrentPage] = useState(1);
  const [searchQuery, setSearchQuery] = useState("");
  const [viewMode, setViewMode] = useInstalledAddonViewMode(VIEW_MODE_STORAGE_KEY);

  const pluginServers = useMemo(
    () => (servers ?? []).filter((s) => getServerCapabilities(s.server_type).supportsPlugins),
    [servers],
  );

  const effectiveServerId = routeServerId
    ? routeServerId
    : touched
      ? selectedServerId
      : lastUsedServerId && pluginServers.some((s) => s.server_id === lastUsedServerId)
        ? lastUsedServerId
        : selectedServerId;

  const activeServer = servers?.find((s) => s.server_id === effectiveServerId);
  const activeServerType = activeServer?.server_type;
  const capabilities = getServerCapabilities(activeServerType);
  const isNonPluginServer = Boolean(activeServerType) && !capabilities.supportsPlugins;

  const branchCtx = useServerBranchContext();
  const gitBacked = Boolean(branchCtx?.gitBacked);
  const activeBranch = gitBacked ? branchCtx?.branch : undefined;
  const isMainProtected = Boolean(
    gitBacked && activeBranch === "main" && branchCtx?.isMainProtected === true,
  );
  const isWorkingBranch = Boolean(gitBacked && activeBranch && activeBranch !== "main");

  const {
    firstWorkingBranch,
    quickBranchName,
    setQuickBranchName,
    createBranchMutation,
    commitMutation: commitLockfileMutation,
  } = useAddonBranchActions({
    serverId: effectiveServerId,
    activeBranch,
    gitBacked,
    kindLabel: "plugin",
    commitMessage: "Update branch plugins lockfile",
  });
  const { isServerLocked } = useServerActiveOperation(effectiveServerId);

  const { data: plugins, isLoading, error } = usePluginsList(
    isNonPluginServer ? "" : effectiveServerId,
    activeBranch,
  );
  const enablePlugin = useEnablePlugin(effectiveServerId, activeBranch);
  const disablePlugin = useDisablePlugin(effectiveServerId, activeBranch);
  const uninstallPlugin = useUninstallPlugin(effectiveServerId, activeBranch);
  const uploadPlugin = useUploadPluginOrMod(effectiveServerId, activeBranch);
  const permissions = useFleetPermissions();
  const canManagePlugins = Boolean(effectiveServerId && permissions.canManagePlugins(effectiveServerId));
  const canDropUploadJar = Boolean(
    effectiveServerId && canManagePlugins && !isMainProtected && !isNonPluginServer,
  );
  const jarInputRef = useRef<HTMLInputElement>(null);
  const [uploadBatchState, setUploadBatchState] = useState<{
    current: number;
    total: number;
    fileName: string;
  } | null>(null);
  const hasUncommitted = Boolean(
    gitBacked && !isMainProtected &&
      (plugins?.some((p) => p.is_committed === false) ||
        Boolean((plugins as { __hasUncommitted?: boolean } | undefined)?.__hasUncommitted)),
  );

  const deferredSearchQuery = useDeferredValue(searchQuery);

  const indexedPlugins = useMemo(
    () =>
      (plugins ?? []).map((plugin) => {
        const meta = parsePluginMetadata(plugin);
        const filename =
          plugin.filename || (plugin as { file_name?: string | null }).file_name || "";
        const haystack = [
          plugin.name,
          meta.title,
          plugin.description,
          filename,
          plugin.author,
          meta.author,
          plugin.plugin_id,
          plugin.mod_id,
        ]
          .filter(Boolean)
          .join("\0")
          .toLowerCase();
        return { plugin, meta, filename, haystack };
      }),
    [plugins],
  );

  const filteredPlugins = useMemo(() => {
    const q = deferredSearchQuery.trim().toLowerCase();
    return q ? indexedPlugins.filter((entry) => entry.haystack.includes(q)) : indexedPlugins;
  }, [indexedPlugins, deferredSearchQuery]);

  const paginatedPlugins = useMemo(() => {
    if (filteredPlugins.length <= PAGE_SIZE) return filteredPlugins;
    const startIdx = (currentPage - 1) * PAGE_SIZE;
    return filteredPlugins.slice(startIdx, startIdx + PAGE_SIZE);
  }, [filteredPlugins, currentPage]);

  function handleServerChange(e: React.ChangeEvent<HTMLSelectElement>) {
    setTouched(true);
    setSelectedServerId(e.target.value);
    setCurrentPage(1);
  }

  function handleInstall() {
    if (!canManagePlugins || isMainProtected) return;
    if (routeServerId) {
      const branchQuery =
        isWorkingBranch && activeBranch ? `?branch=${encodeURIComponent(activeBranch)}` : "";
      navigate(`/servers/${encodeURIComponent(effectiveServerId)}/plugins/marketplace${branchQuery}`);
      return;
    }
    const branchSuffix = isWorkingBranch && activeBranch ? `&branch=${encodeURIComponent(activeBranch)}` : "";
    navigate(`/marketplace?server=${encodeURIComponent(effectiveServerId)}${branchSuffix}`);
  }

  const api = useMemo(() => createAuthenticatedApi(), []);

  async function handleOpenConfig(plugin: PluginResponse, title: string, filename: string) {
    if (!effectiveServerId) return;
    const filenameStem = filename
      ? filename.replace(/\.disabled$/i, "").replace(/\.jar$/i, "")
      : "";
    const candidates = Array.from(
      new Set(
        [plugin.mod_id, plugin.name, title, filenameStem].filter(
          (value): value is string => Boolean(value),
        ),
      ),
    );
    try {
      const res = await api.resolveAddonConfig(effectiveServerId, {
        addon_kind: "plugin",
        candidates,
        branch: activeBranch,
      });
      if (res.status === "found" || res.status === "imported") {
        if (res.status === "imported" && (res.imported_files ?? 0) > 0) {
          toast(
            "info",
            "Config imported",
            `Imported ${res.imported_files} generated config file(s) into ${activeBranch ?? "working branch"}`,
          );
        }
        if (!res.path) {
          toast("info", "Config", res.message ?? "No config files found.");
          return;
        }
        const params: string[] = [`path=${encodeURIComponent(res.path)}`];
        if (res.file) params.push(`file=${encodeURIComponent(res.file)}`);
        if (res.highlight) params.push(`highlight=${encodeURIComponent(res.highlight)}`);
        if (isWorkingBranch && activeBranch) {
          params.push(`branch=${encodeURIComponent(activeBranch)}`);
        }
        navigate(
          `/servers/${encodeURIComponent(effectiveServerId)}/files?${params.join("&")}`,
        );
        return;
      }
      if (res.status === "protected_branch") {
        toast(
          "info",
          "Config is on the live server",
          res.message ??
            "Config was generated on the live server. Switch to a branch or unprotect main to import and edit it.",
        );
        return;
      }
      toast(
        "info",
        "No config yet",
        res.message ?? "No config files yet — start the server once to generate them.",
      );
    } catch (err) {
      toast("error", "Config unavailable", errorMessage(err));
    }
  }

  function handleReveal(plugin: PluginResponse, filename: string) {
    if (!effectiveServerId || !filename) return;
    const branchSuffix =
      isWorkingBranch && activeBranch ? `&branch=${encodeURIComponent(activeBranch)}` : "";
    if (gitBacked && plugin.is_committed !== false) {
      toast("info", "Tracked in lockfile", `${filename} is tracked in onx-jars.lock.json`);
      navigate(
        `/servers/${encodeURIComponent(effectiveServerId)}/files?highlight=onx-jars.lock.json${branchSuffix}`,
      );
      return;
    }
    navigate(
      `/servers/${encodeURIComponent(effectiveServerId)}/files?path=plugins&highlight=${encodeURIComponent(filename)}${branchSuffix}`,
    );
  }

  function handleToggle(plugin: PluginResponse) {
    const isEnabled = isInstalledAddonEnabled(plugin);
    const mutation = isEnabled ? disablePlugin : enablePlugin;
    const nextStatus = isEnabled ? "disabled" : "enabled";
    mutation.mutate(plugin.plugin_id, {
      onSuccess: () =>
        toast(
          "success",
          `Plugin ${nextStatus}`,
          `"${plugin.name}" is ${nextStatus}. Restart the server to apply.`,
        ),
      onError: (err) =>
        toast("error", isEnabled ? "Disable failed" : "Enable failed", errorMessage(err)),
    });
  }

  function handleUninstall(plugin: PluginResponse) {
    if (isMainProtected) return;
    uninstallPlugin.mutate(plugin.plugin_id, {
      onSuccess: () =>
        toast(
          "success",
          "Removal requested",
          `"${plugin.name}" will be removed on the next server restart.`,
        ),
      onError: (err) => toast("error", "Remove failed", errorMessage(err)),
    });
  }

  async function handleJarFiles(files: File[]) {
    if (!effectiveServerId || files.length === 0) return;
    if (isMainProtected) {
      toast("error", "Branch protected", "Switch to a working branch before uploading plugins.");
      return;
    }
    if (!canManagePlugins) return;

    const jarFiles: File[] = [];
    for (const file of files) {
      if (file.name.toLowerCase().endsWith(".jar")) {
        jarFiles.push(file);
      } else {
        toast(
          "error",
          "Invalid file type",
          `"${file.name}" is not a .jar file. Drop valid Minecraft plugin .jar files here.`,
        );
      }
    }
    if (jarFiles.length === 0) return;

    try {
      for (let i = 0; i < jarFiles.length; i++) {
        const file = jarFiles[i];
        setUploadBatchState({ current: i + 1, total: jarFiles.length, fileName: file.name });
        try {
          const res = await uploadPlugin.mutateAsync(file);
          const installedName = typeof res?.name === "string" && res.name ? res.name : file.name;
          toast(
            "success",
            "Plugin uploaded",
            isWorkingBranch && activeBranch
              ? `Validated & staged "${installedName}" on branch "${activeBranch}".`
              : `Validated & installed "${installedName}".`,
          );
        } catch (err) {
          toast("error", `Failed to upload ${file.name}`, errorMessage(err));
        }
      }
    } finally {
      setUploadBatchState(null);
    }
  }

  const isUploadDisabled = !canDropUploadJar || uploadBatchState !== null;

  return (
    <FullAreaDropOverlay
      scope="window"
      onDropFiles={(files) => void handleJarFiles(files)}
      disabled={isUploadDisabled}
      title="Drop .jar plugins to upload"
      description={isWorkingBranch && activeBranch ? `Install on branch "${activeBranch}".` : ""}
      className="space-y-6"
    >
      <input
        type="file"
        accept=".jar"
        multiple
        ref={jarInputRef}
        aria-label="Upload plugin JAR"
        disabled={isUploadDisabled}
        className="hidden"
        onChange={(e) => {
          const selected = e.target.files ? Array.from(e.target.files) : [];
          if (selected.length > 0) void handleJarFiles(selected);
          e.target.value = "";
        }}
      />

      <PageHeader
        title="Plugins"
        description={
          gitBacked && activeBranch
            ? `Manage plugins for branch "${activeBranch}"`
            : "Manage plugins for your servers"
        }
        icon="plugin"
        actions={
          effectiveServerId ? (
            <div className="flex flex-wrap items-center gap-2">
              {!isNonPluginServer && canManagePlugins && (
                <Button
                  type="button"
                  variant="secondary"
                  icon="upload"
                  data-testid="plugins-upload-jar-btn"
                  disabled={isUploadDisabled}
                  onClick={() => jarInputRef.current?.click()}
                >
                  Upload .jar
                </Button>
              )}
              {!isNonPluginServer && (
                <Button
                  type="button"
                  icon="store"
                  disabled={isMainProtected || !canManagePlugins}
                  onClick={handleInstall}
                >
                  Browse Marketplace
                </Button>
              )}
            </div>
          ) : undefined
        }
      />

      {!isUploadDisabled && (
        <p className="text-xs text-text-muted">Drop .jar plugins anywhere on this page to upload.</p>
      )}

      {uploadBatchState && (
        <div
          data-testid="plugins-upload-progress"
          className="flex flex-col gap-1.5 rounded-xl border border-border-subtle bg-surface-muted px-4 py-2.5 text-xs"
        >
          <div className="flex items-center justify-between gap-2 text-text-secondary">
            <span className="truncate font-medium">
              Validating &amp; uploading {uploadBatchState.current} of {uploadBatchState.total}: {uploadBatchState.fileName}
            </span>
            <span className="font-mono tabular-nums text-text-muted shrink-0">
              {Math.round((uploadBatchState.current / uploadBatchState.total) * 100)}%
            </span>
          </div>
          <div className="h-1.5 w-full overflow-hidden rounded-full bg-surface-card">
            <div
              className="h-full rounded-full bg-accent-primary transition-all duration-200"
              style={{
                width: `${Math.min(100, Math.round((uploadBatchState.current / uploadBatchState.total) * 100))}%`,
              }}
            />
          </div>
        </div>
      )}

      <AddonBranchBanner
        testIds={{
          protected: "plugins-main-protected-banner",
          switchBranch: "plugins-switch-working-branch-btn",
          createBranch: "plugins-create-working-branch-btn",
          uncommitted: "plugins-uncommitted-banner",
          commit: "plugins-commit-btn",
        }}
        isMainProtected={isMainProtected && Boolean(effectiveServerId)}
        protectedDescription="Plugin installs, toggles, and removals cannot mutate main directly. Switch to or create a working branch to edit plugins, then merge via Git & Versioning."
        firstWorkingBranch={firstWorkingBranch}
        onSwitchToWorkingBranch={() => branchCtx?.setBranch(firstWorkingBranch!)}
        showCreateBranchControls
        quickBranchName={quickBranchName}
        onQuickBranchNameChange={setQuickBranchName}
        onCreateWorkingBranch={() => createBranchMutation.mutate(quickBranchName.trim())}
        isCreatingBranch={createBranchMutation.isPending}
        quickBranchPlaceholder="plugin-test"
        hasUncommitted={hasUncommitted && Boolean(effectiveServerId)}
        activeBranch={activeBranch}
        onCommit={() => commitLockfileMutation.mutate()}
        isCommitting={commitLockfileMutation.isPending}
        commitDisabled={!canManagePlugins || isServerLocked}
      />

      {!routeServerId && (
        <div className="max-w-xs">
          <label className="sr-only" htmlFor="plugin-server-select">
            Choose a server
          </label>
          <select
            id="plugin-server-select"
            value={effectiveServerId}
            onChange={handleServerChange}
            className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-accent-primary focus:outline-none focus:ring-1 focus:ring-accent-primary"
          >
            <option value="">Select a server...</option>
            {pluginServers.map((s) => (
              <option key={s.server_id} value={s.server_id}>
                {s.name}
              </option>
            ))}
          </select>
        </div>
      )}

      {effectiveServerId && !isNonPluginServer && (
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border-subtle pb-3">
          <div>
            <h2 className="flex items-center gap-2 text-base font-semibold text-text-primary">
              <span>Installed Plugins</span>
              {plugins && (
                <span className="rounded-full bg-surface-elevated px-1.5 py-0.2 text-[10px] font-mono text-text-secondary border border-border-subtle">
                  {plugins.length}
                </span>
              )}
            </h2>
            <p className="text-xs text-text-muted">Enabled on disk does not confirm loading at runtime.</p>
          </div>

          {/* Controls: Search & ViewMode */}
          <div className="flex flex-wrap items-center gap-2">
            {canManagePlugins && activeServer?.mode === "simple" && !gitBacked && !isServerLocked && (
              <RescanInstalledAddonsButton
                key={effectiveServerId}
                serverId={effectiveServerId}
                disabled={isMainProtected}
              />
            )}
            {searchQuery.trim() && plugins && (
              <span
                data-testid="plugins-search-count"
                className="text-xs font-medium text-text-muted tabular-nums"
              >
                Showing {filteredPlugins.length} of {plugins.length}
              </span>
            )}
            <SearchInput
              size="sm"
              value={searchQuery}
              onChange={(val) => {
                setSearchQuery(val);
                setCurrentPage(1);
              }}
              onClear={() => setCurrentPage(1)}
              placeholder="Filter installed plugins..."
              aria-label="Filter installed plugins"
              clearAriaLabel="Clear filter"
              containerClassName="min-w-[200px] sm:min-w-[260px]"
              inputClassName="h-8.5"
            />

            <ViewModeToggle
              mode={viewMode}
              onChange={setViewMode}
              storageKey={VIEW_MODE_STORAGE_KEY}
            />
          </div>
        </div>
      )}

      {!effectiveServerId ? (
        <EmptyState
          icon="plugin"
          title="Select a server"
          description="Choose a server above to view its plugins."
        />
      ) : isNonPluginServer ? (
        <div
          data-testid="non-plugin-server-guard"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-status-info-border bg-status-info-bg px-4 py-4 text-sm text-text-primary"
        >
          <div className="flex items-center gap-2.5">
            <Icon name="info" size={18} className="shrink-0 text-status-info" />
            <span>
              {capabilities.supportsMods ? (
                <>
                  This server runs <span className="font-semibold">{activeServerType}</span>, which
                  supports mods instead of Bukkit/Paper plugins.
                </>
              ) : (
                <>
                  This server runs <span className="font-semibold">{activeServerType}</span>, which
                  does not support plugins or mods.
                </>
              )}
            </span>
          </div>
          {capabilities.supportsMods && (
            <Link
              to={`/servers/${encodeURIComponent(effectiveServerId)}/mods${
                isWorkingBranch && activeBranch ? `?branch=${encodeURIComponent(activeBranch)}` : ""
              }`}
              className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3.5 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover transition-colors"
            >
              <Icon name="plugin" size={14} />
              Manage Mods
            </Link>
          )}
        </div>
      ) : isLoading ? (
        <TableSkeleton rows={4} cols={4} />
      ) : error ? (
        <ErrorState message={error instanceof Error ? error.message : "Failed to load plugins"} />
      ) : plugins && plugins.length > 0 ? (
        filteredPlugins.length === 0 ? (
          <EmptyState
            icon="search"
            title="No matching plugins"
            description={`No installed plugins matched "${searchQuery.trim()}".`}
            action={{
              label: "Clear Filter",
              onClick: () => {
                setSearchQuery("");
                setCurrentPage(1);
              },
            }}
          />
        ) : (
          <InstalledAddonsCollection
            mode={viewMode}
            label="Installed plugins"
            columns={["Name", "Version", "Author"]}
            totalItems={filteredPlugins.length}
            page={currentPage}
            pageSize={PAGE_SIZE}
            onPageChange={setCurrentPage}
          >
            {paginatedPlugins.map(({ plugin, meta, filename }) => {
              const isList = viewMode === "list";
              const isEnabled = isInstalledAddonEnabled(plugin);
              const hasVersion = meta.version && meta.version !== "unknown";
              const version = hasVersion ? (
                <span
                  className="font-mono text-xs text-text-muted"
                  title={isWorkingBranch && plugin.checksum ? `sha256:${plugin.checksum}` : undefined}
                >
                  v{meta.version}
                </span>
              ) : isList ? (
                <span className="text-text-muted opacity-50">unknown</span>
              ) : null;

              return (
                <InstalledAddon
                  key={plugin.plugin_id}
                  onReveal={() => handleReveal(plugin, filename)}
                  mode={viewMode}
                  title={meta.title}
                  description={plugin.description}
                  filename={filename}
                  icon={plugin.icon_url ? (
                    <img
                      src={plugin.icon_url}
                      alt={`${plugin.name} icon`}
                      className="h-10 w-10 shrink-0 rounded-lg border border-border-subtle bg-surface-page object-cover"
                    />
                  ) : (
                    <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-border-subtle bg-surface-page text-sm font-bold text-text-muted select-none">
                      {isList ? <Icon name="plugin" size={24} /> : meta.title.slice(0, 2).toUpperCase()}
                    </div>
                  )}
                  badges={
                    <>
                      {isList && <SourceBadge plugin={plugin} />}
                      {isWorkingBranch && plugin.is_committed === false && (
                        <span
                          data-testid={`plugin-commit-badge-${plugin.plugin_id}`}
                          className="inline-flex items-center rounded-full border border-status-warning-border bg-status-warning-bg px-2 py-0.5 text-[10px] font-medium text-status-warning"
                        >
                          Uncommitted
                        </span>
                      )}
                    </>
                  }
                  metadata={[
                    version,
                  plugin.author && plugin.author.length > 45 ? (
                    <details className="max-w-full wrap-anywhere" onClick={(event) => event.stopPropagation()}>
                      <summary className="cursor-pointer text-text-accent">Authors · {plugin.author.slice(0, 32)}…</summary>
                      {plugin.author}
                    </details>
                  ) : isList ? plugin.author || "—" : plugin.author ? `by ${plugin.author}` : null,
                  ]}
                  status={
                    <div className="flex flex-wrap items-center gap-2">
                      {isList && (
                        <span
                          className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium ${
                            isEnabled
                              ? "border-status-success/30 bg-status-success-bg text-status-success"
                              : "border-border-default bg-surface-page text-text-muted"
                          }`}
                        >
                          <span aria-hidden="true" className="mr-1.5 h-1.5 w-1.5 rounded-full bg-current opacity-70" />
                          {plugin.status}
                        </span>
                      )}
                      <InstalledAddonToggle
                        name={plugin.name}
                        enabled={isEnabled}
                        disabled={isMainProtected || !canManagePlugins || disablePlugin.isPending || enablePlugin.isPending}
                        onToggle={() => handleToggle(plugin)}
                      />
                    </div>
                  }
                  actions={
                    <>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleOpenConfig(plugin, meta.title, filename);
                        }}
                        className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-border-subtle bg-surface-elevated px-2.5 py-1 text-xs font-medium text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary"
                        title={`Configure ${meta.title}`}
                      >
                        <Icon name="settings" size={13} />
                        <span>Config</span>
                      </button>
                      <InstalledAddonUninstall
                        name={plugin.name}
                        disabled={isMainProtected || !canManagePlugins || uninstallPlugin.isPending}
                        iconOnly={isList}
                        onUninstall={() => handleUninstall(plugin)}
                      />
                    </>
                  }
                />
              );
            })}
          </InstalledAddonsCollection>
        )
      ) : (
        <EmptyState
          icon="plugin"
          title="No plugins installed"
          description="Install a plugin from the marketplace, or drop a .jar file directly into the server's plugins/ folder — it will appear here automatically."
        />
      )}

    </FullAreaDropOverlay>
  );
}

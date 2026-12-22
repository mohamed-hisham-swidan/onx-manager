import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import * as pluginHooks from "@/server_manager/hooks/usePlugins";
import {
  MARKETPLACE_PAGE_SIZE,
  useMarketplaceSearch,
  useMarketplaceSearchGlobal,
} from "@/server_manager/hooks/usePlugins";
import * as serverHooks from "@/server_manager/hooks/useServers";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { Pagination } from "@/components/ui/Pagination";
import { PageHeader } from "@/components/ui/PageHeader";
import { FilterPopover } from "@/components/ui/FilterPopover";
import { Icon } from "@/components/ui/Icon";
import { SearchInput } from "@/components/ui/SearchInput";
import { EmptyState, ErrorState, Skeleton } from "@/components/ui/States";
import { ViewModeToggle } from "@/components/ui/ViewModeToggle";
import {
  WINDOWS_DEFERRED_MESSAGE,
  WindowsDeferredHint,
  WindowsDeferredLockedNotice,
} from "@/components/ui/WindowsDeferredHint";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import { InstallModal } from "@/server_manager/components/InstallModal";
import { ModpackVersionModal } from "@/server_manager/components/ModpackVersionModal";
import { ProjectCard } from "@/server_manager/components/ProjectCard";
import { getLoaderDisplay } from "@/server_manager/utils/compatibility";
import { findInstalledAddon } from "@/server_manager/utils/installedAddons";
import { getServerCapabilities } from "@/server_manager/utils/serverCapabilities";
import { useLastUsedServerStore } from "@/stores/lastUsedServerStore";
import type { ServerResponse } from "@/server_manager/types";
import type {
  MarketplaceSortOption,
  PluginResponse,
  PluginSearchResultResponse,
} from "@/types";

const CATEGORIES = ["adventure", "decoration", "economy", "magic", "management", "optimization", "technology", "utility", "worldgen"];

const PLUGIN_LOADER_OPTIONS = [
  "paper",
  "purpur",
  "spigot",
  "bukkit",
  "folia",
  "velocity",
  "bungeecord",
  "waterfall",
  "minestom",
] as const;

const MOD_LOADER_OPTIONS = ["fabric", "neoforge", "forge", "quilt"] as const;

const SORT_OPTIONS: { value: MarketplaceSortOption; label: string }[] = [
  { value: "relevance", label: "Relevance" },
  { value: "downloads", label: "Downloads" },
  { value: "updated", label: "Recently Updated" },
  { value: "newest", label: "Newest" },
  { value: "follows", label: "Most Followed" },
];

const COMMON_MC_VERSIONS = [
  "26.3",
  "26.2",
  "26.1.2",
  "26.1.1",
  "26.1",
  "1.21.11",
  "1.21.10",
  "1.21.9",
  "1.21.8",
  "1.21.7",
  "1.21.6",
  "1.21.5",
  "1.21.4",
  "1.21.1",
  "1.20.4",
  "1.20.1",
  "1.19.4",
  "1.18.2",
  "1.16.5",
  "1.12.2",
] as const;

function useSafeMinecraftVersions(): string[] | undefined {
  const fn = (pluginHooks as Record<string, unknown>).useMinecraftVersions;
  const hook =
    typeof fn === "function"
      ? (fn as () => { data?: string[] })
      : () => ({ data: undefined });
  return hook()?.data;
}

function MinecraftVersionOptions({ selected, server }: { selected: string; server?: string }) {
  const versions = useSafeMinecraftVersions();
  const options = new Set<string>();
  if (selected.trim()) options.add(selected.trim());
  if (server?.trim()) options.add(server.trim());
  for (const version of versions?.length ? versions : COMMON_MC_VERSIONS) {
    const value = version.trim();
    if (value) options.add(value);
  }
  return Array.from(options, (mc) => <option key={mc} value={mc}>MC {mc}</option>);
}

function useSafeServersList(): ServerResponse[] | undefined {
  const fn = (serverHooks as Record<string, unknown>).useServersList;
  const hook =
    typeof fn === "function"
      ? (fn as () => { data?: ServerResponse[] })
      : () => ({ data: undefined });
  return hook()?.data;
}

function useSafePluginsList(serverId: string, branch?: string): PluginResponse[] | undefined {
  const fn = (pluginHooks as Record<string, unknown>).usePluginsList;
  const hook =
    typeof fn === "function"
      ? (fn as (sid: string, br?: string) => { data?: PluginResponse[] })
      : () => ({ data: undefined });
  return hook(serverId, branch)?.data;
}

export interface PluginMarketplacePageProps {
  lockedProjectType?: "plugin" | "mod";
}

let lastResults: { key: string; y: number; pane: number } | null = null;

export function PluginMarketplacePage({ lockedProjectType }: PluginMarketplacePageProps = {}) {
  const navigate = useNavigate();
  const location = useLocation();
  const { serverId: routeServerId } = useParams<{ serverId: string }>();
  const [searchParams, setSearchParams] = useSearchParams();
  const urlServerId = searchParams.get("server") ?? searchParams.get("serverId") ?? "";
  const isInServerShell = Boolean(routeServerId);
  const serverId = routeServerId || urlServerId;
  const branchCtx = useServerBranchContext();
  const urlBranch =
    searchParams.get("branch") ??
    (branchCtx?.gitBacked && branchCtx.branch !== "main" ? branchCtx.branch : undefined);
  const urlQuery = searchParams.get("q") ?? "";
  const rawTypeParam = searchParams.get("type");
  const urlLoader = searchParams.get("loader") ?? "";
  const urlMc = searchParams.get("mc") ?? "";
  const rawSort = (searchParams.get("sort") ?? "relevance") as MarketplaceSortOption;
  const urlSort: MarketplaceSortOption = SORT_OPTIONS.some((o) => o.value === rawSort)
    ? rawSort
    : "relevance";
  const compatibleOnly = Boolean(serverId) && searchParams.get("compat") !== "0";

  const servers = useSafeServersList();
  const lastUsedServerId = useLastUsedServerStore((s) => s.lastUsedServerId);
  const scopedServer = useMemo(
    () => (serverId ? servers?.find((s) => s.server_id === serverId) : undefined),
    [servers, serverId],
  );
  const scopedCaps = useMemo(
    () => (scopedServer ? getServerCapabilities(scopedServer.server_type) : null),
    [scopedServer],
  );
  const isProjectTypeLocked = Boolean(
    lockedProjectType ||
      isInServerShell ||
      (serverId && scopedCaps && scopedCaps.supportsMods !== scopedCaps.supportsPlugins),
  );

  const projectType: "plugin" | "mod" | "modpack" = useMemo(() => {
    if (lockedProjectType) {
      return lockedProjectType;
    }
    if (scopedCaps) {
      if (scopedCaps.supportsMods && !scopedCaps.supportsPlugins) {
        return "mod";
      }
      if (scopedCaps.supportsPlugins && !scopedCaps.supportsMods) {
        return "plugin";
      }
    }
    if (rawTypeParam === "mod" || rawTypeParam === "plugin" || rawTypeParam === "modpack") {
      return rawTypeParam;
    }
    return "plugin";
  }, [lockedProjectType, scopedCaps, rawTypeParam]);

  const [viewMode, setViewMode] = useState<"grid" | "list">(() => {
    try {
      const saved = localStorage.getItem("onx_marketplace_view_mode");
      if (saved === "grid" || saved === "list") return saved;
    } catch {
      // ignore
    }
    return "grid";
  });

  const [query, setQuery] = useState(urlQuery);
  const lastPushedQueryRef = useRef<string | null>(urlQuery);

  // Sync external URL ?q= changes (e.g. Back/Forward navigation) without clobbering active typing
  useEffect(() => {
    if (lastPushedQueryRef.current === urlQuery) {
      lastPushedQueryRef.current = null;
      return;
    }
    lastPushedQueryRef.current = null;
    setQuery(urlQuery);
  }, [urlQuery]);

  const submitted = urlQuery;

  // Debounce live search input updates into ?q=
  useEffect(() => {
    const trimmed = query.trim();
    if (trimmed === urlQuery) return;
    const timer = setTimeout(() => {
      lastPushedQueryRef.current = trimmed;
      setSearchParams(
        (prev) => {
          const nextParams = new URLSearchParams(prev);
          if (trimmed) {
            nextParams.set("q", trimmed);
          } else {
            nextParams.delete("q");
          }
          nextParams.delete("page");
          return nextParams;
        },
        { replace: true },
      );
    }, 350);
    return () => clearTimeout(timer);
  }, [query, urlQuery, setSearchParams]);

  const stateProject = (location.state as { selectedProject?: PluginSearchResultResponse })
    ?.selectedProject;
  const { isWindowsDeferred } = useDeploymentProfile();
  const [selectedProject, setSelectedProject] = useState<PluginSearchResultResponse | null>(
    stateProject ?? null,
  );
  const [prevProjectState, setPrevProjectState] = useState(stateProject);
  if (stateProject && stateProject !== prevProjectState) {
    setPrevProjectState(stateProject);
    setSelectedProject(stateProject);
  }

  const globalQuery = serverId ? "" : submitted;
  const urlPage = Math.max(1, Number(searchParams.get("page")) || 1);
  const offset = (urlPage - 1) * MARKETPLACE_PAGE_SIZE;
  const loader = urlLoader || undefined;
  const gameVersion = urlMc || undefined;

  const rawCategory = searchParams.get("category") ?? "";
  const category = CATEGORIES.includes(rawCategory) ? rawCategory : "";
  const environment = searchParams.get("environment");
  const serverSide: "required" | "optional" | "" = environment === "required" || environment === "optional" ? environment : "";
  const extraFilterOpts = {
    ...(category || serverSide ? { facets: { category: category || undefined, serverSide: serverSide || undefined } } : {}),
    ...(loader ? { loader } : {}),
    ...(urlSort !== "relevance" ? { sort: urlSort } : {}),
    ...(gameVersion ? { gameVersion } : {}),
  };

  const searchGlobal = useMarketplaceSearchGlobal(globalQuery, {
    enabled: !serverId,
    projectType,
    offset,
    ...extraFilterOpts,
  });
  const searchScoped = useMarketplaceSearch(serverId, submitted, {
    enabled: !!serverId,
    projectType,
    offset,
    ...extraFilterOpts,
    ...(compatibleOnly ? { compatibleOnly: true } : {}),
    ...(urlBranch ? { branch: urlBranch } : {}),
  });
  const search = serverId ? searchScoped : searchGlobal;

  // Only restore a project round trip, never an unrelated search or changed filter.
  const resultKey = location.pathname + location.search;
  useLayoutEffect(() => {
    if (!search.data || lastResults?.key !== resultKey) return;
    const { y, pane } = lastResults;
    if (pane) document.querySelector("main")?.scrollTo?.(0, pane);
    lastResults = null;
    if (y) window.scrollTo(0, y);
  }, [resultKey, search.data]);

  const totalHits = search.data?.total_hits ?? 0;
  const totalPages = Math.max(1, Math.ceil(totalHits / MARKETPLACE_PAGE_SIZE));
  useEffect(() => {
    if (search.data && urlPage > totalPages) {
      const nextParams = new URLSearchParams(searchParams);
      nextParams.set("page", String(totalPages));
      setSearchParams(nextParams, { replace: true });
    }
  }, [search.data, urlPage, totalPages, searchParams, setSearchParams]);

  // Installed awareness against scoped server (or valid last-used server)
  const validLastUsedServerId = useMemo(() => {
    if (!lastUsedServerId || !servers) return "";
    return servers.some((s) => s.server_id === lastUsedServerId) ? lastUsedServerId : "";
  }, [lastUsedServerId, servers]);
  const activeInstalledServerId = serverId || validLastUsedServerId;
  const installedPlugins = useSafePluginsList(activeInstalledServerId, urlBranch);

  const loaderOptions =
    projectType === "mod" || projectType === "modpack"
      ? MOD_LOADER_OPTIONS
      : PLUGIN_LOADER_OPTIONS;

  const chips = [
    { key: "loader", label: urlLoader && getLoaderDisplay(urlLoader).label },
    { key: "mc", label: urlMc && `MC ${urlMc}` },
    { key: "category", label: category && category[0].toUpperCase() + category.slice(1) },
    { key: "environment", label: serverSide && (serverSide === "required" ? "Required on server" : "Optional on server") },
    { key: "compat", label: serverId && !compatibleOnly ? "Including incompatible builds" : "" },
  ].filter(({ label }) => label);
  const hasActiveFilters = Boolean(urlQuery || urlSort !== "relevance" || chips.length);

  function handleSearch(e: React.FormEvent) {
    e.preventDefault();
    const newParams = new URLSearchParams(searchParams);
    const trimmed = query.trim();
    lastPushedQueryRef.current = trimmed;
    if (trimmed) {
      newParams.set("q", trimmed);
    } else {
      newParams.delete("q");
    }
    newParams.delete("page");
    setSearchParams(newParams);
  }

  function handleClearQuery() {
    lastPushedQueryRef.current = "";
    setQuery("");
    const newParams = new URLSearchParams(searchParams);
    newParams.delete("q");
    newParams.delete("page");
    setSearchParams(newParams);
  }

  function handleProjectTypeChange(newType: "plugin" | "mod" | "modpack") {
    if (isProjectTypeLocked) return;
    if (newType === "modpack" && isWindowsDeferred) return;
    const newParams = new URLSearchParams(searchParams);
    if (newType === "plugin") {
      newParams.delete("type");
    } else {
      newParams.set("type", newType);
    }
    const targetLoaders: readonly string[] =
      newType === "mod" || newType === "modpack"
        ? MOD_LOADER_OPTIONS
        : PLUGIN_LOADER_OPTIONS;
    if (urlLoader && !targetLoaders.includes(urlLoader.toLowerCase())) {
      newParams.delete("loader");
    }
    newParams.delete("page");
    setSearchParams(newParams);
  }

  function updateFilter(key: string, value: string) {
    const next = new URLSearchParams(searchParams);
    if (value) next.set(key, value);
    else next.delete(key);
    next.delete("page");
    setSearchParams(next);
  }

  function handleToggleCompatibleOnly() {
    const newParams = new URLSearchParams(searchParams);
    if (compatibleOnly) {
      newParams.set("compat", "0");
    } else {
      newParams.delete("compat");
    }
    newParams.delete("page");
    setSearchParams(newParams);
  }

  function handleClearAllFilters() {
    lastPushedQueryRef.current = "";
    setQuery("");
    const newParams = new URLSearchParams(searchParams);
    newParams.delete("q");
    newParams.delete("loader");
    newParams.delete("mc");
    newParams.delete("category");
    newParams.delete("environment");
    newParams.delete("sort");
    newParams.delete("compat");
    newParams.delete("page");
    setSearchParams(newParams);
  }

  function handleCloseVersions() {
    setSelectedProject(null);
    if (location.state) {
      navigate(location.pathname + location.search, { replace: true, state: {} });
    }
  }

  function handleBackToServer() {
    if (!serverId) return;
    const section = projectType === "mod" ? "mods" : "plugins";
    const branchSuffix =
      urlBranch && urlBranch !== "main" ? `?branch=${encodeURIComponent(urlBranch)}` : "";
    navigate(`/servers/${encodeURIComponent(serverId)}/${section}${branchSuffix}`);
  }

  const nounPlural =
    projectType === "modpack"
      ? "modpacks"
      : projectType === "mod"
        ? "mods"
        : "plugins";
  const detailBasePath =
    isInServerShell && routeServerId
      ? `/servers/${encodeURIComponent(routeServerId)}/${projectType === "mod" ? "mods" : "plugins"}/marketplace`
      : "/marketplace";
  const headerDescription = scopedServer
    ? `Browsing for ${scopedServer.name} (${getLoaderDisplay(scopedServer.server_type).label} · MC ${scopedServer.minecraft_version})`
    : "Browse and install plugins, mods, and modpacks from Modrinth.";

  return (
    <div onClickCapture={(event) => {
      if (event.target instanceof Element && event.target.closest('[data-testid="project-card-list"]') && !event.target.closest('button')) {
        lastResults = { key: resultKey, y: window.scrollY, pane: event.currentTarget.closest("main")?.scrollTop ?? 0 };
      }
    }} className="mx-auto w-full max-w-[1440px] space-y-4">
      <PageHeader
        title="Marketplace"
        badge={search.data && (
          <span role="status" className="text-xs tabular-nums text-text-muted">
            {totalHits.toLocaleString()} {totalHits === 1 ? "result" : "results"}
          </span>
        )}
        description={headerDescription}
        icon="store"
        className="mb-0"
        actions={
          serverId ? (
            <button
              type="button"
              onClick={handleBackToServer}
              className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-3.5 py-2 text-sm font-medium text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary cursor-pointer"
            >
              <Icon name="chevron-left" size={16} />
              Back to {scopedServer?.name ?? (projectType === "mod" ? "Mods" : "Plugins")}
            </button>
          ) : undefined
        }
      />

      {branchCtx?.gitBacked &&
        branchCtx.branch === "main" &&
        branchCtx.isMainProtected === true &&
        serverId && (
          <div
            data-testid="marketplace-main-protected-banner"
            role="status"
            className="notice-warning"
          >
            <strong className="font-semibold text-status-warning">
              Branch &ldquo;main&rdquo; is protected.
            </strong>{" "}
            Switch to a working branch to install add-ons, then merge via Git &amp; Versioning.
          </div>
        )}

      <div className="relative flex flex-wrap items-center gap-2">
        {!isProjectTypeLocked && (
          <div className="flex flex-wrap items-center gap-2 w-full sm:w-auto">
            <div role="group" aria-label="Discover type" className="inline-flex w-full rounded-lg border border-border-subtle bg-surface-elevated p-0.5 sm:w-auto">
              {(["plugin", "mod", "modpack"] as const).map((kind) => {
                const disabled = kind === "modpack" && isWindowsDeferred;
                return (
                  <button
                    key={kind}
                    type="button"
                    data-testid={`marketplace-tab-${kind}s`}
                    disabled={disabled}
                    title={disabled ? WINDOWS_DEFERRED_MESSAGE : undefined}
                    onClick={() => handleProjectTypeChange(kind)}
                    aria-pressed={projectType === kind}
                    className={`flex-1 rounded-md px-3 py-1.5 text-xs font-medium capitalize ${
                      disabled
                        ? "text-text-muted opacity-50 cursor-not-allowed"
                        : projectType === kind
                          ? "bg-surface-card text-text-primary shadow-2xs cursor-pointer"
                          : "text-text-muted hover:text-text-primary cursor-pointer"
                    }`}
                  >
                    {kind[0].toUpperCase() + kind.slice(1)}s
                  </button>
                );
              })}
            </div>
            {isWindowsDeferred && (
              <WindowsDeferredHint
                feature="Modpacks"
                align="left"
                testId="marketplace-modpacks-windows-hint"
              />
            )}
          </div>
        )}
        <form onSubmit={handleSearch} className="min-w-36 flex-1">
          <SearchInput allowFormSubmit value={query} onChange={setQuery} onClear={handleClearQuery}
            isLoading={search.isFetching} placeholder={`Search ${nounPlural}…`}
            aria-label={`Search ${nounPlural}`} inputClassName="bg-surface-card" />
        </form>
        <FilterPopover count={chips.length}>
          {serverId && (
            <button type="button" data-testid="compatible-only-toggle" aria-pressed={compatibleOnly}
              onClick={handleToggleCompatibleOnly}
              className="flex items-center gap-2 text-left text-text-secondary aria-pressed:text-text-accent cursor-pointer">
              <Icon name={compatibleOnly ? "check" : "filter"} size={14} />
              Compatible with {scopedServer?.name ?? "this server"}
            </button>
          )}
          <label>Loader
            <select aria-label="Filter by loader" value={urlLoader} onChange={(e) => updateFilter("loader", e.target.value)}>
              <option value="">All loaders</option>
              {loaderOptions.map((value) => <option key={value} value={value}>{getLoaderDisplay(value).label}</option>)}
            </select>
          </label>
          <label>Minecraft version
            <select aria-label="Filter by Minecraft version" value={urlMc} onChange={(e) => updateFilter("mc", e.target.value)}>
              <option value="">All versions</option>
              <MinecraftVersionOptions selected={urlMc} server={scopedServer?.minecraft_version} />
            </select>
          </label>
          <label>Category
            <select value={category} onChange={(e) => updateFilter("category", e.target.value)}>
              <option value="">All categories</option>
              {CATEGORIES.map((value) => <option key={value} value={value}>{value[0].toUpperCase() + value.slice(1)}</option>)}
            </select>
          </label>
          <label>Server environment
            <select value={serverSide} onChange={(e) => updateFilter("environment", e.target.value)}>
              <option value="">All environments</option>
              <option value="required">Required on server</option>
              <option value="optional">Optional on server</option>
            </select>
          </label>
        </FilterPopover>
        <div className="flex w-full items-center justify-between gap-2 sm:w-auto">
          <select aria-label="Sort results" value={urlSort}
            onChange={(e) => updateFilter("sort", e.target.value === "relevance" ? "" : e.target.value)}
            className="h-9 min-w-0 flex-1 rounded-lg border border-border-default bg-surface-card px-2 text-xs font-medium text-text-secondary cursor-pointer">
            {SORT_OPTIONS.map((opt) => <option key={opt.value} value={opt.value}>Sort: {opt.label}</option>)}
          </select>
          <ViewModeToggle mode={viewMode} onChange={setViewMode} storageKey="onx_marketplace_view_mode" />
        </div>
      </div>
      {hasActiveFilters && (
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {chips.map(({ key, label }) => (
            <button type="button" key={key} data-testid={`${key}-filter-tag`}
              aria-label={`Remove ${label}${key === "loader" ? " platform" : ""} filter`}
              onClick={() => updateFilter(key, "")}
              className="inline-flex items-center gap-1.5 rounded-md border border-border-subtle bg-surface-card px-2 py-1 text-text-secondary hover:text-text-primary cursor-pointer">
              {label}<Icon name="x" size={12} />
            </button>
          ))}
          <button type="button" onClick={handleClearAllFilters} className="text-text-muted hover:text-text-primary hover:underline cursor-pointer">Clear filters</button>
        </div>
      )}

      {isWindowsDeferred && projectType === "modpack" && (
        <WindowsDeferredLockedNotice
          feature="Modpack installation"
          testId="marketplace-modpack-windows-locked"
        />
      )}

      {search.isError && (
        <ErrorState
          message="Could not search the marketplace. Check your connection and try again."
          onRetry={
            typeof (search as { refetch?: () => unknown }).refetch === "function"
              ? () => void (search as { refetch: () => unknown }).refetch()
              : undefined
          }
        />
      )}

      {search.isLoading ? (
        <div
          className={
            viewMode === "grid"
              ? "grid grid-cols-[repeat(auto-fit,minmax(min(100%,20rem),1fr))] gap-4"
              : "space-y-3"
          }
          data-testid="marketplace-cards-loading"
        >
          {Array.from({ length: 6 }).map((_, i) => (
            <div
              key={i}
              className="space-y-3 rounded-xl border border-border-subtle bg-surface-card p-4"
            >
              <div className="flex items-start gap-3">
                <Skeleton className="h-12 w-12 rounded-xl" />
                <div className="flex-1 space-y-2">
                  <Skeleton className="h-4 w-1/3" />
                  <Skeleton className="h-3 w-1/4" />
                </div>
              </div>
              <div className="flex gap-2">
                <Skeleton className="h-4 w-16" />
                <Skeleton className="h-4 w-20" />
              </div>
            </div>
          ))}
        </div>
      ) : search.isError ? null : search.data && search.data.items.length > 0 ? (
        <>
            {activeInstalledServerId && projectType !== "modpack" && (
              <p className="text-xs text-text-secondary wrap-anywhere">
                Installation status: {servers?.find((s) => s.server_id === activeInstalledServerId)?.name ?? activeInstalledServerId}
                {urlBranch ? " · " + urlBranch : ""}
              </p>
            )}
          <ul
            className={
              viewMode === "grid"
                ? "grid grid-cols-[repeat(auto-fit,minmax(min(100%,20rem),1fr))] gap-4"
                : "space-y-3"
            }
            data-testid="project-card-list"
          >
            {search.data.items.map((p) => (
              <ProjectCard
                key={p.project_id}
                project={p}
                searchParams={searchParams}
                onInstall={(proj) => {
                  if (projectType === "modpack" && isWindowsDeferred) return;
                  setSelectedProject(proj);
                }}
                viewMode={viewMode}
                detailBasePath={detailBasePath}
                isInstalled={Boolean(
                  findInstalledAddon(installedPlugins, {
                    project_id: p.project_id,
                    slug: p.slug,
                    title: p.title,
                  }),
                )}
              />
            ))}
          </ul>
          <Pagination totalItems={search.data.total_hits} />
        </>
      ) : (
        <EmptyState
          icon="search"
          title={
            projectType === "modpack"
              ? "No modpacks found"
              : projectType === "mod"
                ? "No mods found"
                : "No plugins found"
          }
          description={
            submitted.trim()
              ? `No ${nounPlural} matched "${submitted}". Try a different term or adjust your filters.`
              : `No ${nounPlural} available for the current filters.`
          }
          action={
            hasActiveFilters
              ? { label: "Clear filters", onClick: handleClearAllFilters }
              : undefined
          }
        />
      )}

      {selectedProject &&
        (projectType === "modpack" ? (
          <ModpackVersionModal
            project={selectedProject}
            onClose={handleCloseVersions}
          />
        ) : (
          <InstallModal
            project={selectedProject}
            projectType={projectType}
            serverId={serverId || undefined}
            branch={urlBranch}
            onClose={handleCloseVersions}
          />
        ))}
    </div>
  );
}

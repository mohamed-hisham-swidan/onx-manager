import { useEffect, useMemo, useState } from "react";
import { FullAreaDropOverlay } from "@/components/ui/FullAreaDropOverlay";
import { Icon } from "@/components/ui/Icon";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import { SearchInput } from "@/components/ui/SearchInput";
import { createAuthenticatedApi } from "@/services/api";
import { formatBytes } from "@/server_manager/utils/format";
import {
  isSupportedModpackTarget,
  parseLocalModpackPreview,
  type LocalModpackPreview,
  type ModpackLoaderId,
} from "@/server_manager/utils/parseLocalModpackPreview";
import type {
  PluginSearchResultResponse,
  PluginVersionResponse,
} from "@/types";

export interface ModrinthModpackSelection {
  source: "modrinth";
  projectId: string;
  versionId: string;
  title: string;
  versionNumber: string;
  iconUrl: string | null;
  loader: ModpackLoaderId | null;
  minecraftVersion: string | null;
  fileSizeBytes: number | null;
}

export interface LocalModpackFileSelection {
  source: "file";
  file: File;
  preview: LocalModpackPreview;
  trigger?: "drop" | "input";
}

export type ModpackSourceSelection =
  | ModrinthModpackSelection
  | LocalModpackFileSelection;

export interface ModpackSourcePickerProps {
  defaultTab?: "modrinth" | "file";
  initialLoader?: string;
  initialMcVersion?: string;
  disabled?: boolean;
  selectedModrinthVersionId?: string | null;
  selectedFile?: File | null;
  onSelect: (selection: ModpackSourceSelection) => void;
  onSourceChange?: () => void;
}

const MODDED_LOADERS: ReadonlyArray<{ value: string; label: string }> = [
  { value: "", label: "All Loaders" },
  { value: "fabric", label: "Fabric" },
  { value: "neoforge", label: "NeoForge" },
  { value: "forge", label: "Forge" },
  { value: "quilt", label: "Quilt" },
];

const SORT_OPTIONS: ReadonlyArray<{
  value: "relevance" | "downloads" | "updated";
  label: string;
}> = [
  { value: "relevance", label: "Relevance" },
  { value: "downloads", label: "Downloads" },
  { value: "updated", label: "Updated" },
];

const KNOWN_MOD_LOADERS = new Set<string>([
  "fabric",
  "forge",
  "neoforge",
  "quilt",
]);

function formatDownloads(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}

function getMrpackFileSize(version: PluginVersionResponse): number | null {
  const mrpacks = (version.files ?? []).filter((f) =>
    (f.filename || "").toLowerCase().endsWith(".mrpack"),
  );
  const primary = mrpacks.find((f) => f.primary) ?? mrpacks[0] ?? version.files?.[0];
  return primary && typeof primary.size_bytes === "number" ? primary.size_bytes : null;
}

function resolveBestSupportedCombo(
  version: PluginVersionResponse,
  preferredLoader?: string,
  preferredMc?: string,
): {
  supported: boolean;
  reason?: string;
  loader: ModpackLoaderId | null;
  minecraftVersion: string | null;
} {
  const rawLoaders = (version.loaders ?? [])
    .map((l) => l.trim().toLowerCase())
    .filter((l): l is ModpackLoaderId => KNOWN_MOD_LOADERS.has(l));
  const rawMcs = (version.game_versions ?? []).map((v) => v.trim()).filter(Boolean);

  const orderedLoaders: ModpackLoaderId[] = [...rawLoaders];
  if (preferredLoader) {
    const idx = orderedLoaders.indexOf(preferredLoader.toLowerCase() as ModpackLoaderId);
    if (idx > 0) {
      orderedLoaders.splice(idx, 1);
      orderedLoaders.unshift(preferredLoader.toLowerCase() as ModpackLoaderId);
    }
  }

  const orderedMcs = [...rawMcs];
  if (preferredMc) {
    const idx = orderedMcs.indexOf(preferredMc.trim());
    if (idx > 0) {
      orderedMcs.splice(idx, 1);
      orderedMcs.unshift(preferredMc.trim());
    }
  }

  if (orderedLoaders.length === 0) {
    return {
      supported: true,
      loader: null,
      minecraftVersion: orderedMcs[0] ?? null,
    };
  }

  if (orderedMcs.length === 0) {
    return {
      supported: true,
      loader: orderedLoaders[0],
      minecraftVersion: null,
    };
  }

  for (const loader of orderedLoaders) {
    for (const mc of orderedMcs) {
      if (isSupportedModpackTarget(loader, mc).supported) {
        return { supported: true, loader, minecraftVersion: mc };
      }
    }
  }

  const firstCheck = isSupportedModpackTarget(orderedLoaders[0], orderedMcs[0]);
  return {
    supported: false,
    reason: firstCheck.reason ?? "Forge 1.17.1–1.20.1 supported",
    loader: orderedLoaders[0],
    minecraftVersion: orderedMcs[0],
  };
}

export function ModpackSourcePicker({
  defaultTab = "modrinth",
  initialLoader = "",
  initialMcVersion = "",
  disabled = false,
  selectedModrinthVersionId = null,
  selectedFile = null,
  onSelect,
  onSourceChange,
}: ModpackSourcePickerProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);

  const [sourceTab, setSourceTab] = useState<"modrinth" | "file">(defaultTab);
  const [searchInput, setSearchInput] = useState("");
  const [submittedQuery, setSubmittedQuery] = useState("");
  const [loaderFilter, setLoaderFilter] = useState(initialLoader);
  const [mcFilter, setMcFilter] = useState(initialMcVersion);
  const [sortBy, setSortBy] = useState<"relevance" | "downloads" | "updated">("relevance");

  const [searchState, setSearchState] = useState<{
    key: string | null;
    items: PluginSearchResultResponse[];
    error: string | null;
  }>({ key: null, items: [], error: null });

  const [activeProject, setActiveProject] = useState<PluginSearchResultResponse | null>(null);
  const [versionsState, setVersionsState] = useState<{
    projectId: string | null;
    items: PluginVersionResponse[];
    error: string | null;
  }>({ projectId: null, items: [], error: null });

  const [isReadingFile, setIsReadingFile] = useState(false);

  // Debounce search input
  useEffect(() => {
    const trimmed = searchInput.trim();
    if (trimmed === submittedQuery) return;
    const timer = window.setTimeout(() => setSubmittedQuery(trimmed), 300);
    return () => window.clearTimeout(timer);
  }, [searchInput, submittedQuery]);

  const searchKey =
    sourceTab === "modrinth" && typeof api.searchMarketplaceGlobal === "function"
      ? `${submittedQuery}|${loaderFilter}|${mcFilter.trim()}|${sortBy}`
      : null;

  const isSearching = searchKey !== null && searchState.key !== searchKey;
  const searchItems = searchKey !== null && searchState.key === searchKey ? searchState.items : [];
  const searchError = searchKey !== null && searchState.key === searchKey ? searchState.error : null;

  useEffect(() => {
    if (!searchKey || typeof api.searchMarketplaceGlobal !== "function") return;
    let cancelled = false;
    api
      .searchMarketplaceGlobal(
        submittedQuery,
        "modpack",
        12,
        0,
        loaderFilter || undefined,
        sortBy,
        mcFilter.trim() || undefined,
      )
      .then((res) => {
        if (cancelled) return;
        setSearchState({ key: searchKey, items: res?.items ?? [], error: null });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setSearchState({
          key: searchKey,
          items: [],
          error: err instanceof Error ? err.message : "Could not load Modrinth modpacks",
        });
      });
    return () => {
      cancelled = true;
    };
  }, [api, searchKey, submittedQuery, loaderFilter, mcFilter, sortBy]);

  const activeProjectId = activeProject?.project_id ?? null;
  const isLoadingVersions =
    Boolean(activeProjectId) &&
    typeof api.getMarketplaceProjectVersions === "function" &&
    versionsState.projectId !== activeProjectId;
  const versions =
    activeProjectId && versionsState.projectId === activeProjectId
      ? versionsState.items
      : [];
  const versionsError =
    activeProjectId && versionsState.projectId === activeProjectId
      ? versionsState.error
      : null;

  useEffect(() => {
    if (!activeProjectId || typeof api.getMarketplaceProjectVersions !== "function") return;
    let cancelled = false;
    api
      .getMarketplaceProjectVersions(activeProjectId, 30, 0)
      .then((res) => {
        if (cancelled) return;
        setVersionsState({
          projectId: activeProjectId,
          items: res?.versions ?? [],
          error: null,
        });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setVersionsState({
          projectId: activeProjectId,
          items: [],
          error: err instanceof Error ? err.message : "Could not load modpack versions",
        });
      });
    return () => {
      cancelled = true;
    };
  }, [api, activeProjectId]);

  async function handlePickedFile(file: File | null, trigger: "drop" | "input") {
    if (!file || disabled) return;
    setIsReadingFile(true);
    try {
      const preview = await parseLocalModpackPreview(file);
      onSelect({ source: "file", file, preview, trigger });
    } finally {
      setIsReadingFile(false);
    }
  }

  return (
    <div className="space-y-4">
      {/* Segmented Source Switcher */}
      <div
        role="tablist"
        aria-label="Modpack source"
        className="inline-flex rounded-lg border border-border-subtle bg-surface-page p-1 gap-1"
      >
        <button
          type="button"
          role="tab"
          data-testid="modpack-source-tab-modrinth"
          aria-selected={sourceTab === "modrinth"}
          disabled={disabled}
          onClick={() => { if (sourceTab !== "modrinth") { onSourceChange?.(); setSourceTab("modrinth"); } }}
          className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer disabled:opacity-50 ${
            sourceTab === "modrinth"
              ? "bg-accent-primary text-accent-contrast-text shadow-2xs font-semibold"
              : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
          }`}
        >
          <Icon name="modrinth" size={14} />
          Modrinth Marketplace
        </button>
        <button
          type="button"
          role="tab"
          data-testid="modpack-source-tab-file"
          aria-selected={sourceTab === "file"}
          disabled={disabled}
          onClick={() => { if (sourceTab !== "file") { onSourceChange?.(); setSourceTab("file"); } }}
          className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer disabled:opacity-50 ${
            sourceTab === "file"
              ? "bg-accent-primary text-accent-contrast-text shadow-2xs font-semibold"
              : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
          }`}
        >
          <Icon name="upload" size={14} />
          Local File (.mrpack / .zip)
        </button>
      </div>

      {/* SOURCE 1: Modrinth Marketplace */}
      {sourceTab === "modrinth" && (
        <div className="space-y-3">
          {activeProject ? (
            <div
              data-testid="modpack-version-picker"
              className="rounded-xl border border-border-default bg-surface-card p-4 space-y-3"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-center gap-3 min-w-0">
                  {activeProject.icon_url ? (
                    <img
                      src={activeProject.icon_url}
                      alt=""
                      className="h-10 w-10 shrink-0 rounded-lg object-cover bg-surface-elevated"
                    />
                  ) : (
                    <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-surface-elevated text-text-accent">
                      <Icon name="modrinth" size={18} />
                    </div>
                  )}
                  <div className="min-w-0">
                    <h4 className="wrap-anywhere text-sm font-semibold text-text-primary">
                      {activeProject.title}
                    </h4>
                    <p className="text-xs text-text-muted wrap-anywhere">
                      Select a version to inspect and install
                    </p>
                  </div>
                </div>
                <button
                  type="button"
                  data-testid="modpack-back-to-results-btn"
                  disabled={disabled}
                  onClick={() => setActiveProject(null)}
                  className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover hover:text-text-primary cursor-pointer"
                >
                  <Icon name="chevron-left" size={13} />
                  Back
                </button>
              </div>

              {versionsError && (
                <div
                  role="alert"
                  className="notice-danger"
                >
                  {versionsError}
                </div>
              )}

              {isLoadingVersions ? (
                <div className="py-6 text-center text-xs text-text-muted">
                  Loading versions…
                </div>
              ) : versions.length === 0 ? (
                <div className="py-6 text-center text-xs text-text-muted">
                  No downloadable versions found for this modpack.
                </div>
              ) : (
                <div className="max-h-72 overflow-y-auto divide-y divide-border-subtle rounded-lg border border-border-subtle bg-surface-page">
                  {versions.map((ver) => {
                    const combo = resolveBestSupportedCombo(ver, loaderFilter, mcFilter);
                    const fileSize = getMrpackFileSize(ver);
                    const isSelected = selectedModrinthVersionId === ver.version_id;
                    const channel = (ver.version_type || "release").toLowerCase();
                    const channelTone =
                      channel === "alpha"
                        ? "border-status-danger/30 bg-status-danger-bg text-status-danger"
                        : channel === "beta"
                          ? "border-status-warning/30 bg-status-warning-bg text-status-warning"
                          : "border-status-success/30 bg-status-success-bg text-status-success";

                    return (
                      <button
                        key={ver.version_id}
                        type="button"
                        data-testid={`modpack-version-row-${ver.version_id}`}
                      aria-pressed={isSelected}
                        disabled={disabled || !combo.supported}
                        onClick={() =>
                          onSelect({
                            source: "modrinth",
                            projectId: activeProject.project_id,
                            versionId: ver.version_id,
                            title: activeProject.title,
                            versionNumber: ver.version_number || ver.name,
                            iconUrl: activeProject.icon_url || null,
                            loader: combo.loader,
                            minecraftVersion: combo.minecraftVersion,
                            fileSizeBytes: fileSize,
                          })
                        }
                        className={`w-full flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-left transition-colors ${
                          !combo.supported
                            ? "text-text-muted cursor-not-allowed bg-surface-muted/40"
                            : isSelected
                              ? "bg-accent-primary/10 cursor-pointer"
                              : "hover:bg-surface-hover cursor-pointer"
                        }`}
                      >
                        <div className="min-w-0 flex-1 space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="wrap-anywhere text-xs font-semibold text-text-primary">
                              {ver.name || ver.version_number}
                            </span>
                            <span className="font-mono text-[11px] text-text-muted">
                          {ver.version_number} · {ver.version_id}
                            </span>
                            <span
                              className={`rounded-full border px-1.5 py-0.5 text-[10px] font-medium capitalize ${channelTone}`}
                            >
                              {channel}
                            </span>
                          </div>
                          <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-text-muted">
                            {ver.loaders.slice(0, 3).map((ldr) => (
                              <LoaderBadge key={ldr} loader={ldr} />
                            ))}
                            {ver.game_versions.length > 0 && (
                              <span className="font-mono">
                                MC {ver.game_versions.slice(0, 3).join(", ")}
                                {ver.game_versions.length > 3
                                  ? ` +${ver.game_versions.length - 3}`
                                  : ""}
                              </span>
                            )}
                            {fileSize != null && (
                              <>
                                <span>·</span>
                                <span className="font-mono">{formatBytes(fileSize)}</span>
                              </>
                            )}
                          </div>
                          {!combo.supported && (
                            <p className="text-[11px] text-status-warning">
                              {combo.reason ?? "Forge 1.17.1–1.20.1 supported"}
                            </p>
                          )}
                        </div>
                        <span
                          className={`shrink-0 rounded-md px-2.5 py-1 text-xs font-semibold ${
                            !combo.supported
                              ? "text-text-muted"
                              : isSelected
                                ? "bg-accent-primary text-accent-contrast-text"
                                : "border border-border-default bg-surface-card text-text-primary"
                          }`}
                        >
                          {isSelected ? "Selected" : "Select"}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          ) : (
            <div className="space-y-3 rounded-xl border border-border-default bg-surface-card p-4">
              <div className="flex flex-wrap items-center gap-2">
                <SearchInput
                  value={searchInput}
                  onChange={setSearchInput}
                  onClear={() => {
                    setSearchInput("");
                    setSubmittedQuery("");
                  }}
                  isLoading={isSearching && Boolean(submittedQuery)}
                  placeholder="Search Modrinth modpacks…"
                  aria-label="Search Modrinth modpacks"
                  containerClassName="flex-1 min-w-[200px]"
                  inputClassName="py-1.5"
                />
                <select
                  aria-label="Filter by loader"
                  data-testid="modpack-picker-loader-select"
                  value={loaderFilter}
                  disabled={disabled}
                  onChange={(e) => setLoaderFilter(e.target.value)}
                  className="rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary focus:outline-none focus:ring-2 focus:ring-accent-primary"
                >
                  {MODDED_LOADERS.map((opt) => (
                    <option key={opt.value || "all"} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
                <input
                  type="text"
                  aria-label="Filter by Minecraft version"
                  data-testid="modpack-picker-mc-input"
                  value={mcFilter}
                  disabled={disabled}
                  onChange={(e) => setMcFilter(e.target.value)}
                  placeholder="MC version"
                  className="w-28 rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary placeholder:text-text-muted focus:outline-none focus:ring-2 focus:ring-accent-primary"
                />
                <select
                  aria-label="Sort modpacks"
                  data-testid="modpack-picker-sort-select"
                  value={sortBy}
                  disabled={disabled}
                  onChange={(e) =>
                    setSortBy(e.target.value as "relevance" | "downloads" | "updated")
                  }
                  className="rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary focus:outline-none focus:ring-2 focus:ring-accent-primary"
                >
                  {SORT_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>

              {searchError && (
                <div
                  role="status"
                  className="notice-warning"
                >
                  Could not load Modrinth modpacks ({searchError}). You can switch to Local File
                  instead.
                </div>
              )}

              {isSearching ? (
                <div className="py-8 text-center text-xs text-text-muted">
                  {submittedQuery
                    ? `Searching Modrinth for "${submittedQuery}"…`
                    : "Loading popular Modrinth modpacks…"}
                </div>
              ) : searchItems.length === 0 && !searchError ? (
                <div className="py-8 text-center text-xs text-text-muted">
                  No server-compatible modpacks matched your filters.
                </div>
              ) : (
                <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                  {searchItems.map((item) => (
                    <button
                      key={item.project_id}
                      type="button"
                      data-testid={`modpack-card-${item.project_id}`}
                      disabled={disabled}
                      onClick={() => setActiveProject(item)}
                      className="flex items-start gap-3 rounded-xl border border-border-subtle bg-surface-page p-3 text-left transition-colors hover:border-accent-primary/60 hover:bg-surface-hover/50 cursor-pointer disabled:opacity-50"
                    >
                      {item.icon_url ? (
                        <img
                          src={item.icon_url}
                          alt=""
                          className="h-9 w-9 shrink-0 rounded-lg object-cover bg-surface-elevated"
                        />
                      ) : (
                        <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-surface-elevated text-text-accent">
                          <Icon name="modrinth" size={18} />
                        </div>
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center justify-between gap-2">
                          <span className="wrap-anywhere text-xs font-semibold text-text-primary">
                            {item.title}
                          </span>
                          <span className="shrink-0 text-[10px] font-medium text-text-accent">
                            Versions →
                          </span>
                        </div>
                        <p className="mt-0.5 line-clamp-2 text-[11px] text-text-muted">
                          {item.description || `By ${item.author}`}
                        </p>
                        <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[10px] text-text-muted">
                          <span className="wrap-anywhere">by {item.author}</span>
                          <span>·</span>
                          <span>{formatDownloads(item.downloads)} downloads</span>
                        </div>
                      </div>
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* SOURCE 2: Local File (.mrpack / .zip) */}
      {sourceTab === "file" && (
        <FullAreaDropOverlay
          onDropFiles={(files) => {
            const first = files.find((f) => /\.(mrpack|zip)$/i.test(f.name)) ?? files[0] ?? null;
            if (first) void handlePickedFile(first, "drop");
          }}
          disabled={disabled || isReadingFile}
          title="Drop your modpack archive"
          description="Release to select .mrpack or CurseForge .zip immediately."
          containerTestId="modpack-step1-dropzone"
          overlayTestId="modpack-step1-drop-overlay"
          className="rounded-xl border border-border-default bg-surface-card p-6 text-center space-y-3"
        >
          <div className="mx-auto flex h-11 w-11 items-center justify-center rounded-full bg-surface-elevated text-text-accent">
            <Icon name="upload" size={20} />
          </div>
          <div className="space-y-1">
            <p className="text-sm font-semibold text-text-primary">
              Drop a Modrinth .mrpack or CurseForge .zip anywhere here
            </p>
            <p className="text-xs text-text-muted">
              Supports Modrinth .mrpack and CurseForge .zip from your computer (works on remote
              servers too; CurseForge packs require a CurseForge API key in Panel Settings).
            </p>
          </div>
          <div className="flex flex-wrap items-center justify-center gap-3 pt-1">
            <label
              htmlFor="modpack-file-input"
              className="inline-flex cursor-pointer items-center gap-2 rounded-lg border border-border-default bg-surface-page px-3.5 py-2 text-xs font-semibold text-text-primary hover:bg-surface-hover"
            >
              <Icon name="upload" size={14} />
              {isReadingFile ? "Reading archive…" : "Choose File"}
            </label>
            <input
              id="modpack-file-input"
              data-testid="modpack-file-input"
              type="file"
              accept=".mrpack,.zip"
              disabled={disabled || isReadingFile}
              onChange={(event) => {
                const picked = event.target.files?.[0] ?? null;
                void handlePickedFile(picked, "input");
              }}
              className="sr-only"
            />
            {selectedFile && (
              <span className="text-xs font-medium text-text-secondary break-all">
                {selectedFile.name} ({formatBytes(selectedFile.size)})
              </span>
            )}
          </div>
        </FullAreaDropOverlay>
      )}
    </div>
  );
}

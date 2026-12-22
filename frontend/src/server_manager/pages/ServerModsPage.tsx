import { memo, useCallback, useDeferredValue, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useServersList } from "@/server_manager/hooks/useServers";
import { useFleetPermissions } from "@/server_manager/components/servers/serversUtils";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { getServerCapabilities } from "@/server_manager/utils/serverCapabilities";
import {
  isModpackSupportedLoader,
  isPluginLoader,
} from "@/server_manager/utils/loaderCapabilities";
import {
  buildCustomModIconKey,
  loadCustomModIcons,
  removeCustomModIcon,
  resizeImageFileToDataUrl,
  saveCustomModIcon,
} from "@/server_manager/utils/customModIcons";
import {
  usePluginsList,
  useUploadPluginOrMod,
  useToggleModState,
  useUninstallPlugin,
} from "@/server_manager/hooks/usePlugins";
import { PageHeader } from "@/components/ui/PageHeader";
import { Icon } from "@/components/ui/Icon";
import { Button } from "@/components/ui/Button";
import {
  WINDOWS_DEFERRED_MESSAGE,
  WindowsDeferredHint,
} from "@/components/ui/WindowsDeferredHint";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import { SearchInput } from "@/components/ui/SearchInput";
import { EmptyState, ErrorState } from "@/components/ui/States";
import { ViewModeToggle, type ViewMode } from "@/components/ui/ViewModeToggle";
import { TableSkeleton } from "@/components/Skeleton";
import { RescanInstalledAddonsButton } from "@/server_manager/components/addons/RescanInstalledAddonsButton";
import { AddonBranchBanner } from "@/server_manager/components/addons/AddonBranchBanner";
import { useAddonBranchActions } from "@/server_manager/components/addons/useAddonBranchActions";
import { toast } from "@/stores/toastStore";
import { createAuthenticatedApi } from "@/services/api";
import { useOperationStore } from "@/operations/stores/operationStore";
import { useLastUsedServerStore } from "@/stores/lastUsedServerStore";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import { ModpackInstallWizardModal } from "@/server_manager/components/p55";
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
import { FullAreaDropOverlay } from "@/components/ui/FullAreaDropOverlay";
import { useServerActiveOperation } from "@/operations/hooks/useServerActiveOperation";
import type { PluginResponse } from "@/types";

const PAGE_SIZE = 15;
const VIEW_MODE_STORAGE_KEY = "onx_mods_view_mode";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "Action failed";
}

const ModIcon = memo(function ModIcon({
  iconUrl,
  customIconUrl,
  name,
  onSelectCustomIcon,
  onClearCustomIcon,
}: {
  iconUrl?: string | null;
  customIconUrl?: string | null;
  name: string;
  onSelectCustomIcon?: (file: File) => void;
  onClearCustomIcon?: () => void;
}) {
  const effectiveUrl = customIconUrl ?? iconUrl ?? null;
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  const [isDragOver, setIsDragOver] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const failed = Boolean(effectiveUrl && failedUrl === effectiveUrl);

  const handleFile = (file?: File) => {
    if (file && onSelectCustomIcon) {
      onSelectCustomIcon(file);
    }
  };

  return (
    <div
      className={`group relative h-10 w-10 shrink-0 rounded-lg border transition-colors ${
        isDragOver
          ? "border-accent-primary ring-2 ring-accent-primary/40 bg-surface-hover"
          : "border-border-subtle bg-surface-page"
      }`}
      onDragOver={(e) => {
        if (!onSelectCustomIcon) return;
        if (!Array.from(e.dataTransfer.items ?? []).some((item) => item.type.startsWith("image/"))) return;
        e.preventDefault();
        e.stopPropagation();
        setIsDragOver(true);
      }}
      onDragLeave={(e) => {
        if (!onSelectCustomIcon) return;
        e.preventDefault();
        e.stopPropagation();
        setIsDragOver(false);
      }}
      onDrop={(e) => {
        const file = e.dataTransfer.files?.[0];
        if (!onSelectCustomIcon || !file?.type.startsWith("image/")) return;
        e.preventDefault();
        e.stopPropagation();
        setIsDragOver(false);
        handleFile(file);
      }}
    >
      {effectiveUrl && !failed ? (
        <img
          src={effectiveUrl}
          alt={`${name} icon`}
          decoding="async"
          loading="lazy"
          onError={() => setFailedUrl(effectiveUrl)}
          className="h-full w-full rounded-lg object-cover"
        />
      ) : (
        <div className="flex h-full w-full items-center justify-center rounded-lg text-text-muted">
          <Icon name="plugin" size={24} />
        </div>
      )}

      {onSelectCustomIcon && (
        <>
          <input
            ref={fileInputRef}
            type="file"
            accept="image/png,image/jpeg,image/webp,image/gif"
            aria-label={`Upload custom icon for ${name}`}
            onClick={(e) => e.stopPropagation()}
            className="hidden"
            onChange={(e) => {
              handleFile(e.target.files?.[0]);
              e.target.value = "";
            }}
          />
          <button
            type="button"
            title="Drop or click to set custom icon"
            aria-label={`Set custom icon for ${name}`}
            onClick={(e) => {
              e.stopPropagation();
              fileInputRef.current?.click();
            }}
            className={`absolute inset-0 flex items-center justify-center rounded-lg bg-surface-overlay text-text-inverse transition-opacity cursor-pointer ${
              isDragOver
                ? "opacity-100"
                : "opacity-0 group-hover:opacity-100 focus-visible:opacity-100"
            }`}
          >
            <Icon name="upload" size={14} />
          </button>
        </>
      )}

      {customIconUrl && onClearCustomIcon && (
        <button
          type="button"
          title="Reset custom icon"
          aria-label="Reset custom icon"
          onClick={(e) => {
            e.stopPropagation();
            onClearCustomIcon();
          }}
          className="absolute -right-1.5 -top-1.5 z-10 flex h-4 w-4 items-center justify-center rounded-full border border-border-default bg-surface-card text-text-muted opacity-0 shadow-xs transition-opacity hover:text-status-danger group-hover:opacity-100 focus-visible:opacity-100 cursor-pointer"
        >
          <Icon name="x" size={10} />
        </button>
      )}
    </div>
  );
});

function ClientOnlyBadge({ warning }: { warning?: string | null }) {
  if (!warning) return null;
  return (
    <span
      role="status"
      title={warning}
      className="inline-flex items-center gap-1 rounded-full bg-status-warning-bg border border-status-warning/30 px-2.5 py-0.5 text-xs font-medium text-status-warning"
    >
      <Icon name="alert" size={12} />
      Client-only
    </span>
  );
}

const InstalledMod = memo(function InstalledMod({
  mode,
  mod,
  customIconUrl,
  isActionDisabled,
  isTogglePending,
  isUninstallPending,
  onToggle,
  onRequestUninstall,
  onOpenConfig,
  onReveal,
  onSelectCustomIcon,
  onClearCustomIcon,
}: {
  mode: ViewMode;
  mod: PluginResponse;
  customIconUrl?: string;
  isActionDisabled: boolean;
  isTogglePending: boolean;
  isUninstallPending: boolean;
  onToggle: (mod: PluginResponse) => void;
  onRequestUninstall: (mod: PluginResponse) => void;
  onOpenConfig: (mod: PluginResponse) => void;
  onReveal: (mod: PluginResponse) => void;
  onSelectCustomIcon: (mod: PluginResponse, file: File) => void;
  onClearCustomIcon: (mod: PluginResponse) => void;
}) {
  const handleSelectIcon = useCallback(
    (file: File) => onSelectCustomIcon(mod, file),
    [mod, onSelectCustomIcon],
  );
  const handleClearIcon = useCallback(
    () => onClearCustomIcon(mod),
    [mod, onClearCustomIcon],
  );

  const isList = mode === "list";
  const isEnabled = isInstalledAddonEnabled(mod);

  return (
    <InstalledAddon
      mode={mode}
      onReveal={() => onReveal(mod)}
      title={mod.name}
      description={mod.description}
      filename={mod.filename}
      icon={
        <ModIcon
          iconUrl={mod.icon_url}
          customIconUrl={customIconUrl}
          name={mod.name}
          onSelectCustomIcon={handleSelectIcon}
          onClearCustomIcon={handleClearIcon}
        />
      }
      badges={
        <>
          {mod.mod_id && (
            <span className="rounded border border-border-subtle bg-surface-page px-1.5 py-0.5 font-mono text-[11px] text-text-muted">
              {mod.mod_id}
            </span>
          )}
          <ClientOnlyBadge warning={mod.warning} />
        </>
      }
      metadata={[
        <LoaderBadge loader={mod.loader} />,
        <span className="font-mono text-xs">{mod.version || "—"}</span>,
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
              {mod.status}
            </span>
          )}
          <InstalledAddonToggle
            name={mod.name}
            enabled={isEnabled}
            disabled={isActionDisabled || isTogglePending}
            onToggle={() => onToggle(mod)}
          />
        </div>
      }
      actions={
        <>
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onOpenConfig(mod);
            }}
            className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-border-subtle bg-surface-elevated px-2.5 py-1 text-xs font-medium text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary"
            title={`Configure ${mod.name}`}
          >
            <Icon name="settings" size={13} />
            <span>Config</span>
          </button>
          <InstalledAddonUninstall
            name={mod.name}
            disabled={isActionDisabled || isUninstallPending}
            iconOnly={isList}
            onUninstall={() => onRequestUninstall(mod)}
          />
        </>
      }
    />
  );
});

export function ServerModsPage() {
  const { serverId: routeServerId } = useParams<{ serverId: string }>();
  const navigate = useNavigate();
  const { data: servers } = useServersList();
  const lastUsedServerId = useLastUsedServerStore((s) => s.lastUsedServerId);
  const [touched, setTouched] = useState(false);
  const [selectedServerId, setSelectedServerId] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [currentPage, setCurrentPage] = useState(1);
  const [viewMode, setViewMode] = useInstalledAddonViewMode(VIEW_MODE_STORAGE_KEY);
  const [isModpackWizardOpen, setIsModpackWizardOpen] = useState(false);
  const [droppedPackFile, setDroppedPackFile] = useState<File | null>(null);
  const uploadInputRef = useRef<HTMLInputElement>(null);
  const [uploadBatchState, setUploadBatchState] = useState<{
    current: number;
    total: number;
    fileName: string;
  } | null>(null);
  const [customIcons, setCustomIcons] = useState<Record<string, string>>(() =>
    loadCustomModIcons(),
  );

  const modServers = useMemo(
    () => (servers ?? []).filter((s) => getServerCapabilities(s.server_type).supportsMods),
    [servers],
  );

  const effectiveServerId = routeServerId
    ? routeServerId
    : touched
      ? selectedServerId
      : lastUsedServerId && modServers.some((s) => s.server_id === lastUsedServerId)
        ? lastUsedServerId
        : selectedServerId;

  const activeServer = servers?.find((s) => s.server_id === effectiveServerId);
  const activeServerType = activeServer?.server_type;
  const supportsModpacks = activeServerType
    ? isModpackSupportedLoader(activeServerType)
    : true;
  const isNonModdedServer = Boolean(activeServerType) && !supportsModpacks;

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
    kindLabel: "mod",
    commitMessage: "Update branch mods lockfile",
  });

  const { data: mods, isLoading, error } = usePluginsList(
    isNonModdedServer ? "" : effectiveServerId,
    activeBranch,
  );
  const uploadMod = useUploadPluginOrMod(effectiveServerId, activeBranch);
  const toggleMod = useToggleModState(effectiveServerId, activeBranch);
  const uninstallMod = useUninstallPlugin(effectiveServerId, activeBranch);
  const permissions = useFleetPermissions();
  const { isWindowsDeferred } = useDeploymentProfile();
  const { isServerLocked, lockLabel: activeLockLabel } =
    useServerActiveOperation(effectiveServerId);
  const canManagePlugins = Boolean(
    effectiveServerId && permissions.canManagePlugins(effectiveServerId),
  );
  const canWrite = Boolean(
    effectiveServerId && permissions.canWrite(effectiveServerId),
  );
  const hasUncommitted = Boolean(
    gitBacked && !isMainProtected &&
      (mods?.some((m) => m.is_committed === false) ||
        Boolean((mods as { __hasUncommitted?: boolean } | undefined)?.__hasUncommitted)),
  );

  function handleServerChange(e: React.ChangeEvent<HTMLSelectElement>) {
    setTouched(true);
    setSelectedServerId(e.target.value);
  }

  function handleBrowseMarketplace() {
    if (!canManagePlugins || isMainProtected) return;
    if (routeServerId) {
      const branchQuery =
        isWorkingBranch && activeBranch ? `?branch=${encodeURIComponent(activeBranch)}` : "";
      navigate(`/servers/${encodeURIComponent(effectiveServerId)}/mods/marketplace${branchQuery}`);
      return;
    }
    const branchSuffix = isWorkingBranch && activeBranch ? `&branch=${encodeURIComponent(activeBranch)}` : "";
    navigate(`/marketplace?server=${encodeURIComponent(effectiveServerId)}&type=mod${branchSuffix}`);
  }

  const api = useMemo(() => createAuthenticatedApi(), []);

  async function handleOpenConfig(mod: PluginResponse) {
    if (!effectiveServerId) return;
    const filename = mod.filename || "";
    const filenameStem = filename
      ? filename.replace(/\.disabled$/i, "").replace(/\.jar$/i, "")
      : "";
    const candidates = Array.from(
      new Set(
        [mod.mod_id, mod.name, filenameStem].filter(
          (value): value is string => Boolean(value),
        ),
      ),
    );
    try {
      const res = await api.resolveAddonConfig(effectiveServerId, {
        addon_kind: "mod",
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

  function handleReveal(mod: PluginResponse) {
    if (!effectiveServerId || !mod.filename) return;
    const branchSuffix =
      isWorkingBranch && activeBranch ? `&branch=${encodeURIComponent(activeBranch)}` : "";
    if (gitBacked && mod.is_committed !== false) {
      toast("info", "Tracked in lockfile", `${mod.filename} is tracked in onx-jars.lock.json`);
      navigate(
        `/servers/${encodeURIComponent(effectiveServerId)}/files?highlight=onx-jars.lock.json${branchSuffix}`,
      );
      return;
    }
    navigate(
      `/servers/${encodeURIComponent(effectiveServerId)}/files?path=mods&highlight=${encodeURIComponent(mod.filename)}${branchSuffix}`,
    );
  }

  async function handleJarFiles(files: File[]) {
    if (isMainProtected || !canManagePlugins || isServerLocked || uploadBatchState) return;

    const jarFiles: File[] = [];
    for (const file of files) {
      if (file.name.toLowerCase().endsWith(".jar")) {
        jarFiles.push(file);
      } else {
        toast("error", "Invalid file", "Only .jar mod files are supported.");
      }
    }
    if (jarFiles.length === 0) return;

    const failures: string[] = [];
    try {
      for (let i = 0; i < jarFiles.length; i++) {
        const file = jarFiles[i];
        setUploadBatchState({ current: i + 1, total: jarFiles.length, fileName: file.name });
        try {
          await uploadMod.mutateAsync(file);
          toast("success", "Mod uploaded", `"${file.name}" uploaded successfully.`);
        } catch (err) {
          failures.push(`${file.name}: ${errorMessage(err)}`);
        }
      }
      if (failures.length > 0) {
        toast("error", "Upload failed", failures.join("; "));
      }
    } finally {
      setUploadBatchState(null);
    }
  }

  function handleFullAreaDrop(files: File[]) {
    if (isDropDisabled) return;
    const modpackFile = files.find((f) => {
      const lower = f.name.toLowerCase();
      return lower.endsWith(".mrpack") || lower.endsWith(".zip");
    });
    if (modpackFile && canDropModpack) {
      useOperationStore.getState().closeDetails();
      setDroppedPackFile(modpackFile);
      setIsModpackWizardOpen(true);
      return;
    }
    void handleJarFiles(files);
  }

  const { mutate: toggleModMutate } = toggleMod;
  const handleToggle = useCallback(
    (mod: PluginResponse) => {
      const isCurrentlyEnabled = isInstalledAddonEnabled(mod);
      const targetState = !isCurrentlyEnabled;

      toggleModMutate(
        {
          mod_id: mod.mod_id,
          plugin_id: mod.plugin_id,
          enabled: targetState,
        },
        {
          onSuccess: () => {
            toast(
              "success",
              targetState ? "Mod enabled" : "Mod disabled",
              `"${mod.name}" is now ${targetState ? "enabled" : "disabled"}. Restart the server to apply.`,
            );
          },
          onError: (err) => {
            toast("error", "Toggle failed", errorMessage(err));
          },
        },
      );
    },
    [toggleModMutate],
  );

  const handleUninstall = useCallback(
    (mod: PluginResponse) => {
      uninstallMod.mutate(mod.plugin_id, {
        onSuccess: () => {
          toast(
            "success",
            "Removal requested",
            `"${mod.name}" will be removed on next server restart.`,
          );
        },
        onError: (err) => {
          toast("error", "Remove failed", errorMessage(err));
        },
      });
    },
    [uninstallMod],
  );

  const handleSelectCustomIcon = useCallback(
    async (mod: PluginResponse, file: File) => {
      try {
        const dataUrl = await resizeImageFileToDataUrl(file, 64);
        const key = buildCustomModIconKey(effectiveServerId, mod);
        setCustomIcons(saveCustomModIcon(key, dataUrl));
      } catch (err) {
        toast("error", "Invalid icon", errorMessage(err));
      }
    },
    [effectiveServerId],
  );

  const handleSelectCustomIconVoid = useCallback(
    (mod: PluginResponse, file: File) => {
      void handleSelectCustomIcon(mod, file);
    },
    [handleSelectCustomIcon],
  );

  const handleClearCustomIcon = useCallback(
    (mod: PluginResponse) => {
      const key = buildCustomModIconKey(effectiveServerId, mod);
      setCustomIcons(removeCustomModIcon(key));
    },
    [effectiveServerId],
  );

  const deferredSearchQuery = useDeferredValue(searchQuery);

  const indexedMods = useMemo(
    () =>
      (mods ?? []).map((mod) => ({
        mod,
        haystack: [mod.name, mod.mod_id, mod.filename, mod.description, mod.author]
          .filter(Boolean)
          .join("\0")
          .toLowerCase(),
      })),
    [mods],
  );

  const filteredMods = useMemo(() => {
    const q = deferredSearchQuery.trim().toLowerCase();
    if (!q) return mods ?? [];
    return indexedMods.filter((item) => item.haystack.includes(q)).map((item) => item.mod);
  }, [mods, indexedMods, deferredSearchQuery]);

  const paginatedMods = useMemo(() => {
    if (!filteredMods || filteredMods.length <= PAGE_SIZE) return filteredMods;
    const startIdx = (currentPage - 1) * PAGE_SIZE;
    return filteredMods.slice(startIdx, startIdx + PAGE_SIZE);
  }, [filteredMods, currentPage]);

  const trimmedSearchQuery = searchQuery.trim();
  const isActionDisabled = isMainProtected || !canManagePlugins || isServerLocked;
  const canUploadJar =
    !isActionDisabled && !isNonModdedServer && !uploadMod.isPending && !uploadBatchState;
  const canDropModpack =
    !isWindowsDeferred &&
    supportsModpacks &&
    canWrite &&
    !isMainProtected &&
    !isNonModdedServer &&
    !isServerLocked;
  const isDropDisabled = !effectiveServerId || isModpackWizardOpen || (!canUploadJar && !canDropModpack);

  return (
    <FullAreaDropOverlay
      scope="window"
      containerTestId="mods-full-area-drop-container"
      overlayTestId="mods-full-area-drop-overlay"
      onDropFiles={handleFullAreaDrop}
      disabled={isDropDisabled}
      title={canDropModpack ? "Drop mods or modpack" : "Drop .jar mods to upload"}
      description={canDropModpack ? "Use .jar for mods or .mrpack / .zip for a modpack." : ""}
      className="space-y-6"
    >
      <input
        ref={uploadInputRef}
        type="file"
        accept=".jar"
        multiple
        aria-label="Choose custom mod jar file"
        disabled={!canUploadJar}
        className="hidden"
        data-testid="mod-file-input"
        onChange={(e) => {
          const selected = e.currentTarget.files ? Array.from(e.currentTarget.files) : [];
          if (selected.length > 0 && canUploadJar) void handleJarFiles(selected);
          e.currentTarget.value = "";
        }}
      />
      <PageHeader
        title="Mods"
        description={
          gitBacked && activeBranch
            ? `Manage mods, loaders, and custom addons for branch "${activeBranch}"`
            : "Manage mods, loaders, and custom addons for this server"
        }
        icon="mod"
        actions={
          effectiveServerId ? (
            <>
              {!isNonModdedServer && (
                <Button
                  type="button"
                  variant="secondary"
                  icon="upload"
                  disabled={!canUploadJar}
                  onClick={() => uploadInputRef.current?.click()}
                >
                  {uploadBatchState || uploadMod.isPending ? "Uploading..." : "Upload .jar"}
                </Button>
              )}
              {supportsModpacks && (
                <div className="inline-flex items-center gap-2">
                  <Button
                    type="button"
                    variant="secondary"
                    icon="package"
                    data-testid="open-modpack-wizard-btn"
                    disabled={isWindowsDeferred || isMainProtected || !canWrite || isServerLocked}
                    title={
                      isWindowsDeferred
                        ? WINDOWS_DEFERRED_MESSAGE
                        : isServerLocked && activeLockLabel
                          ? `Locked while ${activeLockLabel.toLowerCase()}`
                          : undefined
                    }
                    onClick={() => {
                      if (isWindowsDeferred) return;
                      useOperationStore.getState().closeDetails();
                      setDroppedPackFile(null);
                      setIsModpackWizardOpen(true);
                    }}
                  >
                    Install Modpack
                  </Button>
                  {isWindowsDeferred && (
                    <WindowsDeferredHint
                      feature="Modpacks"
                      testId="mods-page-modpack-windows-hint"
                    />
                  )}
                </div>
              )}
              {!isNonModdedServer && (
                <Button
                  type="button"
                  icon="store"
                  disabled={isMainProtected || !canManagePlugins || isServerLocked}
                  onClick={handleBrowseMarketplace}
                >
                  Browse Marketplace
                </Button>
              )}
            </>
          ) : undefined
        }
      />

      {!isDropDisabled && (
        <p className="text-xs text-text-muted">
          {canDropModpack
            ? "Drop .jar mods or a .mrpack / .zip modpack anywhere on this page."
            : "Drop .jar mods anywhere on this page to upload."}
        </p>
      )}

      {uploadBatchState && (
        <div
          data-testid="mods-upload-progress"
          className="flex flex-col gap-1.5 rounded-xl border border-border-subtle bg-surface-muted px-4 py-2.5 text-xs"
        >
          <div className="flex items-center justify-between gap-2 text-text-secondary">
            <span className="truncate font-medium">
              Uploading {uploadBatchState.current} of {uploadBatchState.total}: {uploadBatchState.fileName}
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
          protected: "mods-main-protected-banner",
          switchBranch: "mods-switch-working-branch-btn",
          createBranch: "mods-create-working-branch-btn",
          uncommitted: "mods-uncommitted-banner",
          commit: "mods-commit-btn",
        }}
        isMainProtected={isMainProtected && Boolean(effectiveServerId)}
        protectedDescription="Mod uploads, toggles, and removals cannot mutate main directly. Switch to or create a working branch to edit mods."
        firstWorkingBranch={firstWorkingBranch}
        onSwitchToWorkingBranch={() => branchCtx?.setBranch(firstWorkingBranch!)}
        showCreateBranchControls={canManagePlugins}
        quickBranchName={quickBranchName}
        onQuickBranchNameChange={setQuickBranchName}
        onCreateWorkingBranch={() => createBranchMutation.mutate(quickBranchName.trim())}
        isCreatingBranch={createBranchMutation.isPending}
        quickBranchPlaceholder="mod-test"
        hasUncommitted={hasUncommitted && Boolean(effectiveServerId)}
        activeBranch={activeBranch}
        onCommit={() => commitLockfileMutation.mutate()}
        isCommitting={commitLockfileMutation.isPending}
        commitDisabled={!canManagePlugins || isServerLocked}
      />

      {!routeServerId && (
        <div className="max-w-xs">
          <label className="sr-only" htmlFor="mods-server-select">
            Choose a server
          </label>
          <select
            id="mods-server-select"
            value={effectiveServerId}
            onChange={handleServerChange}
            className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-accent-primary focus:outline-none focus:ring-1 focus:ring-accent-primary"
          >
            <option value="">Select a server...</option>
            {modServers.map((s) => (
              <option key={s.server_id} value={s.server_id}>
                {s.name}
              </option>
            ))}
          </select>
        </div>
      )}

      {!effectiveServerId ? (
        <EmptyState
          icon="plugin"
          title="Select a server"
          description="Choose a server above to view and manage its installed mods."
        />
      ) : (
        <>
          {isNonModdedServer && (
            <div
              data-testid="non-modded-server-banner"
              className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-status-info-border bg-status-info-bg px-4 py-3 text-sm text-text-primary"
            >
              <div className="flex items-center gap-2">
                <Icon name="info" size={16} className="shrink-0 text-status-info" />
                <span>
                  This server runs <span className="font-semibold">{activeServerType}</span>, which
                  does not support Forge/Fabric/NeoForge/Quilt mods or modpacks.
                </span>
              </div>
              {isPluginLoader(activeServerType) && (
                <Link
                  to={
                    activeBranch
                      ? `/servers/${effectiveServerId}/plugins?branch=${encodeURIComponent(activeBranch)}`
                      : `/servers/${effectiveServerId}/plugins`
                  }
                  className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover transition-colors"
                >
                  <Icon name="plugin" size={14} />
                  Manage Plugins
                </Link>
              )}
            </div>
          )}

          {!isNonModdedServer && (
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border-subtle pb-3">
              <div className="flex items-center gap-1 rounded-lg border border-border-subtle bg-surface-page p-1">
                <div className="inline-flex items-center gap-1.5 rounded-md bg-surface-card px-3 py-1.5 text-xs font-semibold text-text-primary shadow-2xs border border-border-subtle">
                  <Icon name="mod" size={14} className="text-accent-primary" />
                  <span>Installed Mods</span>
                  {mods && (
                    <span className="rounded-full bg-surface-elevated px-1.5 py-0.2 text-[10px] font-mono text-text-secondary border border-border-subtle">
                      {mods.length}
                    </span>
                  )}
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {canManagePlugins && activeServer?.mode === "simple" && !gitBacked && !isServerLocked && (
                  <RescanInstalledAddonsButton
                    key={effectiveServerId}
                    serverId={effectiveServerId}
                    disabled={isMainProtected}
                  />
                )}
                {trimmedSearchQuery && mods && (
                  <span
                    data-testid="mods-search-count"
                    className="text-xs font-medium text-text-muted tabular-nums"
                  >
                    Showing {filteredMods.length} of {mods.length}{" "}
                    {mods.length === 1 ? "mod" : "mods"}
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
                  placeholder="Filter installed mods..."
                  aria-label="Filter installed mods"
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

          {/* Content */}
          {isLoading ? (
            <TableSkeleton rows={4} cols={5} />
          ) : error ? (
            <ErrorState message={error instanceof Error ? error.message : "Failed to load mods"} />
          ) : filteredMods.length > 0 ? (
            <InstalledAddonsCollection
              mode={viewMode}
              label="Installed mods"
              columns={["Mod", "Loader", "Version"]}
              totalItems={filteredMods.length}
              page={currentPage}
              pageSize={PAGE_SIZE}
              onPageChange={setCurrentPage}
            >
              {paginatedMods.map((mod) => (
                <InstalledMod
                  key={mod.plugin_id}
                  mode={viewMode}
                  mod={mod}
                  customIconUrl={customIcons[buildCustomModIconKey(effectiveServerId, mod)]}
                  isActionDisabled={isActionDisabled}
                  isTogglePending={toggleMod.isPending}
                  isUninstallPending={uninstallMod.isPending}
                  onToggle={handleToggle}
                  onRequestUninstall={handleUninstall}
                  onOpenConfig={(m) => void handleOpenConfig(m)}
                  onReveal={handleReveal}
                  onSelectCustomIcon={handleSelectCustomIconVoid}
                  onClearCustomIcon={handleClearCustomIcon}
                />
              ))}
            </InstalledAddonsCollection>
          ) : (
            <EmptyState
              icon="plugin"
              title="No mods found"
              description={
                trimmedSearchQuery
                  ? `No mods matched "${trimmedSearchQuery}".`
                  : "Upload a mod or browse the marketplace to get started."
              }
              action={
                trimmedSearchQuery ? (
                  <button
                    type="button"
                    onClick={() => {
                      setSearchQuery("");
                      setCurrentPage(1);
                    }}
                    className="inline-flex items-center gap-1 rounded-lg bg-surface-page border border-border-default px-3 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer"
                  >
                    Clear search
                  </button>
                ) : canManagePlugins ? (
                  <button
                    type="button"
                    disabled={isMainProtected}
                    onClick={handleBrowseMarketplace}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-2 text-sm font-medium text-accent-contrast-text transition-colors hover:bg-accent-hover disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer shadow-xs"
                  >
                    <Icon name="store" size={16} />
                    Browse Marketplace
                  </button>
                ) : undefined
              }
            />
          )}
        </>
      )}

      {effectiveServerId && supportsModpacks && (
        <ModpackInstallWizardModal
          serverId={effectiveServerId}
          serverName={activeServer?.name}
          branch={activeBranch}
          serverStatus={activeServer?.status}
          serverMode={activeServer?.mode}
          isOpen={isModpackWizardOpen}
          initialFile={droppedPackFile}
          onClose={() => {
            setIsModpackWizardOpen(false);
            setDroppedPackFile(null);
          }}
        />
      )}

    </FullAreaDropOverlay>
  );
}


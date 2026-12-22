import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import { Modal } from "@/components/ui/Modal";
import { WindowsDeferredLockedNotice } from "@/components/ui/WindowsDeferredHint";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import { createAuthenticatedApi } from "@/services/api";
import { formatBytes } from "@/server_manager/utils/format";
import {
  isSupportedModpackTarget,
  type ModpackLoaderId,
} from "@/server_manager/utils/parseLocalModpackPreview";
import type {
  PluginSearchResultResponse,
  PluginVersionResponse,
} from "@/types";

export interface PreselectedModpackRouterState {
  source: "modrinth";
  projectId: string;
  versionId: string;
  title: string;
  versionNumber: string;
  iconUrl: string | null;
  loader: ModpackLoaderId;
  minecraftVersion: string;
}

export interface ModpackVersionModalProps {
  project: PluginSearchResultResponse;
  onClose: () => void;
}

const KNOWN_MOD_LOADERS = new Set<string>(["fabric", "forge", "neoforge", "quilt"]);

function getVersionModLoaders(version: PluginVersionResponse): ModpackLoaderId[] {
  return (version.loaders ?? [])
    .map((l) => l.trim().toLowerCase())
    .filter((l): l is ModpackLoaderId => KNOWN_MOD_LOADERS.has(l));
}

function getVersionMrpackSize(version: PluginVersionResponse): number | null {
  const mrpacks = (version.files ?? []).filter((f) =>
    (f.filename || "").toLowerCase().endsWith(".mrpack"),
  );
  const primary = mrpacks.find((f) => f.primary) ?? mrpacks[0] ?? version.files?.[0];
  return primary && typeof primary.size_bytes === "number" ? primary.size_bytes : null;
}

function findFirstSupportedPair(
  version: PluginVersionResponse,
): { loader: ModpackLoaderId; mc: string } | null {
  const loaders = getVersionModLoaders(version);
  const mcs = (version.game_versions ?? []).map((v) => v.trim()).filter(Boolean);
  for (const loader of loaders) {
    for (const mc of mcs) {
      if (isSupportedModpackTarget(loader, mc).supported) {
        return { loader, mc };
      }
    }
  }
  return null;
}

export function ModpackVersionModal({ project, onClose }: ModpackVersionModalProps) {
  const { isWindowsDeferred } = useDeploymentProfile();
  const api = useMemo(() => createAuthenticatedApi(), []);
  const navigate = useNavigate();

  const [versionsState, setVersionsState] = useState<{
    projectId: string | null;
    items: PluginVersionResponse[];
    error: string | null;
  }>({ projectId: null, items: [], error: null });

  const [selectedVersionId, setSelectedVersionId] = useState<string | null>(null);
  const [selectedLoader, setSelectedLoader] = useState<ModpackLoaderId | "">("");
  const [selectedMc, setSelectedMc] = useState<string>("");

  const loading = versionsState.projectId !== project.project_id;
  const versions = useMemo(
    () => (versionsState.projectId === project.project_id ? versionsState.items : []),
    [versionsState.projectId, versionsState.items, project.project_id],
  );
  const loadError = versionsState.projectId === project.project_id ? versionsState.error : null;

  useEffect(() => {
    if (isWindowsDeferred || typeof api.getMarketplaceProjectVersions !== "function") return;
    let cancelled = false;
    api
      .getMarketplaceProjectVersions(project.project_id, 40, 0)
      .then((res) => {
        if (cancelled) return;
        const list = res?.versions ?? [];
        setVersionsState({ projectId: project.project_id, items: list, error: null });
        const firstSupported = list.find((v) => findFirstSupportedPair(v) !== null) ?? null;
        if (firstSupported) {
          const pair = findFirstSupportedPair(firstSupported);
          setSelectedVersionId(firstSupported.version_id);
          setSelectedLoader(pair?.loader ?? "");
          setSelectedMc(pair?.mc ?? "");
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setVersionsState({
          projectId: project.project_id,
          items: [],
          error: err instanceof Error ? err.message : "Failed to load modpack versions",
        });
      });
    return () => {
      cancelled = true;
    };
  }, [api, isWindowsDeferred, project.project_id]);

  const activeVersion = useMemo(
    () => versions.find((v) => v.version_id === selectedVersionId) ?? null,
    [versions, selectedVersionId],
  );

  const versionLoaders = useMemo(
    () => (activeVersion ? getVersionModLoaders(activeVersion) : []),
    [activeVersion],
  );

  const versionMcs = useMemo(
    () =>
      activeVersion
        ? (activeVersion.game_versions ?? []).map((v) => v.trim()).filter(Boolean)
        : [],
    [activeVersion],
  );

  const supportCheck = isSupportedModpackTarget(selectedLoader || null, selectedMc || null);
  const canCreate = Boolean(
    activeVersion && selectedLoader && selectedMc && supportCheck.supported,
  );

  function handleSelectVersion(ver: PluginVersionResponse) {
    setSelectedVersionId(ver.version_id);
    const pair = findFirstSupportedPair(ver);
    if (pair) {
      setSelectedLoader(pair.loader);
      setSelectedMc(pair.mc);
    } else {
      const loaders = getVersionModLoaders(ver);
      const mcs = (ver.game_versions ?? []).map((v) => v.trim()).filter(Boolean);
      setSelectedLoader(loaders[0] ?? "");
      setSelectedMc(mcs[0] ?? "");
    }
  }

  function handleCreateServer() {
    if (!activeVersion || !selectedLoader || !selectedMc || !supportCheck.supported) return;
    const preselectedModpack: PreselectedModpackRouterState = {
      source: "modrinth",
      projectId: project.project_id,
      versionId: activeVersion.version_id,
      title: project.title,
      versionNumber: activeVersion.version_number || activeVersion.name,
      iconUrl: project.icon_url || null,
      loader: selectedLoader,
      minecraftVersion: selectedMc,
    };
    onClose();
    navigate("/servers/create", { state: { preselectedModpack } });
  }

  if (isWindowsDeferred) {
    return (
      <Modal
        open
        onClose={onClose}
        size="md"
        title={`Install ${project.title}`}
        footer={
          <div className="flex justify-end">
            <Button type="button" variant="secondary" onClick={onClose}>
              Close
            </Button>
          </div>
        }
      >
        <WindowsDeferredLockedNotice
          feature="Modpack installation"
          testId="modpack-version-modal-windows-locked"
        />
      </Modal>
    );
  }

  return (
    <Modal
      open
      onClose={onClose}
      size="lg"
      title={`Install ${project.title}`}
      description="Choose a version to create a new server pre-configured for this modpack."
      footer={
        <div className="flex flex-wrap items-center justify-between gap-3">
          <Button type="button" variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button
            type="button"
            variant="primary"
            icon="plus"
            data-testid="modpack-version-create-server-btn"
            disabled={!canCreate}
            onClick={handleCreateServer}
          >
            Create Server
          </Button>
        </div>
      }
    >
      <div data-testid="modpack-version-modal" className="space-y-4">
        {loadError && (
          <div
            role="alert"
            className="notice-danger"
          >
            {loadError}
          </div>
        )}

        {loading ? (
          <div className="py-10 text-center text-xs text-text-muted">
            Loading modpack versions…
          </div>
        ) : versions.length === 0 ? (
          <div className="py-10 text-center text-xs text-text-muted">
            No downloadable versions are available for this modpack.
          </div>
        ) : (
          <>
            <div className="space-y-1.5">
              <div className="text-xs font-semibold text-text-primary">Modpack Version</div>
              <div className="max-h-60 overflow-y-auto divide-y divide-border-subtle rounded-xl border border-border-default bg-surface-page">
                {versions.map((ver) => {
                  const pair = findFirstSupportedPair(ver);
                  const isSupported = pair !== null;
                  const isSelected = ver.version_id === selectedVersionId;
                  const size = getVersionMrpackSize(ver);
                  return (
                    <button
                      key={ver.version_id}
                      type="button"
                      data-testid={`marketplace-modpack-version-${ver.version_id}`}
                      disabled={!isSupported}
                      onClick={() => handleSelectVersion(ver)}
                      className={`w-full flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-left transition-colors ${
                        !isSupported
                          ? "opacity-55 cursor-not-allowed bg-surface-muted/40"
                          : isSelected
                            ? "bg-accent-primary/10 cursor-pointer"
                            : "hover:bg-surface-hover cursor-pointer"
                      }`}
                    >
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="truncate text-xs font-semibold text-text-primary">
                            {ver.name || ver.version_number}
                          </span>
                          <span className="font-mono text-[11px] text-text-muted">
                            {ver.version_number}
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
                          {size != null && (
                            <>
                              <span>·</span>
                              <span className="font-mono">{formatBytes(size)}</span>
                            </>
                          )}
                        </div>
                        {!isSupported && (
                          <p className="text-[11px] text-status-warning">
                            Forge 1.17.1–1.20.1 is supported
                          </p>
                        )}
                      </div>
                      {isSelected && (
                        <Icon name="check" size={15} className="text-accent-primary shrink-0" />
                      )}
                    </button>
                  );
                })}
              </div>
            </div>

            {activeVersion && (versionLoaders.length > 1 || versionMcs.length > 1) && (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 rounded-xl border border-border-subtle bg-surface-card p-3.5">
                {versionLoaders.length > 0 && (
                  <label className="space-y-1 text-xs">
                    <span className="font-medium text-text-secondary">Target Loader</span>
                    <select
                      aria-label="Target Loader"
                      data-testid="modpack-modal-loader-select"
                      value={selectedLoader}
                      onChange={(e) => setSelectedLoader(e.target.value as ModpackLoaderId)}
                      className="w-full rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary focus:outline-none focus:ring-2 focus:ring-accent-primary"
                    >
                      {versionLoaders.map((ldr) => (
                        <option key={ldr} value={ldr}>
                          {ldr}
                        </option>
                      ))}
                    </select>
                  </label>
                )}
                {versionMcs.length > 0 && (
                  <label className="space-y-1 text-xs">
                    <span className="font-medium text-text-secondary">Minecraft Version</span>
                    <select
                      aria-label="Minecraft Version"
                      data-testid="modpack-modal-mc-select"
                      value={selectedMc}
                      onChange={(e) => setSelectedMc(e.target.value)}
                      className="w-full rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary focus:outline-none focus:ring-2 focus:ring-accent-primary"
                    >
                      {versionMcs.map((mc) => {
                        const ok = isSupportedModpackTarget(selectedLoader || null, mc).supported;
                        return (
                          <option key={mc} value={mc} disabled={!ok}>
                            {mc}
                            {!ok ? " (Unsupported)" : ""}
                          </option>
                        );
                      })}
                    </select>
                  </label>
                )}
              </div>
            )}

            {!supportCheck.supported && (
              <p className="text-xs text-status-warning">
                {supportCheck.reason ?? "Forge 1.17.1–1.20.1 is supported"}
              </p>
            )}
          </>
        )}
      </div>
    </Modal>
  );
}

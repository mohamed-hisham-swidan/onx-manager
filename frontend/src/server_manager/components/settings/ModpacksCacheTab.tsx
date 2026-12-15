import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Banner } from "@/components/ui/Banner";
import { Button, IconButton } from "@/components/ui/Button";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Icon } from "@/components/ui/Icon";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import { ErrorState, Skeleton } from "@/components/ui/States";
import { createAuthenticatedApi, ApiError } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { toast } from "@/stores/toastStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import type {
  CurseForgeIntegrationStatusResponse,
  LecGcResponse,
  LecEntryResponse,
  LecPrewarmResponse,
  LecReferenceStatus,
} from "@/server_manager/types";
import { useSettingsPermissions } from "./settingsModel";
import { PreWarmCacheModal } from "./PreWarmCacheModal";
import { CleanCacheModal } from "./CleanCacheModal";

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = value >= 100 || unit === 0 ? 0 : value >= 10 ? 1 : 2;
  return `${value.toFixed(digits)} ${units[unit]}`;
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Action failed";
}

function referenceStatus(entry: LecEntryResponse): LecReferenceStatus {
  if (entry.reference_status === "in_use" || entry.reference_status === "orphaned") {
    return entry.reference_status;
  }
  if (entry.reference_status === "unused") return "unused";
  return entry.used_by.length > 0 ? "in_use" : "unused";
}

function StatusPill({
  configured,
  source,
  hint,
}: {
  configured: boolean;
  source: CurseForgeIntegrationStatusResponse["source"];
  hint: string | null;
}) {
  if (!configured || source === "none") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-border-subtle bg-surface-muted px-2.5 py-0.5 text-xs font-medium text-text-secondary">
        Not Set
      </span>
    );
  }

  const label = source === "env" ? "Env Override" : "Configured";
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5 rounded-full border border-status-success-border bg-status-success-bg px-2.5 py-0.5 text-xs font-medium text-status-success">
      <Icon name="check" size={12} />
      <span>{label}</span>
      {hint && <span className="font-mono text-[11px] text-text-secondary">{hint}</span>}
    </span>
  );
}

function CurseForgeCard({ canWrite }: { canWrite: boolean }) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();
  const hasStatusApi = typeof api.getCurseForgeIntegrationStatus === "function";

  const statusQuery = useQuery({
    queryKey: queryKeys.p55.curseforgeIntegration(),
    queryFn: async () => api.getCurseForgeIntegrationStatus?.() ?? null,
    enabled: hasStatusApi,
    staleTime: 30_000,
  });

  const [apiKey, setApiKey] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [isDeleting, setIsDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const status = statusQuery.data ?? null;

  async function handleSave() {
    if (!canWrite || !apiKey.trim() || typeof api.setCurseForgeIntegrationKey !== "function") return;
    setIsSaving(true);
    setError(null);
    try {
      await api.setCurseForgeIntegrationKey({ api_key: apiKey.trim() });
      setApiKey("");
      setShowKey(false);
      await queryClient.invalidateQueries({ queryKey: queryKeys.p55.curseforgeIntegration() });
      toast("success", "CurseForge key saved", "Encrypted and stored securely on this host.");
    } catch (err) {
      const msg = errorMessage(err);
      setError(msg);
      toast("error", "Failed to save key", msg);
    } finally {
      setIsSaving(false);
    }
  }

  async function handleDelete() {
    if (!canWrite || typeof api.deleteCurseForgeIntegrationKey !== "function") return;
    setIsDeleting(true);
    setError(null);
    try {
      await api.deleteCurseForgeIntegrationKey();
      await queryClient.invalidateQueries({ queryKey: queryKeys.p55.curseforgeIntegration() });
      toast("success", "CurseForge key removed", "Stored API key has been cleared.");
    } catch (err) {
      const msg = errorMessage(err);
      setError(msg);
      toast("error", "Failed to remove key", msg);
    } finally {
      setIsDeleting(false);
    }
  }

  return (
    <section
      data-testid="curseforge-integration-card"
      className="rounded-xl border border-border-subtle bg-surface-card p-5 shadow-2xs space-y-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-0.5">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-text-primary">CurseForge API Key</h3>
            <span
              data-testid="curseforge-experimental-badge"
              className="inline-flex items-center rounded-full border border-status-warning-border bg-status-warning-bg px-2 py-0.5 text-[10px] font-semibold text-status-warning"
            >
              Experimental
            </span>
          </div>
          <p className="text-xs text-text-muted">
            Required for installing CurseForge modpacks. Stored encrypted.
          </p>
          <p className="text-xs text-text-muted">
            Requires your own CurseForge developer API key; Modrinth is
            recommended for built-in support.
          </p>
        </div>

        {statusQuery.isLoading ? (
          <Skeleton className="h-5 w-24 rounded-full" />
        ) : statusQuery.isError ? (
          <span
            data-testid="curseforge-status-unavailable"
            className="inline-flex items-center gap-1.5 rounded-full border border-status-warning-border bg-status-warning-bg px-2.5 py-0.5 text-xs font-medium text-status-warning"
          >
            <Icon name="alert" size={12} />
            <span>Status Unavailable</span>
          </span>
        ) : (
          <StatusPill
            configured={status?.configured ?? false}
            source={status?.source ?? "none"}
            hint={status?.hint ?? null}
          />
        )}
      </div>

      {error && <Banner variant="danger" title="Key update failed" description={error} />}

      <div className="flex flex-col sm:flex-row sm:items-center gap-2">
        <div className="relative flex-1">
          <input
            id="curseforge-api-key"
            aria-label="CurseForge API Key"
            data-testid="curseforge-api-key-input"
            type={showKey ? "text" : "password"}
            autoComplete="off"
            disabled={!canWrite}
            value={apiKey}
            onChange={(e) => {
              setError(null);
              setApiKey(e.target.value);
            }}
            placeholder="Paste CurseForge Eternal key ($2a$10$...)"
            className="w-full rounded-lg border border-border-subtle bg-surface-page px-3 py-2 pr-10 text-sm text-text-primary placeholder:text-text-muted focus:outline-hidden focus:ring-2 focus:ring-border-focus disabled:opacity-50"
          />
          <button
            type="button"
            disabled={!canWrite}
            onClick={() => setShowKey((prev) => !prev)}
            aria-label={showKey ? "Hide API key" : "Show API key"}
            className="absolute right-2.5 top-1/2 -translate-y-1/2 p-1 text-text-muted hover:text-text-primary cursor-pointer disabled:opacity-40"
          >
            <Icon name={showKey ? "eye-off" : "eye"} size={15} />
          </button>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <Button
            type="button"
            data-testid="save-curseforge-key-btn"
            variant="primary"
            size="sm"
            loading={isSaving}
            disabled={!canWrite || !apiKey.trim()}
            onClick={handleSave}
          >
            Save Key
          </Button>
          {status?.configured && status.source === "panel" && (
            <Button
              type="button"
              data-testid="delete-curseforge-key-btn"
              variant="outline"
              size="sm"
              icon="trash"
              loading={isDeleting}
              disabled={!canWrite}
              onClick={handleDelete}
            >
              Remove
            </Button>
          )}
        </div>
      </div>
    </section>
  );
}

function LoaderCacheCard({ canWrite }: { canWrite: boolean }) {
  const queryClient = useQueryClient();
  const api = useMemo(() => createAuthenticatedApi(), []);
  const hasLecApi = typeof api.listLecEntries === "function";

  const entriesQuery = useQuery({
    queryKey: queryKeys.p55.lecEntries(),
    queryFn: async () => api.listLecEntries?.() ?? [],
    enabled: hasLecApi,
    staleTime: 30_000,
  });

  const usageQuery = useQuery({
    queryKey: queryKeys.p55.cacheUsage(),
    queryFn: async () => api.getCacheUsage?.(),
    enabled: typeof api.getCacheUsage === "function",
    staleTime: 30_000,
  });
  const orphanedCount = usageQuery.data?.orphaned_server_count ?? 0;
  const orphanedBytes = usageQuery.data?.orphaned_bytes ?? 0;

  const [prewarmOpen, setPrewarmOpen] = useState(false);
  const [cleanOpen, setCleanOpen] = useState(false);
  const [orphanCleanOpen, setOrphanCleanOpen] = useState(false);
  const [lastPrewarmOpId, setLastPrewarmOpId] = useState<string | null>(null);
  const [lastGcSummary, setLastGcSummary] = useState<string | null>(null);
  const [pendingDeleteEntry, setPendingDeleteEntry] = useState<LecEntryResponse | null>(null);
  const removeEntry = useMutation({
    mutationFn: ({ entry, confirmed }: { entry: LecEntryResponse; confirmed: boolean }) =>
      api.gcLecEntries({
        scope: "loaders", min_age_days: 0, lec_key: entry.lec_key, confirm_in_use: confirmed,
      }),
    onSuccess: async (result) => {
      setPendingDeleteEntry(null);
      handleGcSuccess(result);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.p55.lecEntries() }),
        queryClient.invalidateQueries({ queryKey: queryKeys.p55.cacheUsage() }),
      ]);
    },
    onError: (error) => {
      toast("error", "Could not delete cached loader", errorMessage(error));
      void queryClient.invalidateQueries({ queryKey: queryKeys.p55.lecEntries() });
    },
  });
  const purgeOrphans = useMutation({
    mutationFn: () =>
      api.gcLecEntries({ scope: "all", min_age_days: 0, purge_orphans: true }),
    onSuccess: async (result) => {
      setOrphanCleanOpen(false);
      handleGcSuccess(result);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.p55.lecEntries() }),
        queryClient.invalidateQueries({ queryKey: queryKeys.p55.cacheUsage() }),
      ]);
    },
    onError: (error) => {
      toast("error", "Could not clean orphaned data", errorMessage(error));
    },
  });

  const entries = entriesQuery.data ?? [];
  const totalBytes = entries.reduce((sum, entry) => sum + (entry.size_bytes || 0), 0);

  const handlePrewarmSuccess = (res: LecPrewarmResponse) => {
    setLastPrewarmOpId(res.operation_id ?? null);
    void queryClient.invalidateQueries({ queryKey: queryKeys.p55.cacheUsage() });
  };

  const handleGcSuccess = (res: LecGcResponse) => {
    const orphanNote = res.pruned_orphan_server_ids?.length
      ? ` · ${res.pruned_orphan_server_ids.length} orphaned server records removed`
      : "";
    setLastGcSummary(
      `${res.pruned_lec_keys.length} cached loaders removed · ${formatBytes(res.freed_bytes)} freed${orphanNote}`,
    );
  };

  return (
    <section
      data-testid="host-lec-cache-card"
      className="rounded-xl border border-border-subtle bg-surface-card p-5 shadow-2xs space-y-4"
    >
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div className="space-y-0.5">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-text-primary">Loader Cache</h3>
            {!entriesQuery.isLoading && !entriesQuery.isError && (
              <span className="inline-flex items-center gap-1.5 rounded-full bg-surface-muted px-2.5 py-0.5 text-[11px] font-medium text-text-secondary">
                {entries.length} cached · {formatBytes(totalBytes)}
              </span>
            )}
          </div>
          <p className="text-xs text-text-muted">
            Pre-download shared Fabric, Forge, NeoForge, Quilt and Paper runtimes. Used By lists servers that reference each cached build.
          </p>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <Button
            type="button"
            data-testid="open-prewarm-modal-btn"
            variant="secondary"
            size="sm"
            icon="download"
            disabled={!canWrite}
            onClick={() => setPrewarmOpen(true)}
          >
            Pre-Warm...
          </Button>
          <Button
            type="button"
            data-testid="open-clean-cache-modal-btn"
            variant="ghost"
            size="sm"
            icon="trash"
            disabled={!canWrite}
            onClick={() => setCleanOpen(true)}
          >
            Clean Loader Cache…
          </Button>
        </div>
      </div>

      {(lastPrewarmOpId || lastGcSummary) && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-surface-page px-3 py-2 text-xs text-text-secondary">
          <span>{lastGcSummary ?? "Loader pre-warm completed."}</span>
          {lastPrewarmOpId && (
            <Button
              type="button"
              size="xs"
              variant="outline"
              icon="activity"
              onClick={() => useOperationStore.getState().openDetails(lastPrewarmOpId)}
            >
              View Details
            </Button>
          )}
        </div>
      )}

      {orphanedCount > 0 && (
        <div
          data-testid="orphaned-host-data-summary"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-status-warning-border bg-status-warning-bg px-3 py-2 text-xs text-text-secondary"
        >
          <span>
            <span className="font-medium text-status-warning">Orphaned data:</span>{" "}
            leftover data from {orphanedCount}{" "}
            {orphanedCount === 1 ? "deleted server" : "deleted servers"} ({formatBytes(orphanedBytes)})
            {" "}can be reclaimed.
          </span>
          <Button
            type="button"
            data-testid="clean-orphaned-data-btn"
            variant="secondary"
            size="sm"
            icon="trash"
            disabled={!canWrite || purgeOrphans.isPending}
            onClick={() => setOrphanCleanOpen(true)}
          >
            Clean Orphaned Data
          </Button>
        </div>
      )}

      {entriesQuery.isLoading ? (
        <div className="space-y-2">
          <Skeleton className="h-9 w-full" />
          <Skeleton className="h-9 w-full" />
        </div>
      ) : entriesQuery.isError ? (
        <ErrorState
          title="Could not load loader cache"
          message={errorMessage(entriesQuery.error)}
          onRetry={() => entriesQuery.refetch()}
        />
      ) : entries.length === 0 ? (
        <p className="rounded-lg bg-surface-page/70 px-4 py-4 text-xs text-text-muted">
          No cached loaders yet. Loaders cache automatically when you create or upgrade a server.
        </p>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-border-subtle">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-border-subtle bg-surface-page/70 text-left text-xs text-text-muted">
                <th className="px-3 py-2 font-medium">Loader</th>
                <th className="px-3 py-2 font-medium">Minecraft</th>
                <th className="px-3 py-2 font-medium">Build</th>
                <th className="px-3 py-2 font-medium">Java</th>
                <th className="tabular-nums px-3 py-2 font-medium">Size</th>
                <th className="px-3 py-2 font-medium">Status</th>
                <th className="px-3 py-2 font-medium">Used By (servers)</th>
                <th className="px-3 py-2 font-medium"><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border-subtle">
              {entries.map((entry) => (
                <tr key={entry.lec_key} className="hover:bg-surface-hover/50 transition-colors">
                  <td className="px-3 py-2.5" title={entry.lec_key}>
                    <LoaderBadge loader={entry.loader_id} />
                  </td>
                  <td className="px-3 py-2.5 font-mono text-xs text-text-primary">
                    {entry.mc_version}
                  </td>
                  <td className="px-3 py-2.5 font-mono text-xs text-text-secondary" title={entry.lec_key}>
                    {entry.loader_version}
                  </td>
                  <td className="px-3 py-2.5 font-mono text-xs text-text-secondary">
                    {entry.java_major != null ? `Java ${entry.java_major}` : "—"}
                  </td>
                  <td className="px-3 py-2.5 font-mono text-xs text-text-secondary">
                    {formatBytes(entry.size_bytes)}
                  </td>
                  <td className="px-3 py-2.5 text-xs">
                    {entry.ready_on_disk ? (
                      <span className="inline-flex items-center gap-1 rounded-full border border-status-success-border bg-status-success-bg px-2 py-0.5 text-[11px] font-medium text-status-success">
                        <Icon name="check" size={11} />
                        Ready
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 rounded-full border border-status-warning-border bg-status-warning-bg px-2 py-0.5 text-[11px] font-medium text-status-warning">
                        {entry.status}
                      </span>
                    )}
                  </td>
                  <td className="px-3 py-2.5 text-xs">
                    {referenceStatus(entry) === "orphaned" ? (
                      <span
                        data-testid={`orphaned-data-badge-${entry.lec_key}`}
                        title="Leftover data from a deleted server"
                        className="inline-flex items-center gap-1 rounded-full border border-status-warning-border bg-status-warning-bg px-2 py-0.5 font-medium text-status-warning"
                      >
                        <Icon name="alert" size={11} />
                        Orphaned data
                      </span>
                    ) : entry.used_by.length > 0 ? (
                      <ul className="space-y-0.5">
                        {entry.used_by.map((server) => (
                          <li key={server.server_id}>
                            <Link className="text-text-accent hover:underline" to={`/servers/${encodeURIComponent(server.server_id)}`}>
                              {server.name}
                            </Link>
                          </li>
                        ))}
                      </ul>
                    ) : <span className="rounded-full bg-surface-muted px-2 py-0.5 text-text-muted">Unused</span>}
                  </td>
                  <td className="px-3 py-2.5">
                    <IconButton
                      icon="trash"
                      size="sm"
                      aria-label={`Delete cached loader ${entry.lec_key}`}
                      title="Delete cached loader"
                      disabled={!canWrite || removeEntry.isPending}
                      onClick={() => {
                        const status = referenceStatus(entry);
                        if (status === "in_use" || status === "orphaned") {
                          setPendingDeleteEntry(entry);
                        } else {
                          removeEntry.mutate({ entry, confirmed: false });
                        }
                      }}
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <PreWarmCacheModal
        open={prewarmOpen}
        onClose={() => setPrewarmOpen(false)}
        onSuccess={handlePrewarmSuccess}
      />
      <CleanCacheModal
        open={cleanOpen}
        onClose={() => setCleanOpen(false)}
        onSuccess={handleGcSuccess}
      />
      <ConfirmDialog
        open={pendingDeleteEntry !== null}
        title="Delete cached loader?"
        description={
          pendingDeleteEntry && referenceStatus(pendingDeleteEntry) === "orphaned"
            ? "This loader is only referenced by leftover data from a deleted server. Deleting it removes the cached loader. Leftover server data can be cleaned separately with Clean Orphaned Data."
            : "Servers using this loader keep their existing files. ONX may need to download or rebuild the loader the next time it is needed."
        }
        confirmLabel="Delete cached loader"
        isPending={removeEntry.isPending}
        onCancel={() => setPendingDeleteEntry(null)}
        onConfirm={() => {
          if (pendingDeleteEntry) {
            removeEntry.mutate({
              entry: pendingDeleteEntry,
              confirmed: referenceStatus(pendingDeleteEntry) === "in_use",
            });
          }
        }}
      />
      <ConfirmDialog
        open={orphanCleanOpen}
        title="Clean orphaned data?"
        description={`This removes leftover data from ${orphanedCount} deleted ${orphanedCount === 1 ? "server" : "servers"} (${formatBytes(orphanedBytes)}), then deletes cached loaders and files that are no longer referenced. Live servers and backups keep the data they reference.`}
        confirmLabel="Clean Orphaned Data"
        isPending={purgeOrphans.isPending}
        onCancel={() => setOrphanCleanOpen(false)}
        onConfirm={() => purgeOrphans.mutate()}
      />
    </section>
  );
}

function ModpackFileCacheCard({ canWrite }: { canWrite: boolean }) {
  const client = useQueryClient();
  const [confirm, setConfirm] = useState(false);
  const api = createAuthenticatedApi();
  const usage = useQuery({
    queryKey: queryKeys.p55.cacheUsage(),
    queryFn: () => api.getCacheUsage(),
    staleTime: 30_000,
  });
  const clean = useMutation({
    mutationFn: () => api.gcLecEntries({ scope: "modpacks", min_age_days: 7 }),
    onSuccess: (result) => {
      setConfirm(false);
      toast("success", "Modpack cache cleaned",
        `${result.pruned_cas_digests.length} cached files removed · ${formatBytes(result.freed_bytes)} freed`);
      return client.invalidateQueries({ queryKey: queryKeys.p55.cacheUsage() });
    },
    onError: (error) => toast("error", "Modpack cache cleanup failed", errorMessage(error)),
  });

  return (
    <section className="rounded-xl border border-border-subtle bg-surface-card p-5 space-y-3">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1">
          <h3 className="flex items-center gap-2 text-sm font-semibold text-text-primary">
            <Icon name="database" size={16} className="text-text-accent" />
            Modpack File Cache
          </h3>
          <p className="text-xs text-text-muted">Shared downloads and files used by saved server versions.</p>
        </div>
        <Button size="sm" variant="secondary" icon="trash" disabled={!canWrite || !usage.data || clean.isPending} onClick={() => setConfirm(true)}>
          Clean Modpack Cache
        </Button>
      </div>
      {usage.data ? (
        <p className="text-sm font-medium text-text-secondary">
          {formatBytes(usage.data.modpack_bytes)} · {usage.data.modpack_file_count} cached files
        </p>
      ) : usage.isError ? (
        <ErrorState title="Could not load cache usage" message={errorMessage(usage.error)} onRetry={() => usage.refetch()} />
      ) : <Skeleton className="h-5 w-36" />}
      <ConfirmDialog
        open={confirm}
        title="Clean Modpack Cache?"
        description="Removes unreferenced cache files at least 7 days old. Live servers, saved versions, and local snapshots keep the files they reference."
        confirmLabel="Clean Modpack Cache"
        isPending={clean.isPending}
        onConfirm={() => clean.mutate()}
        onCancel={() => setConfirm(false)}
      />
    </section>
  );
}

export function ModpacksCacheTab() {
  const { canWriteSettings } = useSettingsPermissions();

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold text-text-primary">Modpacks &amp; Cache</h2>
          <p className="text-sm text-text-muted mt-0.5">
            CurseForge access, cached loaders, and shared modpack files.
          </p>
        </div>
        {!canWriteSettings && (
          <span className="inline-flex items-center gap-1.5 rounded-full border border-border-subtle bg-surface-muted px-3 py-1 text-xs font-medium text-text-muted self-start">
            <Icon name="lock" size={12} />
            Read-only access
          </span>
        )}
      </div>

      <CurseForgeCard canWrite={canWriteSettings} />
      <LoaderCacheCard canWrite={canWriteSettings} />
      <ModpackFileCacheCard canWrite={canWriteSettings} />
    </div>
  );
}

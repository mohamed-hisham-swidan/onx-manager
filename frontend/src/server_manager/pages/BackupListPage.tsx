import { useDeferredValue, useMemo, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { FilterPopover } from "@/components/ui/FilterPopover";
import { notice } from "@/server_manager/utils/notice";
import {
  useBackupsList,
  useSchedulesList,
  useDeleteBackup,
  useRestoreBackup,
  useVerifyBackup,
} from "@/server_manager/hooks/useBackups";
import { useServersList } from "@/server_manager/hooks/useServers";
import { Icon } from "@/components/ui/Icon";
import { PageHeader } from "@/components/ui/PageHeader";
import { SearchInput } from "@/components/ui/SearchInput";
import { EmptyState, ErrorState } from "@/components/ui/States";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { TableSkeleton } from "@/components/Skeleton";
import { HashBadge } from "@/components/ui/HashBadge";
import { toast } from "@/stores/toastStore";
import { formatBytes, formatDateTime, formatRelativeTime } from "@/server_manager/utils/format";
import { BackupStatsStrip } from "@/server_manager/components/backups/BackupStatsStrip";
import { CreateBackupModal } from "@/server_manager/components/backups/CreateBackupModal";
import { BackupDetailsModal } from "@/server_manager/components/backups/BackupDetailsModal";
import { SecretVaultBridgeModal } from "@/server_manager/components/backups/SecretVaultBridgeModal";
import { BackupSchedulesTab, CreateScheduleModal } from "@/server_manager/components/backups/BackupSchedulesTab";
import {
  formatShortDateTime,
  getScopeMeta,
  getStatusMeta,
  getTierMeta,
  isActiveBackupSchedule,
  isForbiddenError,
  resolveBackupServer,
  useBackupPermissions,
} from "@/server_manager/components/backups/backupUtils";
import type { BackupResponse, VerifyBackupResponse } from "@/types";

const STATUS_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "all", label: "All statuses" },
  { value: "completed", label: "Completed" },
  { value: "in_progress", label: "In Progress" },
  { value: "pending", label: "Pending" },
  { value: "failed", label: "Failed" },
  { value: "failed_timeout", label: "Timed Out" },
];

const TIER_OPTIONS: Array<{ value: "all" | "tier_1" | "tier_2"; label: string }> = [
  { value: "all", label: "All types" },
  { value: "tier_1", label: "Quick Snapshot" },
  { value: "tier_2", label: "Encrypted Archive" },
];

function errorMessage(error: unknown): string {
  return notice(error, "Could not complete the backup action. Try again.");
}

function restoreDescription(verification?: VerifyBackupResponse | null): string {
  if (verification?.valid && verification.artifact_matches !== false) {
    return "Replaces current server files with this byte-verified backup.";
  }
  return "Replaces current server files with this backup. Run an integrity check first if you want to verify artifact bytes before restoring.";
}

function getBackupOrigin(b: BackupResponse): "user" | "system" {
  return b.origin ?? (b.pinned ? "system" : "user");
}

export function BackupListPage() {
  const navigate = useNavigate();
  const { serverId: routeServerId } = useParams<{ serverId: string }>();
  const isServerScoped = Boolean(routeServerId);
  const [searchParams, setSearchParams] = useSearchParams();
  const activeTab = searchParams.get("tab") === "schedules" ? "schedules" : "list";
  const deepLinkedServerId = searchParams.get("server_id") ?? searchParams.get("server");

  const backupsQuery = useBackupsList();
  const serversQuery = useServersList();
  const rawBackups = backupsQuery.data;
  const backups = useMemo(
    () =>
      rawBackups && routeServerId
        ? rawBackups.filter((b) => b.server_id === routeServerId)
        : rawBackups,
    [rawBackups, routeServerId],
  );
  const servers = serversQuery.data;
  const serversResolved = servers !== undefined;

  const restoreBackup = useRestoreBackup();
  const verifyBackup = useVerifyBackup();
  const deleteBackup = useDeleteBackup();
  const { canCreate, canManageSchedules, canManageForServer } =
    useBackupPermissions(routeServerId);

  const [showCreate, setShowCreate] = useState(false);
  const [vaultOpen, setVaultOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const serverFilter = routeServerId ?? deepLinkedServerId ?? "all";
  const scopedFilterServerId =
    serverFilter !== "all" && serverFilter !== "deleted" ? serverFilter : undefined;
  const schedulesQuery = useSchedulesList();
  const activeSchedulesCount = schedulesQuery.data?.filter((job) =>
    isActiveBackupSchedule(job) && (!scopedFilterServerId || job.params?.server_id === scopedFilterServerId),
  ).length;
  const [showSchedule, setShowSchedule] = useState(false);
  const scheduling = activeTab === "schedules";
  const canAdd = scheduling ? canManageSchedules && !isForbiddenError(schedulesQuery.error) : canCreate;
  const [statusFilter, setStatusFilter] = useState("all");
  const [tierFilter, setTierFilter] = useState("all");
  const [originFilter, setOriginFilter] = useState<"all" | "user" | "system">("all");
  const [deleteTarget, setDeleteTarget] = useState<BackupResponse | null>(null);
  const [restoreTarget, setRestoreTarget] = useState<BackupResponse | null>(null);
  const [detailsBackupId, setDetailsBackupId] = useState<string | null>(null);
  const detailsBackup = useMemo(
    () => (detailsBackupId ? (backups ?? []).find((b) => b.backup_id === detailsBackupId) ?? null : null),
    [backups, detailsBackupId],
  );
  const setDetailsBackup = (b: BackupResponse | null) => setDetailsBackupId(b?.backup_id ?? null);
  const [verifyingId, setVerifyingId] = useState<string | null>(null);
  const [verifyResults, setVerifyResults] = useState<Record<string, VerifyBackupResponse>>({});

  const serverList = useMemo(() => servers ?? [], [servers]);
  const serverMap = useMemo(
    () => new Map(serverList.map((s) => [s.server_id, s.name])),
    [serverList],
  );
  const serverObjMap = useMemo(
    () => new Map(serverList.map((s) => [s.server_id, s])),
    [serverList],
  );

  const hasDeletedServerBackups = useMemo(() => {
    if (!backups || !serversResolved) return false;
    return backups.some(
      (b) => b.server_deleted || (!serverMap.has(b.server_id) && !b.server_name),
    );
  }, [backups, serversResolved, serverMap]);

  const hasActiveFilters = Boolean(
    searchQuery.trim() ||
      (!isServerScoped && serverFilter !== "all") ||
      statusFilter !== "all" ||
      tierFilter !== "all" ||
      originFilter !== "all",
  );

  const serverScopedBackups = useMemo(() => {
    if (!backups) return backups;
    if (serverFilter === "all") return backups;
    if (serverFilter === "deleted") {
      return backups.filter(
        (b) => resolveBackupServer(b, serverMap, serversResolved).deleted,
      );
    }
    return backups.filter((b) => b.server_id === serverFilter);
  }, [backups, serverFilter, serverMap, serversResolved]);

  const originCounts = useMemo(() => {
    const list = serverScopedBackups ?? [];
    let userCount = 0;
    let systemCount = 0;
    for (const b of list) {
      if (getBackupOrigin(b) === "system") {
        systemCount += 1;
      } else {
        userCount += 1;
      }
    }
    return { totalCount: list.length, userCount, systemCount };
  }, [serverScopedBackups]);

  const deferredSearchQuery = useDeferredValue(searchQuery);

  const filtered = useMemo(() => {
    const q = deferredSearchQuery.trim().toLowerCase();
    return (serverScopedBackups ?? []).filter((b) => {
      const resolved = resolveBackupServer(b, serverMap, serversResolved);

      if (originFilter !== "all" && getBackupOrigin(b) !== originFilter) {
        return false;
      }

      if (statusFilter !== "all") {
        if (statusFilter === "in_progress") {
          if (b.status !== "in_progress" && b.status !== "running") return false;
        } else if (b.status !== statusFilter) {
          return false;
        }
      }

      if (tierFilter !== "all" && b.tier !== tierFilter) {
        return false;
      }

      if (q) {
        const haystack = [
          resolved.name,
          b.backup_id,
          b.backup_type,
          b.error_message,
          getTierMeta(b.tier).label,
        ]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(q)) return false;
      }

      return true;
    });
  }, [
    serverScopedBackups,
    originFilter,
    statusFilter,
    tierFilter,
    deferredSearchQuery,
    serverMap,
    serversResolved,
  ]);

  function handleTabChange(nextTab: "list" | "schedules") {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (nextTab === "list") {
          next.delete("tab");
        } else {
          next.set("tab", nextTab);
        }
        return next;
      },
      { replace: true },
    );
  }

  function handleServerFilterChange(nextServer: string) {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete("server");
        if (nextServer === "all") {
          next.delete("server_id");
        } else {
          next.set("server_id", nextServer);
        }
        return next;
      },
      { replace: true },
    );
  }

  function clearAllFilters() {
    setSearchQuery("");
    setStatusFilter("all");
    setTierFilter("all");
    setOriginFilter("all");
    if (!isServerScoped) {
      handleServerFilterChange("all");
    }
  }

  function handleFilterFailed() {
    if (scheduling) handleTabChange("list");
    setSearchQuery("");
    setTierFilter("all");
    setOriginFilter("all");
    const hasPlainFailed = (serverScopedBackups ?? []).some((b) => b.status === "failed");
    setStatusFilter(hasPlainFailed ? "failed" : "failed_timeout");
  }

  function handleConfirmRestore() {
    if (!restoreTarget) return;
    restoreBackup.mutate(restoreTarget.backup_id, {
      onSuccess: (result) => {
        const deferred = Boolean((result as Record<string, unknown> | null)?.deferred);
        if (deferred) {
          toast(
            "info",
            "Restore Scheduled",
            "Server is active. Restore is queued and will apply automatically on the next server start or restart.",
          );
        } else {
          toast("success", "Restore Started", "Restoring server data from backup.");
        }
      },
      onError: (err) => toast("error", "Restore failed", errorMessage(err)),
      onSettled: () => setRestoreTarget(null),
    });
  }

  async function handleVerify(backup: BackupResponse) {
    setVerifyingId(backup.backup_id);
    try {
      const result = await verifyBackup.mutateAsync(backup.backup_id);
      setVerifyResults((prev) => ({ ...prev, [backup.backup_id]: result }));
      toast(
        result.valid ? "success" : "error",
        result.valid ? "Backup verified" : "Backup integrity failed",
        result.artifact_error ? notice(result.artifact_error, "Check the backup file and try again.") : undefined,
      );
    } catch (err) {
      toast("error", "Verification failed", errorMessage(err));
    } finally {
      setVerifyingId(null);
    }
  }

  function handleUnpin(backup: BackupResponse) {
    deleteBackup.mutate(
      { backupId: backup.backup_id, unpinOnly: true },
      {
        onSuccess: () => {
          toast(
            "success",
            "Backup unpinned",
            "The safety lock was released. The backup was kept.",
          );
        },
        onError: (err) => toast("error", "Unpin failed", errorMessage(err)),
      },
    );
  }

  function handleConfirmDelete() {
    if (!deleteTarget) return;
    const force = Boolean(deleteTarget.pinned);
    deleteBackup.mutate(
      { backupId: deleteTarget.backup_id, force },
      {
        onSuccess: () => {
          toast("success", "Backup deleted", "The backup was removed.");
          if (detailsBackup?.backup_id === deleteTarget.backup_id) {
            setDetailsBackup(null);
          }
        },
        onError: (err) => toast("error", "Delete failed", errorMessage(err)),
        onSettled: () => setDeleteTarget(null),
      },
    );
  }

  const restoreTargetServer = restoreTarget
    ? serverObjMap.get(restoreTarget.server_id)
    : undefined;
  const restoreTargetRunning =
    restoreTargetServer?.status === "running" || restoreTargetServer?.status === "starting";

  return (
    <div className="w-full space-y-4">
      {/* Header Row */}
      <PageHeader
        title="Backups"
        description={routeServerId ? `All backups for ${serverMap.get(routeServerId) ?? routeServerId}. This list is not filtered by branch.` : "Snapshots, encrypted archives, and automated backup schedules."}
        icon="backup"
        className="mb-0"
        actions={
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={() => {
                if (
                  scopedFilterServerId &&
                  serverObjMap.get(scopedFilterServerId)?.mode === "advanced"
                ) {
                  navigate(`/servers/${scopedFilterServerId}/versioning?openVault=true`);
                  return;
                }
                setVaultOpen(true);
              }}
              aria-label="Secret Vault"
              className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-3.5 py-2 text-xs font-medium text-text-primary hover:bg-surface-hover transition-colors cursor-pointer shadow-2xs"
            >
              <Icon name="lock" size={14} />
              <span>Secret Vault</span>
            </button>

            <button
              type="button"
              onClick={() => scheduling ? setShowSchedule(true) : setShowCreate(true)}
              disabled={!canAdd}
              title={!canAdd ? `You do not have permission to create ${scheduling ? "schedules" : "backups"}` : undefined}
              className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3.5 py-2 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-40 disabled:cursor-not-allowed shadow-2xs transition-colors cursor-pointer"
            >
              <Icon name="plus" size={14} />
              <span>{scheduling ? "New Schedule" : "New Backup"}</span>
            </button>
          </div>
        }
      />

      {/* Underline Tab Bar */}
      <div
        role="tablist"
        aria-label="Backups sections"
        className="flex items-center gap-6 border-b border-border-subtle"
      >
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "list"}
          onClick={() => handleTabChange("list")}
          className={`relative px-2 py-2.5 text-sm font-medium transition-colors cursor-pointer inline-flex items-center gap-2 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-border-focus ${
            activeTab === "list"
              ? "text-text-primary font-semibold"
              : "text-text-muted hover:text-text-primary"
          }`}
        >
          <span>Backups</span>
          {serverScopedBackups && (
            <span className="rounded-full bg-surface-muted px-2 py-0.5 text-[11px] font-mono tabular-nums text-text-secondary">
              {serverScopedBackups.length}
            </span>
          )}
          {activeTab === "list" && (
            <span
              aria-hidden="true"
              className="absolute inset-x-0 bottom-0 h-0.5 rounded-full bg-accent-primary"
            />
          )}
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "schedules"}
          onClick={() => handleTabChange("schedules")}
          className={`relative px-2 py-2.5 text-sm font-medium transition-colors cursor-pointer inline-flex items-center gap-2 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-border-focus ${
            activeTab === "schedules"
              ? "text-text-primary font-semibold"
              : "text-text-muted hover:text-text-primary"
          }`}
        >
          <span>Schedules</span>
          <span className="rounded-full bg-surface-muted px-2 py-0.5 text-[11px] font-mono tabular-nums text-text-secondary">
            {activeSchedulesCount ?? "—"}
          </span>
          {activeTab === "schedules" && (
            <span
              aria-hidden="true"
              className="absolute inset-x-0 bottom-0 h-0.5 rounded-full bg-accent-primary"
            />
          )}
        </button>
      </div>

      {!backupsQuery.isLoading && !backupsQuery.error && (
        <BackupStatsStrip
          backups={serverScopedBackups ?? []}
          serverMap={serverMap}
          serversResolved={serversResolved}
          onFilterFailed={handleFilterFailed}
          activeSchedulesCount={activeSchedulesCount}
          onSchedules={scheduling ? undefined : () => handleTabChange("schedules")}
        />
      )}

      {activeTab === "schedules" ? (
        <BackupSchedulesTab
          schedulesQuery={schedulesQuery}
          serverMap={serverMap}
          canManageSchedules={canManageSchedules}
          scopedServerId={scopedFilterServerId}
        />
      ) : backupsQuery.isLoading ? (
        <TableSkeleton rows={6} cols={6} />
      ) : backupsQuery.error ? (
        <ErrorState
          message={notice(backupsQuery.error, "Could not load backups. Try again.")}
          onRetry={() => {
            backupsQuery.refetch?.();
            serversQuery.refetch?.();
          }}
        />
      ) : backups && backups.length === 0 ? (
        <EmptyState
          icon="backup"
          title="No backups yet"
          description="Create your first quick snapshot or encrypted archive to protect your worlds."
        />
      ) : (
        <>
          {/* Filter Toolbar */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="relative flex min-w-0 basis-full flex-wrap items-center gap-2.5 sm:flex-1">
              {/* Search Input */}
              <SearchInput
                size="sm"
                aria-label="Search backups"
                value={searchQuery}
                onChange={setSearchQuery}
                placeholder="Search backups"
                containerClassName="min-w-0 grow basis-56"
                inputClassName="bg-surface-card text-sm focus:ring-2 shadow-2xs"
              />

              <div
                role="group"
                aria-label="Filter by backup origin"
                className="inline-flex items-center rounded-lg border border-border-subtle bg-surface-elevated p-0.5"
              >
                {(
                  [
                    { value: "all", label: "All", count: originCounts.totalCount },
                    { value: "user", label: "User", count: originCounts.userCount },
                    { value: "system", label: "System Safety", count: originCounts.systemCount },
                  ] as const
                ).map((opt) => {
                  const active = originFilter === opt.value;
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      aria-pressed={active}
                      onClick={() => setOriginFilter(opt.value)}
                      className={`whitespace-nowrap rounded-md px-2.5 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
                        active
                          ? "bg-surface-card text-text-primary shadow-2xs"
                          : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
                      }`}
                    >
                      {opt.label} ({opt.count})
                    </button>
                  );
                })}
              </div>

              <FilterPopover count={Number(!isServerScoped && serverFilter !== "all") + Number(statusFilter !== "all") + Number(tierFilter !== "all")}>
                {!isServerScoped && (
                  <label>Server
                    <select aria-label="Filter by server" value={serverFilter} onChange={(e) => handleServerFilterChange(e.target.value)}>
                      <option value="all">All servers</option>
                      {serverList.map((s) => <option key={s.server_id} value={s.server_id}>{s.name}</option>)}
                      {hasDeletedServerBackups && <option value="deleted">Deleted servers</option>}
                    </select>
                  </label>
                )}
                <label>Status
                  <select aria-label="Filter by status" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
                    {STATUS_OPTIONS.map((opt) => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
                  </select>
                </label>
                <label>Type
                  <select aria-label="Filter by type" value={tierFilter} onChange={(e) => setTierFilter(e.target.value)}>
                    {TIER_OPTIONS.map((opt) => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
                  </select>
                </label>
              </FilterPopover>
            </div>

            <div className="flex items-center gap-3 text-xs text-text-muted">
              <span className="tabular-nums">
                Showing {filtered.length} of {(serverScopedBackups ?? []).length}
              </span>
              {hasActiveFilters && (
                <button
                  type="button"
                  onClick={clearAllFilters}
                  className="rounded-md px-2 py-1 font-medium text-text-accent hover:bg-surface-hover transition-colors cursor-pointer"
                >
                  Clear filters
                </button>
              )}
            </div>
          </div>

          {filtered.length === 0 ? (
            <EmptyState
              icon="search"
              title="No matching backups"
              description="No backups match your current search or filter selection."
              action={
                hasActiveFilters ? (
                  <button
                    type="button"
                    onClick={clearAllFilters}
                    className="rounded-lg border border-border-default bg-surface-card px-3.5 py-2 text-xs font-medium text-text-primary hover:bg-surface-hover cursor-pointer"
                  >
                    Clear filters
                  </button>
                ) : undefined
              }
            />
          ) : (
            <>
              {/* Desktop Table */}
              <div className="hidden md:block overflow-x-auto rounded-xl border border-border-subtle bg-surface-card shadow-2xs">
                <table className="w-full border-collapse text-sm text-text-primary max-xl:[&_td]:px-2 max-xl:[&_th]:px-2 [&_td:nth-child(3)]:whitespace-nowrap [&_td:nth-child(4)]:whitespace-nowrap [&_td:nth-child(5)]:whitespace-nowrap">
                  <thead>
                    <tr className="border-b border-border-subtle bg-surface-muted/40 text-xs font-medium text-text-muted">
                    {!isServerScoped && <th className="px-4 py-3 text-left">Server</th>}
                      <th className="px-4 py-3 text-left">Backup</th>
                      <th className="px-4 py-3 text-left">Status</th>
                      <th className="px-4 py-3 text-left">Size</th>
                      <th className="px-4 py-3 text-left">Created</th>
                      <th className="px-4 py-3 text-right">Actions</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border-subtle">
                    {filtered.map((b) => {
                      const server = resolveBackupServer(b, serverMap, serversResolved);
                      const tierMeta = getTierMeta(b.tier);
                      const scopeMeta = getScopeMeta(b.backup_type);
                      const statusMeta = getStatusMeta(b.status);
                      const verification = verifyResults[b.backup_id];
                      const isRowVerifying = verifyingId === b.backup_id;
                      const isActivelyLocked = Boolean(
                        b.pinned && b.can_unpin === false && !b.server_deleted,
                      );
                      const canUnlockOrForceDelete = Boolean(
                        b.pinned && !isActivelyLocked && canManageForServer(b.server_id),
                      );

                      return (
                        <tr
                          key={b.backup_id}
                          onClick={() => setDetailsBackup(b)}
                          className="transition-colors hover:bg-surface-hover/50 cursor-pointer"
                        >
                      {!isServerScoped && <td className="px-4 py-3">
                            <div className="flex flex-col gap-1 items-start">
                              {server.deleted ? (
                                <span className="inline-flex items-center rounded-md bg-surface-muted px-2 py-0.5 text-xs font-medium text-text-muted">
                                  Deleted Server
                                </span>
                              ) : (
                                <Link to={`/servers/${b.server_id}/backups`} onClick={(e) => e.stopPropagation()}
                                  className="font-semibold text-text-primary hover:text-text-accent hover:underline">
                                  {server.name}
                                </Link>
                              )}
                              <HashBadge hash={b.backup_id} />
                            </div>
                          </td>}

                          <td className="px-4 py-3">
                            <div className="flex flex-wrap items-center gap-2">
                          {isServerScoped && <HashBadge hash={b.backup_id} />}
                              <span
                                className={`whitespace-nowrap rounded-full px-2.5 py-0.5 text-xs font-medium border ${
                                  b.tier === "tier_2"
                                    ? "bg-surface-elevated text-text-primary border-border-default"
                                    : "bg-surface-muted text-text-secondary border-border-subtle"
                                }`}
                                title={tierMeta.subtitle}
                              >
                                {tierMeta.label}
                              </span>
                              <span className="text-xs font-medium text-text-secondary">
                                {scopeMeta.shortLabel}
                              </span>
                              {b.pinned && (
                                <span
                                  className="inline-flex items-center gap-1 rounded-full border border-border-subtle bg-surface-elevated px-2 py-0.5 text-[11px] font-medium text-text-muted"
                                  title={
                                    isActivelyLocked
                                      ? "Locked while an upgrade or refresh is active. Confirm or discard the upgrade first."
                                      : "System safety snapshot — no active upgrade requires this lock. You can unpin or delete it to free disk space."
                                  }
                                >
                                  <Icon name="lock" size={10} />
                                  <span>
                                    {getBackupOrigin(b) === "system"
                                      ? "Upgrade Safety"
                                      : "Pinned"}
                                  </span>
                                </span>
                              )}
                            </div>
                          </td>

                          <td className="px-4 py-3">
                            <div className="space-y-1">
                              <span
                                className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-semibold ${statusMeta.badgeClass}`}
                              >
                                <span
                                  className={`mr-1.5 h-1.5 w-1.5 rounded-full bg-current ${
                                    statusMeta.pulse ? "animate-pulse" : "opacity-80"
                                  }`}
                                  aria-hidden="true"
                                />
                                {statusMeta.label}
                              </span>
                              {b.error_message && (
                                <div className="flex items-center gap-1.5 text-xs text-text-muted max-w-[220px]">
                                  <span className="truncate">{notice(b.error_message, "Check backup details.")}</span>
                                </div>
                              )}
                            </div>
                          </td>

                          <td className="px-4 py-3 font-mono text-xs tabular-nums text-text-secondary">
                            {formatBytes(b.size_bytes)}
                          </td>

                          <td
                            className="px-4 py-3"
                            title={formatDateTime(b.created_at)}
                          >
                            <div className="text-xs font-medium text-text-primary">
                              {formatRelativeTime(b.created_at) || "just now"}
                            </div>
                            <div className="text-[11px] text-text-muted">
                              {formatShortDateTime(b.created_at)}
                            </div>
                          </td>

                          <td
                            className="px-4 py-3"
                            onClick={(e) => e.stopPropagation()}
                          >
                            <div className="flex items-center justify-end gap-1.5">
                              {b.status === "completed" &&
                                !server.deleted &&
                                canManageForServer(b.server_id) && (
                                <button
                                  type="button"
                                  onClick={() => setRestoreTarget(b)}
                                  disabled={restoreBackup.isPending}
                                  aria-label={`Restore ${b.backup_id}`}
                                  title="Restore Backup"
                                  className="inline-flex items-center gap-1 rounded-md border border-border-subtle px-2.5 py-1 text-xs font-medium text-text-secondary hover:bg-surface-hover hover:text-text-primary disabled:opacity-40 cursor-pointer"
                                >
                                  <Icon name="restart" size={13} />
                                  <span>Restore</span>
                                </button>
                              )}

                              {b.status === "completed" && (
                                <button
                                  type="button"
                                  onClick={() =>
                                    verification
                                      ? setDetailsBackup(b)
                                      : handleVerify(b)
                                  }
                                  disabled={isRowVerifying}
                                  aria-label={`Verify ${b.backup_id}`}
                                  title={
                                    verification
                                      ? verification.valid
                                        ? "Verified — click to inspect details"
                                        : verification.artifact_error ?? "Invalid — click to inspect details"
                                      : "Verify integrity"
                                  }
                                  className={`inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-xs font-medium transition-colors disabled:opacity-40 cursor-pointer ${
                                    verification
                                      ? verification.valid
                                        ? "border-status-success-border bg-status-success-bg text-status-success"
                                        : "border-status-danger-border bg-status-danger-bg text-status-danger"
                                      : "border-border-default bg-surface-elevated text-text-secondary hover:bg-surface-hover hover:text-text-primary"
                                  }`}
                                >
                                  {isRowVerifying ? (
                                    <span
                                      className="inline-block h-3 w-3 animate-spin rounded-full border-2 border-current border-t-transparent"
                                      aria-hidden="true"
                                    />
                                  ) : (
                                    <Icon
                                      name={verification && !verification.valid ? "alert" : "check"}
                                      size={13}
                                    />
                                  )}
                                  <span>
                                    {isRowVerifying
                                      ? "Verifying..."
                                      : verification
                                      ? verification.valid
                                        ? "Verified"
                                        : "Invalid"
                                      : "Verify"}
                                  </span>
                                </button>
                              )}

                              <button
                                type="button"
                                onClick={() => setDetailsBackup(b)}
                                aria-label={`Details ${b.backup_id}`}
                                title="Inspect backup details"
                                className="rounded-md p-1.5 text-text-muted transition-colors hover:bg-surface-hover hover:text-text-primary cursor-pointer"
                              >
                                <Icon name="info" size={15} />
                              </button>

                              {canUnlockOrForceDelete && (
                                <button
                                  type="button"
                                  onClick={() => handleUnpin(b)}
                                  disabled={deleteBackup.isPending}
                                  aria-label="Unpin backup"
                                  title="Unpin backup"
                                  data-testid={`unpin-backup-${b.backup_id}`}
                                  className="inline-flex items-center gap-1 rounded-md border border-border-default bg-surface-elevated px-2 py-1 text-xs font-medium text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
                                >
                                  <Icon name="lock" size={12} />
                                  <span>Unpin</span>
                                </button>
                              )}

                              {canManageForServer(b.server_id) && (
                                <button
                                  type="button"
                                  onClick={() => setDeleteTarget(b)}
                                  disabled={
                                    !canManageForServer(b.server_id) ||
                                    isActivelyLocked ||
                                    deleteBackup.isPending
                                  }
                                  aria-label="Delete backup"
                                  title={
                                    isActivelyLocked
                                      ? "Locked while an upgrade or refresh is active. Confirm or discard the upgrade first."
                                      : "Delete backup"
                                  }
                                  className="rounded-md p-1.5 text-text-muted transition-colors hover:bg-status-danger-bg hover:text-status-danger disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
                                >
                                  <Icon name="trash" size={15} />
                                </button>
                              )}
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              {/* Mobile Card List */}
              <div className="md:hidden space-y-3">
                {filtered.map((b) => {
                  const server = resolveBackupServer(b, serverMap, serversResolved);
                  const tierMeta = getTierMeta(b.tier);
                  const scopeMeta = getScopeMeta(b.backup_type);
                  const statusMeta = getStatusMeta(b.status);
                  const verification = verifyResults[b.backup_id];
                  const isRowVerifying = verifyingId === b.backup_id;
                  const isActivelyLocked = Boolean(
                    b.pinned && b.can_unpin === false && !b.server_deleted,
                  );
                  const rowCanManage = canManageForServer(b.server_id);
                  const canUnlockOrForceDelete = Boolean(
                    b.pinned && !isActivelyLocked && rowCanManage,
                  );

                  return (
                    <div
                      key={b.backup_id}
                      onClick={() => setDetailsBackup(b)}
                      className="rounded-xl border border-border-subtle bg-surface-card p-4 space-y-3 shadow-2xs cursor-pointer"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0 space-y-1">
                          {!isServerScoped && (server.deleted ? (
                            <span className="inline-flex items-center rounded-md bg-surface-muted px-2 py-0.5 text-xs font-medium text-text-muted">
                              Deleted Server
                            </span>
                          ) : (
                            <Link to={`/servers/${b.server_id}/backups`} onClick={(e) => e.stopPropagation()}
                              className="block truncate text-sm font-semibold text-text-primary hover:text-text-accent hover:underline">
                              {server.name}
                            </Link>
                      ))}
                          <HashBadge hash={b.backup_id} />
                        </div>
                        <span
                          className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-semibold shrink-0 ${statusMeta.badgeClass}`}
                        >
                          <span
                            className={`mr-1.5 h-1.5 w-1.5 rounded-full bg-current ${
                              statusMeta.pulse ? "animate-pulse" : "opacity-80"
                            }`}
                            aria-hidden="true"
                          />
                          {statusMeta.label}
                        </span>
                      </div>

                      <div className="flex flex-wrap items-center gap-2 text-xs text-text-secondary">
                        <span className="rounded-full border border-border-subtle bg-surface-muted px-2 py-0.5 font-medium text-text-primary">
                          {tierMeta.label}
                        </span>
                        <span>{scopeMeta.shortLabel}</span>
                        {b.pinned && (
                          <span
                            className="inline-flex items-center gap-1 rounded-full border border-border-subtle bg-surface-elevated px-2 py-0.5 text-[11px] text-text-muted"
                            title={
                              isActivelyLocked
                                ? "Locked while an upgrade or refresh is active. Confirm or discard the upgrade first."
                                : "System safety snapshot — no active upgrade requires this lock. You can unpin or delete it to free disk space."
                            }
                          >
                            <Icon name="lock" size={10} />
                            <span>
                              {getBackupOrigin(b) === "system"
                                ? "Upgrade Safety"
                                : "Pinned"}
                            </span>
                          </span>
                        )}
                        <span>·</span>
                        <span className="font-mono tabular-nums">{formatBytes(b.size_bytes)}</span>
                        <span>·</span>
                        <span>{formatRelativeTime(b.created_at) || "just now"}</span>
                      </div>

                      {b.error_message && (
                        <p className="rounded-lg border border-status-danger-border bg-status-danger-bg/40 px-2.5 py-1.5 font-mono text-[11px] text-status-danger line-clamp-2">
                          {notice(b.error_message, "Check backup details.")}
                        </p>
                      )}

                      <div
                        className="flex flex-wrap items-center justify-end gap-2 pt-2 border-t border-border-subtle"
                        onClick={(e) => e.stopPropagation()}
                      >
                        {b.status === "completed" && !server.deleted && rowCanManage && (
                          <button
                            type="button"
                            onClick={() => setRestoreTarget(b)}
                            disabled={restoreBackup.isPending}
                            className="inline-flex items-center gap-1 rounded-md border border-border-subtle px-2.5 py-1 text-xs font-medium text-text-secondary hover:bg-surface-hover disabled:opacity-40 cursor-pointer"
                          >
                            <Icon name="restart" size={12} />
                            <span>Restore</span>
                          </button>
                        )}
                        {b.status === "completed" && (
                          <button
                            type="button"
                            onClick={() =>
                              verification ? setDetailsBackup(b) : handleVerify(b)
                            }
                            disabled={isRowVerifying}
                            className="inline-flex items-center gap-1 rounded-md border border-border-default bg-surface-elevated px-2.5 py-1 text-xs font-medium text-text-secondary cursor-pointer"
                          >
                            <Icon name="check" size={12} />
                            <span>
                              {isRowVerifying
                                ? "Verifying..."
                                : verification
                                ? verification.valid
                                  ? "Verified"
                                  : "Invalid"
                                : "Verify"}
                            </span>
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => setDetailsBackup(b)}
                          className="inline-flex items-center gap-1 rounded-md border border-border-subtle px-2.5 py-1 text-xs font-medium text-text-secondary cursor-pointer"
                        >
                          <Icon name="info" size={12} />
                          <span>Details</span>
                        </button>
                        {canUnlockOrForceDelete && (
                          <button
                            type="button"
                            onClick={() => handleUnpin(b)}
                            disabled={deleteBackup.isPending}
                            aria-label="Unpin backup"
                            title="Unpin backup"
                            data-testid={`unpin-backup-${b.backup_id}`}
                            className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs text-text-secondary hover:bg-surface-hover disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
                          >
                            <Icon name="lock" size={12} />
                            <span>Unpin</span>
                          </button>
                        )}
                        {rowCanManage && (
                          <button
                            type="button"
                            onClick={() => setDeleteTarget(b)}
                            disabled={
                              !rowCanManage || isActivelyLocked || deleteBackup.isPending
                            }
                            title={
                              isActivelyLocked
                                ? "Locked while an upgrade or refresh is active. Confirm or discard the upgrade first."
                                : "Delete backup"
                            }
                            className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs text-status-danger hover:bg-status-danger-bg disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
                          >
                            <Icon name="trash" size={12} />
                            <span>Delete</span>
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            </>
          )}
        </>
      )}

      {showSchedule && (
        <CreateScheduleModal servers={serverList} serverMap={serverMap}
          scopedServerId={scopedFilterServerId} onClose={() => setShowSchedule(false)} />
      )}

      {/* Create Backup Modal */}
      <CreateBackupModal
        open={showCreate}
        onClose={() => setShowCreate(false)}
        defaultServerId={serverFilter !== "all" ? serverFilter : undefined}
        lockedServerId={routeServerId}
      />

      {/* Backup details */}
      <BackupDetailsModal
        backup={detailsBackup}
        serverMap={serverMap}
        serversResolved={serversResolved}
        verification={detailsBackup ? verifyResults[detailsBackup.backup_id] : null}
        isVerifying={Boolean(detailsBackup && verifyingId === detailsBackup.backup_id)}
        canRestore={detailsBackup ? canManageForServer(detailsBackup.server_id) : false}
        canDelete={detailsBackup ? canManageForServer(detailsBackup.server_id) : false}
        onClose={() => setDetailsBackup(null)}
        onVerify={handleVerify}
        onRestore={(b) => setRestoreTarget(b)}
        onDelete={(b) => setDeleteTarget(b)}
      />

      {/* Secret Vault Bridge Modal */}
      <SecretVaultBridgeModal
        open={vaultOpen}
        onClose={() => setVaultOpen(false)}
        servers={serverList}
        scopedServerId={scopedFilterServerId}
      />

      {/* Delete Confirmation Dialog */}
      <ConfirmDialog
        open={deleteTarget !== null}
        title="Delete backup?"
        description={
          deleteTarget
            ? deleteTarget.pinned
              ? `This pinned safety snapshot from ${formatDateTime(deleteTarget.created_at)} will be unlocked and permanently deleted to free disk space. This action cannot be undone.`
              : `Are you sure you want to delete this backup from ${formatDateTime(deleteTarget.created_at)}? This action cannot be undone.`
            : undefined
        }
        confirmLabel="Delete"
        cancelLabel="Cancel"
        variant="danger"
        isPending={deleteBackup.isPending}
        onConfirm={handleConfirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />

      {/* Restore Confirmation Dialog */}
      <ConfirmDialog
        open={restoreTarget !== null}
        title="Restore backup?"
        description={
          restoreTarget
            ? `Restore ${restoreTarget.backup_id} to ${resolveBackupServer(restoreTarget, serverMap, serversResolved).name}. ${restoreDescription(verifyResults[restoreTarget.backup_id])}`
            : undefined
        }
        confirmLabel="Restore"
        cancelLabel="Cancel"
        variant="danger"
        isPending={restoreBackup.isPending}
        onConfirm={handleConfirmRestore}
        onCancel={() => setRestoreTarget(null)}
      >
        {restoreTargetRunning && (
          <div role="status" className="notice-warning flex items-start gap-2">
            <Icon name="alert" size={14} className="shrink-0 mt-0.5" />
            <span>
              This server is currently running. Restoring now will queue the restore to apply automatically on the next server start or restart.
            </span>
          </div>
        )}
      </ConfirmDialog>
    </div>
  );
}

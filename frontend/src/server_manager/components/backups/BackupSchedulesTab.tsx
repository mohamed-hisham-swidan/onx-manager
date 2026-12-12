import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { notice } from "@/server_manager/utils/notice";
import { Icon } from "@/components/ui/Icon";
import { Modal } from "@/components/ui/Modal";
import { InlineConfirmButton } from "@/components/ui/InlineConfirmButton";
import { EmptyState, ErrorState } from "@/components/ui/States";
import { TableSkeleton } from "@/components/Skeleton";
import {
  useCreateSchedule,
  useDeleteSchedule,
} from "@/server_manager/hooks/useBackups";
import type { UseQueryResult } from "@tanstack/react-query";
import { toast } from "@/stores/toastStore";
import { formatDateTime, formatRelativeTime } from "@/server_manager/utils/format";
import {
  BACKUP_SCOPES,
  describeCronExpression,
  getScopeMeta,
  getTierMeta,
  isBackupSchedule,
  isForbiddenError,
  isValidCronExpression,
} from "./backupUtils";
import { SchedulePicker } from "./SchedulePicker";
import type { ServerResponse } from "@/server_manager/types";
import type { ScheduleResponse } from "@/types";

export interface BackupSchedulesTabProps {
  serverMap: Map<string, string>;
  canManageSchedules: boolean;
  scopedServerId?: string;
  schedulesQuery: Pick<UseQueryResult<ScheduleResponse[]>, "data" | "error" | "isLoading" | "refetch">;
}

export function BackupSchedulesTab({
  serverMap,
  canManageSchedules,
  scopedServerId,
  schedulesQuery,
}: BackupSchedulesTabProps) {
  const deleteSchedule = useDeleteSchedule();
  const backupSchedules = useMemo(
    () => (schedulesQuery.data ?? []).filter((job) =>
      isBackupSchedule(job) && (!scopedServerId || job.params?.server_id === scopedServerId),
    ),
    [schedulesQuery.data, scopedServerId],
  );

  const handleDeleteSchedule = (sched: ScheduleResponse) => {
    deleteSchedule.mutate(sched.id, {
      onSuccess: () => {
        toast("success", "Schedule deleted", `Removed schedule "${sched.name}".`);
      },
      onError: (err) => {
        toast("error", "Delete failed", notice(err, "Could not delete schedule."));
      },
    });
  };

  const readOnlyMode = !canManageSchedules || isForbiddenError(schedulesQuery.error);

  return (
    <div className="space-y-4">
      {readOnlyMode && (
        <div className="rounded-xl border border-status-info-border bg-status-info-bg/40 px-4 py-2.5 text-xs text-status-info flex items-center gap-2">
          <Icon name="lock" size={14} className="shrink-0" />
          <span>Read-only access: you do not have permission to create or delete backup schedules.</span>
        </div>
      )}

      {schedulesQuery.isLoading ? (
        <TableSkeleton rows={3} cols={6} />
      ) : schedulesQuery.error && !isForbiddenError(schedulesQuery.error) ? (
        <ErrorState
          message={notice(schedulesQuery.error, "Could not load schedules. Try again.")}
          onRetry={() => schedulesQuery.refetch()}
        />
      ) : backupSchedules.length === 0 ? (
        <EmptyState
          icon="clock"
          title="No backup schedules yet"
          description="Set up recurring snapshots or encrypted archives so your worlds stay protected automatically."
        />
      ) : (
        <>
          {/* Desktop Table */}
          <div className="hidden lg:block overflow-x-auto rounded-xl border border-border-subtle bg-surface-card shadow-2xs">
            <table className="w-full border-collapse text-sm text-text-primary [&_td]:px-3 [&_th]:px-3 [&_th]:whitespace-nowrap [&_td:nth-child(6)]:whitespace-nowrap">
              <thead>
                <tr className="border-b border-border-subtle bg-surface-muted/40 text-xs font-medium text-text-muted">
                  <th className="px-4 py-3 text-left">Schedule</th>
                  <th className="px-4 py-3 text-left">Server</th>
                  <th className="px-4 py-3 text-left">Frequency</th>
                  <th className="px-4 py-3 text-left">Backup Type</th>
                  <th className="px-4 py-3 text-left">Next Run</th>
                  <th className="px-4 py-3 text-left">Last run</th>
                  <th className="px-4 py-3 text-left">Status</th>
                  <th className="px-4 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border-subtle">
                {backupSchedules.map((sched) => {
                  const params = sched.params ?? {};
                  const srvId = typeof params.server_id === "string" ? params.server_id : "";
                  const srvName = srvId ? serverMap.get(srvId) ?? "Deleted Server" : "All / Custom";
                  const schedTier = typeof params.tier === "string" ? params.tier : "tier_1";
                  const schedScope = typeof params.backup_type === "string" ? params.backup_type : "full";
                  const tierMeta = getTierMeta(schedTier);
                  const scopeMeta = getScopeMeta(schedScope);
                  return (
                    <tr key={sched.id} className="hover:bg-surface-hover/40 transition-colors">
                      <td className="px-4 py-3 font-semibold text-text-primary">{sched.name}</td>
                      <td className="px-4 py-3 text-text-secondary">
                        {serverMap.has(srvId) ? <Link className="hover:text-text-accent hover:underline" to={`/servers/${srvId}/backups`}>{srvName}</Link> : srvName}
                      </td>
                      <td className="px-4 py-3">
                        <div className="whitespace-nowrap text-xs font-medium text-text-primary">
                          {describeCronExpression(sched.cron_expression)}
                        </div>
                        <span className="mt-1 block whitespace-nowrap font-mono text-[11px] text-text-muted">
                          {sched.cron_expression}
                        </span>
                        {sched.timezone && <span className="text-[11px] text-text-muted">{sched.timezone}</span>}
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex flex-col items-start gap-1">
                          <span className="whitespace-nowrap rounded-full border border-border-subtle bg-surface-muted px-2.5 py-0.5 text-xs font-medium text-text-primary">
                            {tierMeta.label}
                          </span>
                          <span className="text-xs text-text-muted">{scopeMeta.shortLabel}</span>
                        </div>
                      </td>
                      <td
                        className="px-4 py-3 text-xs text-text-secondary"
                        title={
                          sched.next_run_at
                            ? `${formatDateTime(sched.next_run_at)}${sched.timezone ? ` (${sched.timezone})` : ""}`
                            : undefined
                        }
                      >
                        {sched.next_run_at ? (
                          <div>
                            <div className="font-medium text-text-primary">
                              {formatRelativeTime(sched.next_run_at) || "soon"}
                            </div>
                            <div className="whitespace-nowrap text-[11px] text-text-muted">
                              {formatDateTime(sched.next_run_at)}
                            </div>
                          </div>
                        ) : (
                          <span className="text-text-muted">—</span>
                        )}
                      </td>
                      <td
                        className="px-4 py-3 text-xs text-text-muted"
                        title={
                          sched.last_run_at
                            ? `Last dispatched at ${formatDateTime(sched.last_run_at)} (dispatch time only — check Backups list for completion status)`
                            : "Never dispatched"
                        }
                      >
                        {sched.last_run_at ? formatRelativeTime(sched.last_run_at) || "just now" : "Never"}
                      </td>
                      <td className="px-4 py-3">
                        <span
                          className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-semibold border ${
                            sched.enabled
                              ? "bg-status-success-bg text-status-success border-status-success-border"
                              : "bg-surface-elevated text-text-muted border-border-subtle"
                          }`}
                        >
                          {sched.enabled ? "Active" : "Paused"}
                        </span>
                      </td>
                      <td className="px-4 py-3 text-right">
                        <InlineConfirmButton
                          label="Delete"
                          confirmLabel="Sure?"
                          variant="ghost"
                          size="xs"
                          icon="trash"
                          iconOnly
                          disabled={readOnlyMode || deleteSchedule.isPending}
                          ariaLabel={`Delete schedule ${sched.name}`}
                          title={readOnlyMode ? "Settings permission required" : "Delete schedule"}
                          onConfirm={() => handleDeleteSchedule(sched)}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Mobile Cards */}
          <div className="lg:hidden space-y-3">
            {backupSchedules.map((sched) => {
              const params = sched.params ?? {};
              const srvId = typeof params.server_id === "string" ? params.server_id : "";
              const srvName = srvId ? serverMap.get(srvId) ?? "Deleted Server" : "All / Custom";
              const schedTier = typeof params.tier === "string" ? params.tier : "tier_1";
              const schedScope = typeof params.backup_type === "string" ? params.backup_type : "full";
              const tierMeta = getTierMeta(schedTier);
              const scopeMeta = getScopeMeta(schedScope);
              return (
                <div
                  key={sched.id}
                  className="rounded-xl border border-border-subtle bg-surface-card p-4 space-y-2.5"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="font-semibold text-sm text-text-primary">{sched.name}</div>
                      <div className="text-xs text-text-muted">
                        {serverMap.has(srvId) ? <Link className="text-text-accent hover:underline" to={`/servers/${srvId}/backups`}>{srvName}</Link> : srvName}
                      </div>
                    </div>
                    <span
                      className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-semibold border ${
                        sched.enabled
                          ? "bg-status-success-bg text-status-success border-status-success-border"
                          : "bg-surface-elevated text-text-muted border-border-subtle"
                      }`}
                    >
                      {sched.enabled ? "Active" : "Paused"}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-2 text-xs text-text-secondary">
                    <span>{describeCronExpression(sched.cron_expression)} {sched.timezone}</span>
                    <span className="font-mono text-[11px] bg-surface-muted px-1.5 py-0.5 rounded">
                      {sched.cron_expression}
                    </span>
                    <span>·</span>
                    <span className="whitespace-nowrap">{tierMeta.label}</span>
                    <span>·</span>
                    <span>{scopeMeta.shortLabel}</span>
                  </div>
                  <div className="flex items-center justify-between pt-2 border-t border-border-subtle text-xs text-text-muted">
                    <div className="space-y-0.5">
                      {sched.next_run_at && (
                        <div>
                          Next run: {formatRelativeTime(sched.next_run_at) || "soon"}
                          <div>{formatDateTime(sched.next_run_at)}</div>
                        </div>
                      )}
                      <div>
                        Last dispatched: {sched.last_run_at ? formatRelativeTime(sched.last_run_at) || "just now" : "Never"}
                      </div>
                    </div>
                    <InlineConfirmButton
                      label="Delete"
                      confirmLabel="Sure?"
                      variant="ghost"
                      size="xs"
                      icon="trash"
                      disabled={readOnlyMode || deleteSchedule.isPending}
                      ariaLabel={`Delete schedule ${sched.name}`}
                      onConfirm={() => handleDeleteSchedule(sched)}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </>
      )}

    </div>
  );
}

export function CreateScheduleModal({ servers, scopedServerId, serverMap, onClose }: {
  servers: ServerResponse[];
  scopedServerId?: string;
  serverMap: Map<string, string>;
  onClose: () => void;
}) {
  const createSchedule = useCreateSchedule();
  const [selectedServerId, setSelectedServerId] = useState(scopedServerId ?? servers[0]?.server_id ?? "");
  const [customName, setCustomName] = useState<string | null>(null);
  const serverName = serverMap.get(selectedServerId);
  const scheduleName = customName ?? (serverName ? `${serverName} Daily Backup` : "Automated Daily Backup");
  const [cronExpression, setCronExpression] = useState("0 4 * * *");
  const [tier, setTier] = useState<"tier_1" | "tier_2">("tier_1");
  const [backupType, setBackupType] = useState("full");
  const [formError, setFormError] = useState<string | null>(null);
  const activeCron = cronExpression.trim();

  const handleCreateSubmit = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (!selectedServerId) return setFormError("Please select a target server.");
    if (!isValidCronExpression(activeCron)) return setFormError("Please enter a valid 5-field cron expression.");
    setFormError(null);
    try {
      await createSchedule.mutateAsync({
        name: scheduleName.trim() || undefined,
        cron_expression: activeCron,
        task_name: "run_backup_task",
        params: { server_id: selectedServerId, backup_type: tier === "tier_2" ? "full" : backupType, tier },
        enabled: true,
      });
      toast("success", "Schedule created", "Automated backup schedule saved.");
      onClose();
    } catch (err) {
      setFormError(notice(err, "Could not create schedule. Try again."));
    }
  };

  return (
      <Modal
        open
        onClose={onClose}
        title="New Backup Schedule"
        description="Automate recurring snapshots or encrypted archives."
        size="lg"
        closeOnEscape={!createSchedule.isPending}
        closeOnBackdrop={!createSchedule.isPending}
        disableClose={createSchedule.isPending}
      >
        <form onSubmit={handleCreateSubmit} className="space-y-4">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label
                htmlFor="schedule-server"
                className="block text-xs font-medium text-text-secondary mb-1.5"
              >
                Target Server
              </label>
              <select
                id="schedule-server"
                aria-label="Target server"
                value={scopedServerId ?? selectedServerId}
                onChange={(e) => setSelectedServerId(e.target.value)}
                disabled={Boolean(scopedServerId) || createSchedule.isPending}
                aria-readonly={Boolean(scopedServerId) || undefined}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-border-focus focus:outline-hidden focus:ring-2 focus:ring-border-focus disabled:opacity-50"
              >
                {scopedServerId ? (
                  <option value={scopedServerId}>
                    {serverMap.get(scopedServerId) ?? scopedServerId}
                  </option>
                ) : (
                  <>
                    <option value="">Select a server...</option>
                    {servers.map((s) => (
                      <option key={s.server_id} value={s.server_id}>
                        {s.name}
                      </option>
                    ))}
                  </>
                )}
              </select>
              {scopedServerId && (
                <p className="mt-1 flex items-center gap-1 text-[11px] text-text-muted">
                  <Icon name="lock" size={11} className="shrink-0" />
                  <span>Locked to this server.</span>
                </p>
              )}
            </div>

            <div>
              <label
                htmlFor="schedule-name"
                className="block text-xs font-medium text-text-secondary mb-1.5"
              >
                Schedule Name
              </label>
              <input
                id="schedule-name"
                type="text"
                value={scheduleName}
                onChange={(e) => setCustomName(e.target.value)}
                placeholder="Survival Daily Backup"
                disabled={createSchedule.isPending}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-border-focus focus:outline-hidden focus:ring-2 focus:ring-border-focus"
              />
            </div>
          </div>

          <SchedulePicker
            value={cronExpression}
            onChange={setCronExpression}
            disabled={createSchedule.isPending}
          />

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label
                htmlFor="schedule-tier"
                className="block text-xs font-medium text-text-secondary mb-1.5"
              >
                Backup Type
              </label>
              <select
                id="schedule-tier"
                value={tier}
                disabled={createSchedule.isPending}
                onChange={(e) => {
                  const nextTier = e.target.value as "tier_1" | "tier_2";
                  setTier(nextTier);
                  if (nextTier === "tier_2") {
                    setBackupType("full");
                  }
                }}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-border-focus focus:outline-hidden disabled:opacity-50"
              >
                <option value="tier_1">Quick Snapshot</option>
                <option value="tier_2">Encrypted Archive</option>
              </select>
            </div>

            <div>
              <label
                htmlFor="schedule-scope"
                className="block text-xs font-medium text-text-secondary mb-1.5"
              >
                Scope
              </label>
              <select
                id="schedule-scope"
                value={tier === "tier_2" ? "full" : backupType}
                disabled={createSchedule.isPending || tier === "tier_2"}
                onChange={(e) => setBackupType(e.target.value)}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-border-focus focus:outline-hidden disabled:opacity-50"
              >
                {BACKUP_SCOPES.map((s) => (
                  <option key={s.value} value={s.value}>
                    {s.label}
                  </option>
                ))}
              </select>
              {tier === "tier_2" && (
                <p className="mt-1 text-[11px] text-text-muted">
                  Encrypted Archives always capture the full server.
                </p>
              )}
            </div>
          </div>

          {formError && (
            <p role="alert" className="rounded-lg border border-status-danger-border bg-status-danger-bg/60 px-3 py-2 text-xs text-status-danger">
              {formError}
            </p>
          )}

          <div className="flex justify-end gap-2 pt-2 border-t border-border-subtle">
            <button
              type="button"
              onClick={onClose}
              disabled={createSchedule.isPending}
              className="rounded-lg border border-border-default bg-surface-page px-3.5 py-2 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={createSchedule.isPending}
              className="rounded-lg bg-accent-primary px-4 py-2 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 cursor-pointer"
            >
              {createSchedule.isPending ? "Saving..." : "Save Schedule"}
            </button>
          </div>
        </form>
      </Modal>
  );
}

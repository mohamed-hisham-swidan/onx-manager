import { useState, useMemo } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { createAuthenticatedApi } from "@/services/api";
import { Icon } from "@/components/ui/Icon";
import { Button } from "@/components/ui/Button";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { ErrorState, Skeleton } from "@/components/ui/States";
import { toast } from "@/stores/toastStore";
import {
  ROLE_LABELS,
  normalizeCanonicalRole,
  useAuthPermissions,
} from "@/hooks/useAuthPermissions";
import { InvitationsSection } from "@/server_manager/components/InvitationsSection";
import { invalidateUserCaches } from "@/server_manager/components/users/accountAccessUtils";
import type { UserResponse } from "@/types";
import type { ServerResponse } from "@/server_manager/types";

export interface UsersPermissionsSectionProps {
  initialSubTab?: "users" | "invitations";
}

export function UsersPermissionsSection({
  initialSubTab = "users",
}: UsersPermissionsSectionProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const auth = useAuthPermissions();

  const [subTab, setSubTab] = useState<"users" | "invitations">(initialSubTab);
  const [prevInitialSubTab, setPrevInitialSubTab] =
    useState<"users" | "invitations">(initialSubTab);
  if (initialSubTab !== prevInitialSubTab) {
    setPrevInitialSubTab(initialSubTab);
    setSubTab(initialSubTab);
  }

  // Delete User confirm state
  const [deleteTarget, setDeleteTarget] = useState<UserResponse | null>(null);

  const canManage = auth.canManageUsers;

  const {
    data: users = [],
    isLoading: isLoadingUsers,
    isError: usersError,
    error: usersErrObj,
    refetch: refetchUsers,
  } = useQuery({
    queryKey: ["users"],
    queryFn: () => api.listUsers(),
    enabled: canManage && typeof api.listUsers === "function",
  });

  const { data: servers = [] } = useQuery({
    queryKey: ["servers"],
    queryFn: () => api.listServers(),
    enabled: canManage && typeof api.listServers === "function",
  });

  const serverNameMap = useMemo(
    () => new Map(servers.map((s: ServerResponse) => [s.server_id, s.name])),
    [servers],
  );

  const invalidateCaches = () => invalidateUserCaches(queryClient);

  const toggleActiveMutation = useMutation({
    mutationFn: ({ userId, isActive }: { userId: string; isActive: boolean }) =>
      api.updateUser(userId, { is_active: isActive }),
    onSuccess: (_res, vars) => {
      invalidateCaches();
      toast(
        "success",
        vars.isActive ? "User activated" : "User deactivated",
        vars.isActive ? "User can sign in again." : "User access has been disabled.",
      );
    },
    onError: (err) => {
      toast("error", "Status update failed", err instanceof Error ? err.message : "Unknown error");
    },
  });

  const deleteUserMutation = useMutation({
    mutationFn: (userId: string) => api.deleteUser(userId),
    onSuccess: () => {
      invalidateCaches();
      toast("success", "User deleted", "User account has been removed.");
    },
    onError: (err) => {
      toast("error", "Delete failed", err instanceof Error ? err.message : "Unknown error");
    },
  });

  if (auth.isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-8 w-56" />
        <Skeleton className="h-32 w-full rounded-xl" />
      </div>
    );
  }

  if (!canManage) {
    return (
      <div className="rounded-xl border border-status-warning-border bg-status-warning-bg p-6">
        <div className="flex items-start gap-3">
          <Icon name="lock" size={20} className="text-status-warning shrink-0 mt-0.5" />
          <div className="text-sm text-status-warning">
            <p className="font-semibold text-base">Permission Required</p>
            <p className="mt-1 opacity-90">
              Only Owners and Administrators can manage team members, roles, and invitations.
            </p>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border-subtle pb-4">
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setSubTab("users")}
            aria-pressed={subTab === "users"}
            className={`border-b-2 px-3 py-2 text-sm font-medium transition-colors cursor-pointer ${
              subTab === "users"
                ? "border-border-focus text-text-primary"
                : "border-transparent text-text-secondary hover:text-text-primary"
            }`}
          >
            Team Members ({users.length})
          </button>
          <button
            type="button"
            onClick={() => setSubTab("invitations")}
            aria-pressed={subTab === "invitations"}
            className={`border-b-2 px-3 py-2 text-sm font-medium transition-colors cursor-pointer ${
              subTab === "invitations"
                ? "border-border-focus text-text-primary"
                : "border-transparent text-text-secondary hover:text-text-primary"
            }`}
          >
            Invitations
          </button>
        </div>

      </div>

      {subTab === "invitations" ? (
        <InvitationsSection />
      ) : isLoadingUsers ? (
        <div className="space-y-4">
          <Skeleton className="h-8 w-48" />
          <Skeleton className="h-36 w-full rounded-xl" />
        </div>
      ) : usersError ? (
        <ErrorState
          message={usersErrObj instanceof Error ? usersErrObj.message : "Failed to load users"}
          onRetry={() => refetchUsers()}
        />
      ) : (
        <div className="space-y-4">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="min-w-0 flex-1 basis-80">
            <h3 className="text-lg font-semibold text-text-primary">Team Members</h3>
            <p className="text-sm text-text-secondary mt-0.5">
              Choose which servers each member can access and what they can do.
            </p>
          </div>
            <Button className="shrink-0 whitespace-nowrap" onClick={() => navigate("/settings/users/new")} icon="plus">Add User</Button>
          </div>

          <div className="access-table rounded-xl border border-border-subtle bg-surface-card shadow-2xs">
            <table className="w-full text-left border-collapse text-sm">
              <thead>
                <tr className="border-b border-border-subtle bg-surface-muted/40 text-xs uppercase text-text-muted">
                  <th className="py-3 px-4 font-semibold">User</th>
                  <th className="py-3 px-4 font-semibold">Role</th>
                  <th className="py-3 px-4 font-semibold">Server Scope</th>
                  <th className="py-3 px-4 font-semibold">Capabilities</th>
                  <th className="py-3 px-4 font-semibold">Status</th>
                  <th className="py-3 px-4 font-semibold text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border-subtle">
                {users.map((u: UserResponse) => {
                  const resolvedRole = normalizeCanonicalRole(u);
                  const isTargetOwner = resolvedRole === "owner";
                  const isSelf = auth.user?.user_id === u.user_id;
                  const canEditTarget = auth.isOwner || !isTargetOwner;
                  const isGlobalRole = resolvedRole === "owner" || resolvedRole === "admin";
                  const assignedIds = u.assigned_server_ids ?? [];
                  const denied = u.denied_permissions ?? [];

                  return (
                    <tr key={u.user_id} className="hover:bg-surface-hover/40 transition-colors">
                      <td className="py-3 px-4">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-medium text-text-primary">
                            {u.display_name || u.username || u.user_id}
                          </span>
                          {isSelf && (
                            <span className="rounded bg-accent-primary/15 px-1.5 py-0.5 text-[10px] font-semibold text-text-accent">
                              You
                            </span>
                          )}
                        </div>
                        <div className="text-xs text-text-muted">
                      {u.username ? `@${u.username}` : u.user_id}
                      {u.email && u.username?.toLowerCase() !== u.email.toLowerCase() && ` · ${u.email}`}
                        </div>
                      </td>
                      <td data-label="Role" className="py-3 px-4">
                        <span className="inline-flex items-center rounded-md border border-border-subtle bg-surface-muted px-2 py-0.5 text-xs font-medium text-text-primary">
                          {ROLE_LABELS[resolvedRole]}
                        </span>
                      </td>
                      <td data-label="Servers" className="py-3 px-4 text-xs text-text-secondary">
                        {isGlobalRole || u.all_servers_access ? (
                          <span className="font-medium text-text-primary">All Servers</span>
                        ) : assignedIds.length > 0 ? (
                          <div className="flex flex-wrap gap-1">
                            {assignedIds.map((sid) => (
                              <span
                                key={sid}
                                className="inline-flex items-center rounded bg-surface-muted px-1.5 py-0.5 text-[11px] font-medium text-text-primary"
                              >
                                {serverNameMap.get(sid) || `${sid.slice(0, 8)}...`}
                              </span>
                            ))}
                          </div>
                        ) : (
                          <span className="text-text-muted">No servers</span>
                        )}
                      </td>
                      <td data-label="Capabilities" className="py-3 px-4 text-xs text-text-muted">
                        {isGlobalRole ? (
                          "Full capabilities"
                        ) : denied.length > 0 ? (
                          <span>Restricted: {denied.join(", ")}</span>
                        ) : resolvedRole === "viewer" ? (
                          <span>Read-only views</span>
                        ) : (
                          <span>All server capabilities</span>
                        )}
                      </td>
                      <td data-label="Status" className="py-3 px-4">
                        <span
                          className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium border ${
                            u.is_active
                              ? "bg-status-success-bg text-status-success border-status-success-border"
                              : "bg-status-danger-bg text-status-danger border-status-danger-border"
                          }`}
                        >
                          {u.is_active ? "Active" : "Disabled"}
                        </span>
                      </td>
                      <td data-actions className="py-3 px-4 text-right">
                        <div className="inline-flex flex-wrap items-start justify-end gap-1.5">
                          <Button
                            variant="secondary"
                          size="sm" className="shrink-0 whitespace-nowrap"
                            disabled={!canEditTarget}
                            title={
                              canEditTarget
                                ? "Edit role and server access"
                                : "Only an Owner can edit an Owner account"
                            }
                            onClick={() => navigate(`/settings/users/${u.user_id}/edit`)}
                          >
                            Edit Access
                          </Button>
                          {!isSelf && (
                        <details className="relative shrink-0" 
                  onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false; }}
                  onKeyDown={(event) => {
                    if (event.key === "Escape") {
                      event.currentTarget.open = false;
                      event.currentTarget.querySelector("summary")?.focus();
                    }
                  }}>
                  <summary className="cursor-pointer list-none rounded-lg px-2 py-1.5 text-sm font-medium text-text-secondary hover:bg-surface-hover" aria-label={`More actions for ${u.username || u.user_id}`}>More</summary>
                          <div className="flex flex-col items-stretch gap-2 pt-2">
                              <Button
                                variant="ghost"
                                size="xs"
                                disabled={!canEditTarget || toggleActiveMutation.isPending}
                                onClick={() =>
                                  toggleActiveMutation.mutate({
                                    userId: u.user_id,
                                    isActive: !u.is_active,
                                  })
                                }
                              >
                                {u.is_active ? "Disable" : "Enable"}
                              </Button>
                            <hr className="border-border-subtle" />
                              <Button
                                variant="danger"
                                size="xs"
                                disabled={!canEditTarget || deleteUserMutation.isPending}
                                onClick={() => setDeleteTarget(u)}
                              >
                            Delete account
                              </Button>
                          </div>
                        </details>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Delete User Confirm */}
      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title="Delete User Account?"
        description={
          deleteTarget
            ? `Permanently delete user "${deleteTarget.display_name || deleteTarget.username}" (${deleteTarget.username || deleteTarget.user_id})? Active sessions will be disconnected immediately.`
            : ""
        }
        confirmLabel="Delete User"
        variant="danger"
        isPending={deleteUserMutation.isPending}
        onConfirm={() => {
          if (deleteTarget) {
            deleteUserMutation.mutate(deleteTarget.user_id, {
              onSettled: () => setDeleteTarget(null),
            });
          }
        }}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}

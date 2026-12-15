import { useState, useMemo } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { createAuthenticatedApi } from "@/services/api";
import { Icon } from "@/components/ui/Icon";
import { Button } from "@/components/ui/Button";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { ErrorState, Skeleton } from "@/components/ui/States";
import { toast } from "@/stores/toastStore";
import { parseServerDate } from "@/server_manager/utils/format";
import { ROLE_LABELS, useAuthPermissions } from "@/hooks/useAuthPermissions";
import { invalidateInviteCaches } from "@/server_manager/components/users/accountAccessUtils";
import type { InvitationItem } from "@/types";
import type { ServerResponse } from "@/server_manager/types";

function formatInviteRoleLabel(inv: InvitationItem): string {
  const raw = String(inv.role || inv.global_role || "viewer").toLowerCase();
  if (raw === "owner") return ROLE_LABELS.owner;
  if (raw === "admin") return ROLE_LABELS.admin;
  if (raw === "server_admin" || (raw === "member" && (inv.server_role === "admin" || inv.server_role === "dev" || inv.server_role === "server_admin"))) {
    return ROLE_LABELS.server_admin;
  }
  return ROLE_LABELS.viewer;
}

export function InvitationsSection() {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const auth = useAuthPermissions();

  const [revokeTarget, setRevokeTarget] = useState<{ id: string; prefix: string } | null>(null);

  const canManageInvites = auth.canManageUsers;

  const { data: invites = [], isLoading, isError, error, refetch } = useQuery({
    queryKey: ["invites"],
    queryFn: () => api.listInvites(),
    enabled: canManageInvites,
  });

  const hasListServers = typeof api.listServers === "function";
  const { data: servers = [] } = useQuery({
    queryKey: ["servers"],
    queryFn: () => api.listServers(),
    enabled: hasListServers && canManageInvites,
  });

  const serverNameMap = useMemo(
    () => new Map(servers.map((s: ServerResponse) => [s.server_id, s.name])),
    [servers],
  );

  const revokeMutation = useMutation({
    mutationFn: (id: string) => api.revokeInvite(id),
    onSuccess: () => {
      invalidateInviteCaches(queryClient);
      toast("success", "Invitation revoked", "The invitation link is no longer valid.");
    },
    onError: (err) => {
      toast("error", "Revoke failed", err instanceof Error ? err.message : "Unknown error");
    },
  });

  if (auth.isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-32 w-full rounded-xl" />
      </div>
    );
  }

  if (!canManageInvites) {
    return (
      <div className="rounded-xl border border-status-warning-border bg-status-warning-bg p-6">
        <div className="flex items-start gap-3">
          <Icon name="lock" size={20} className="text-status-warning shrink-0 mt-0.5" />
          <div className="text-sm text-status-warning">
            <p className="font-semibold text-base">Permission Required</p>
            <p className="mt-1 opacity-90">
              Only Owners and Administrators can generate or revoke team invitations.
            </p>
          </div>
        </div>
      </div>
    );
  }

  if (isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-32 w-full rounded-xl" />
      </div>
    );
  }

  if (isError) {
    return (
      <ErrorState
        message={error instanceof Error ? error.message : "Failed to load invitations"}
        onRetry={() => refetch()}
      />
    );
  }

  const hasActions = invites.some((invite) => invite.status === "ACTIVE");
  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 basis-80">
          <h3 className="text-lg font-semibold text-text-primary">Invitations</h3>
          <p className="text-sm text-text-secondary mt-0.5">
            Create a single-use link with an expiry, a role and a server scope.
          </p>
        </div>
        <Button className="shrink-0 whitespace-nowrap" onClick={() => navigate("/settings/users/invite")} icon="plus" size="md">
          New Invite
        </Button>
      </div>

      {invites.length === 0 ? (
        <div className="rounded-xl border border-dashed border-border-subtle bg-surface-card p-10 text-center">
          <div className="mx-auto mb-3 flex h-12 w-12 items-center justify-center rounded-xl bg-surface-muted text-text-muted">
            <Icon name="users" size={24} />
          </div>
          <p className="text-sm font-medium text-text-primary">No invitations found</p>
          <p className="text-xs text-text-muted mt-1 max-w-sm mx-auto">
            Create an invitation link to onboard new team members with a clearly scoped role and server list.
          </p>
          <Button variant="secondary" size="sm" onClick={() => navigate("/settings/users/invite")} className="mt-4">
            Create Invitation
          </Button>
        </div>
      ) : (
        <div className="access-table rounded-xl border border-border-subtle bg-surface-card shadow-2xs">
          <table className="w-full text-left border-collapse text-sm">
            <thead>
              <tr className="border-b border-border-subtle bg-surface-muted/40 text-xs uppercase text-text-muted">
                <th className="py-3 px-4 font-semibold">Recipient / Prefix</th>
                <th className="py-3 px-4 font-semibold">Role</th>
                <th className="py-3 px-4 font-semibold">Server Scope</th>
                <th className="py-3 px-4 font-semibold">Restrictions</th>
                <th className="py-3 px-4 font-semibold">Status</th>
              {hasActions && <th className="py-3 px-4 font-semibold text-right">Actions</th>}
              </tr>
            </thead>
            <tbody className="divide-y divide-border-subtle">
              {invites.map((inv: InvitationItem) => {
                const rawRole = String(inv.role || inv.global_role || "viewer").toLowerCase();
                const isGlobal = rawRole === "owner" || rawRole === "admin";
                const invServerIds =
                  inv.server_ids && inv.server_ids.length > 0
                    ? inv.server_ids
                    : inv.server_id
                      ? [inv.server_id]
                      : [];
                const denied = inv.denied_permissions ?? [];

                return (
                  <tr key={inv.invite_id} className="hover:bg-surface-hover/40 transition-colors">
                    <td className="py-3 px-4">
                      <div className="font-medium text-text-primary">
                        {inv.email || (
                          <span className="italic text-text-muted">Anyone with link</span>
                        )}
                      </div>
                      <div className="text-xs text-text-muted font-mono">{inv.token_prefix}...</div>
                    <div className="mt-1 text-xs text-text-muted">Created {parseServerDate(inv.created_at)?.toLocaleString() ?? inv.created_at}</div>
                    </td>
                    <td data-label="Role" className="py-3 px-4">
                      <span className="inline-flex items-center rounded-md border border-border-subtle bg-surface-muted px-2 py-0.5 text-xs font-medium text-text-primary">
                        {formatInviteRoleLabel(inv)}
                      </span>
                    </td>
                    <td data-label="Servers" className="py-3 px-4 text-xs text-text-secondary">
                      {isGlobal || inv.all_servers_access ? (
                        <span className="font-medium text-text-primary">All Servers</span>
                      ) : invServerIds.length > 0 ? (
                        <div className="flex flex-wrap gap-1">
                          {invServerIds.map((sid) => (
                            <span
                              key={sid}
                              className="inline-flex items-center rounded bg-surface-muted px-1.5 py-0.5 text-[11px] font-medium text-text-primary"
                            >
                              {serverNameMap.get(sid) || `${sid.slice(0, 8)}...`}
                            </span>
                          ))}
                        </div>
                      ) : (
                        <span className="text-text-muted">No servers assigned</span>
                      )}
                    </td>
                    <td data-label="Capabilities" className="py-3 px-4 text-xs text-text-muted">
                      {isGlobal ? (
                        "None"
                      ) : denied.length > 0 ? (
                        <span>No {denied.join(", ")}</span>
                      ) : (
                        <span>Default role capabilities</span>
                      )}
                    </td>
                    <td data-label="Status" className="py-3 px-4">
                      <span
                        className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium border ${
                          inv.status === "ACTIVE"
                            ? "bg-status-success-bg text-status-success border-status-success-border"
                            : inv.status === "USED"
                              ? "bg-surface-muted text-text-secondary border-border-subtle"
                              : "bg-status-danger-bg text-status-danger border-status-danger-border"
                        }`}
                      >
                        {inv.status}
                      </span>
                      {inv.expires_at && inv.status === "ACTIVE" && (
                        <div className="mt-1 text-[11px] text-text-muted">
                          Expires {parseServerDate(inv.expires_at)?.toLocaleString() ?? inv.expires_at}
                        </div>
                      )}
                    </td>
                  {hasActions && <td data-actions className="py-3 px-4 text-right">
                    {inv.status === "ACTIVE" ? (
                        <Button
                          variant="danger"
                          size="xs"
                          onClick={() =>
                            setRevokeTarget({ id: inv.invite_id, prefix: inv.token_prefix })
                          }
                          disabled={revokeMutation.isPending}
                        >
                          Revoke
                        </Button>
                    ) : <span className="text-xs text-text-muted">Unavailable</span>}
                  </td>}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      <ConfirmDialog
        open={Boolean(revokeTarget)}
        title="Revoke Invitation?"
        description={
          revokeTarget
            ? `Revoke invite token ${revokeTarget.prefix}...? Anyone who still has this link will not be able to register.`
            : ""
        }
        confirmLabel="Revoke Invitation"
        variant="danger"
        isPending={revokeMutation.isPending}
        onConfirm={() => {
          if (revokeTarget) {
            revokeMutation.mutate(revokeTarget.id, {
              onSettled: () => setRevokeTarget(null),
            });
          }
        }}
        onCancel={() => setRevokeTarget(null)}
      />
    </div>
  );
}

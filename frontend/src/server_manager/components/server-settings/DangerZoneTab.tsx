import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";

function NetworkIsolation({ serverId, serverName }: { serverId: string; serverName: string }) {
  const [confirm, setConfirm] = useState(false);
  const client = useQueryClient();
  const key = ["exposure", "isolation", serverId] as const;
  const status = useQuery({
    queryKey: key,
    queryFn: () => createAuthenticatedApi().getServerIsolation(serverId),
    staleTime: 0,
    refetchInterval: (query) => query.state.data?.isolated ? 10_000 : false,
    retry: false,
  });
  const isolate = useMutation({
    mutationFn: () => createAuthenticatedApi().isolateServer(serverId),
    onSuccess: async (result) => {
      await client.cancelQueries({ queryKey: key });
      client.setQueryData(key, result);
    },
    onSettled: () => {
      setConfirm(false);
      void client.invalidateQueries({ queryKey: queryKeys.servers.all });
      void client.invalidateQueries({
        queryKey: queryKeys.exposure.all,
        predicate: ({ queryKey }) => queryKey[2] === serverId && queryKey[1] !== "isolation",
      });
    },
  });
  const isolated = status.data?.isolated && !status.isError && !isolate.isError;
  return (
    <section className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-border-subtle bg-surface-card p-4">
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex items-center gap-2">
          <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-status-danger-bg text-status-danger">
            <Icon name="kill-switch" size={15} />
          </span>
          <h3 className="text-sm font-semibold text-text-primary">Kill Switch</h3>
        </div>
        {isolated ? (
          <p className="text-xs text-text-secondary">
            <strong className="text-status-warning">Isolated</strong> · Review manual forwarding before starting the server.
            Restore managed access in Network &amp; Exposure.
          </p>
        ) : (
          <p className="text-xs text-text-primary">Immediately stops this server and all active branches, then disconnects every tunnel and port forward managed by ONX.</p>
        )}
        {(isolate.isError || status.isError) && (
          <p role="alert" className="text-xs text-status-danger">Isolation unconfirmed. Check runtime and managed routes, then retry.</p>
        )}
      </div>
      <Button type="button" variant="danger" icon="kill-switch" disabled={isolate.isPending} onClick={() => setConfirm(true)}>
        {isolate.isPending ? "Isolating…" : "Kill Switch"}
      </Button>
      <ConfirmDialog open={confirm} title={`Isolate "${serverName}" and all branches?`} variant="danger"
        description="Players will disconnect and may lose unsaved progress. ONX will stop this server and its branches and disable PlayIt, managed port forwarding and Cloudflare TCP. Manual router rules stay in place. Other servers stay online."
        confirmLabel="Isolate Server" isPending={isolate.isPending}
        onConfirm={() => isolate.mutate()} onCancel={() => setConfirm(false)} />
    </section>
  );
}

export interface DangerZoneTabProps {
  serverId: string;
  serverName: string;
  canIsolate: boolean;
  canDelete: boolean;
  isDeleting: boolean;
  onRequestDelete: () => void;
}

export function DangerZoneTab({
  serverId,
  serverName,
  canIsolate,
  canDelete,
  isDeleting,
  onRequestDelete,
}: DangerZoneTabProps) {
  return (
    <div className="space-y-6" data-testid="server-settings-tab-danger">
      <header className="space-y-1">
        <h2 className="text-lg font-semibold tracking-tight text-text-primary">
          Danger Zone
        </h2>
        <p className="text-xs text-text-muted">
          These controls affect <strong>{serverName}</strong> and all its branches, not just the selected branch.
        </p>
      </header>

      {canIsolate && <NetworkIsolation key={serverId} serverName={serverName} serverId={serverId} />}

      <section
        data-testid="server-danger-zone"
        className="rounded-xl border border-border-subtle bg-surface-card p-4"
      >
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
          <div className="space-y-1">
            <div className="flex items-center gap-2">
              <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-status-danger-bg text-status-danger">
                <Icon name="trash" size={15} />
              </span>
              <h3 className="text-sm font-semibold text-text-primary">
                Delete Server
              </h3>
            </div>
            <p className="text-xs text-text-muted">
            Permanently deletes {serverName}, its live files and container. Review backup and snapshot options before confirming.
            </p>
            {!canDelete && (
              <p className="text-xs text-text-muted pt-0.5">
                Requires delete permission to perform this action.
              </p>
            )}
          </div>

          <Button
            type="button"
            variant="danger"
            size="md"
            icon="trash"
            disabled={!canDelete || isDeleting}
            onClick={onRequestDelete}
          >
            {isDeleting ? "Deleting..." : "Delete Server"}
          </Button>
        </div>
      </section>
    </div>
  );
}

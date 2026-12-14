import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import { Icon } from "@/components/ui/Icon";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { toast } from "@/stores/toastStore";
import { parseOnlinePlayersList, type ParsedPlayersList } from "./consoleLogParser";

export interface OnlinePlayersCardProps {
  serverId: string;
  branch?: string;
  isRunning: boolean;
  livePlayersCount: number | null;
  maxPlayers: number;
  canConsole: boolean;
}

type PendingPlayerAction = {
  type: "op" | "kick";
  player: string;
};

export function OnlinePlayersCard({
  serverId,
  branch,
  isRunning,
  livePlayersCount,
  maxPlayers,
  canConsole,
}: OnlinePlayersCardProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const [roster, setRoster] = useState<ParsedPlayersList | null>(null);
  const [pendingAction, setPendingAction] = useState<PendingPlayerAction | null>(null);

  const listMutation = useMutation({
    mutationFn: async () => {
      if (typeof api.sendServerCommand !== "function") return null;
      const res = await api.sendServerCommand(serverId, { command: "list" }, branch);
      const output = typeof res?.output === "string" ? res.output : "";
      return parseOnlinePlayersList(output);
    },
    onSuccess: (parsed) => {
      if (parsed) {
        setRoster(parsed);
      }
    },
  });

  const actionMutation = useMutation({
    mutationFn: async (action: PendingPlayerAction) => {
      const cmd =
        action.type === "op"
          ? `op ${action.player}`
          : `kick ${action.player} Kicked by server administrator`;
      return api.sendServerCommand(serverId, { command: cmd }, branch);
    },
    onSuccess: (_data, action) => {
      toast(
        "success",
        action.type === "op" ? "Operator granted" : "Player kicked",
        action.type === "op"
          ? `Granted operator privileges to ${action.player}.`
          : `Kicked ${action.player} from the server.`,
      );
      if (action.type === "kick") {
        setRoster((prev) =>
          prev
            ? {
                ...prev,
                online: Math.max(0, prev.online - 1),
                names: prev.names.filter((n) => n !== action.player),
              }
            : prev,
        );
      }
    },
    onError: (err, action) => {
      toast(
        "error",
        action.type === "op" ? "Op failed" : "Kick failed",
        err instanceof Error ? err.message : "Command failed.",
      );
    },
  });

  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const expanded = open && isRunning && canConsole;
  useEffect(() => {
    if (!expanded) return;
    const outside = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [expanded]);

  const activeRoster = expanded && !listMutation.isPending && !listMutation.isError ? roster : null;
  const count = activeRoster?.online ?? livePlayersCount;
  return (
    <div ref={root} data-testid="online-players-card" className="relative min-w-0"
      onKeyDown={(event) => {
        if (event.key === "Escape" && expanded) {
          setOpen(false);
          trigger.current?.focus();
        }
      }}>
      <button type="button" ref={trigger} data-testid="refresh-players-btn"
        disabled={!isRunning || !canConsole} aria-expanded={expanded}
        className="inline-flex items-center gap-1.5 rounded-md px-1.5 py-0.5 text-xs text-text-secondary enabled:cursor-pointer enabled:hover:bg-surface-hover"
        onClick={() => {
          if (!expanded && !listMutation.isPending) listMutation.mutate();
          setOpen(!expanded);
        }}>
        <Icon name="users" size={14} /> Players
        <span data-testid="online-players-count" className="font-mono font-semibold tabular-nums text-text-primary">
          {isRunning && count != null ? `${count} / ${activeRoster?.max ?? maxPlayers}` : "—"}
        </span>
        {isRunning && canConsole && <Icon name={expanded ? "chevron-down" : "chevron-up"} size={12} />}
      </button>
      {expanded && (
        <div role="region" aria-label="Online players" className="absolute bottom-full right-0 z-20 mb-2 w-64 max-w-[80vw] space-y-2 rounded-xl border border-border-default bg-surface-card p-3 text-xs text-text-secondary shadow-lg">
          <div className="flex items-center justify-between">
            <strong>Online players</strong>
            <button type="button" aria-label="Refresh online players" className="rounded p-1 hover:bg-surface-hover" disabled={listMutation.isPending} onClick={() => listMutation.mutate()}>
              <Icon name="restart" size={14} />
            </button>
          </div>
          {listMutation.isPending ? <p>Loading roster…</p> : !activeRoster ? <p>Roster unavailable</p>
            : activeRoster.names.length > 0 ? (
        <ul className="space-y-1.5 max-h-36 overflow-y-auto pr-0.5">
          {activeRoster.names.map((player) => (
            <li
              key={player}
              className="flex items-center justify-between gap-2 rounded-lg border border-border-subtle bg-surface-muted px-2.5 py-1.5 text-xs"
            >
              <span className="font-mono font-medium text-text-primary truncate">{player}</span>
              {canConsole && (
                <div className="flex items-center gap-1 shrink-0">
                  <button
                    type="button"
                    data-testid={`player-op-${player}`}
                    disabled={actionMutation.isPending}
                    onClick={() => setPendingAction({ type: "op", player })}
                    className="px-1.5 py-0.5 rounded border border-border-default bg-surface-card text-[10px] font-semibold text-text-secondary hover:text-text-primary hover:bg-surface-hover transition-colors cursor-pointer"
                    title={`Grant OP to ${player}`}
                  >
                    Op
                  </button>
                  <button
                    type="button"
                    data-testid={`player-kick-${player}`}
                    disabled={actionMutation.isPending}
                    onClick={() => setPendingAction({ type: "kick", player })}
                    className="px-1.5 py-0.5 rounded border border-status-danger-border bg-status-danger-bg text-[10px] font-semibold text-status-danger hover:opacity-90 transition-opacity cursor-pointer"
                    title={`Kick ${player}`}
                  >
                    Kick
                  </button>
                </div>
              )}
            </li>
          ))}
        </ul>
          ) : <p>{activeRoster.online ? "Player names unavailable" : "No players online"}</p>}
        </div>
      )}

      <ConfirmDialog
        open={Boolean(pendingAction)}
        title={
          pendingAction?.type === "op"
            ? `Grant operator to ${pendingAction.player}?`
            : `Kick ${pendingAction?.player ?? "player"}?`
        }
        description={
          pendingAction?.type === "op"
            ? `This will run "op ${pendingAction.player}" and grant full in-game operator permissions.`
            : `This will disconnect "${pendingAction?.player ?? ""}" from the server immediately.`
        }
        confirmLabel={pendingAction?.type === "op" ? "Grant Op" : "Kick Player"}
        variant={pendingAction?.type === "kick" ? "danger" : "info"}
        onConfirm={() => {
          if (pendingAction) {
            actionMutation.mutate(pendingAction);
          }
          setPendingAction(null);
        }}
        onCancel={() => setPendingAction(null)}
      />
    </div>
  );
}

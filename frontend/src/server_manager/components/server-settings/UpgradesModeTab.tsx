import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import {
  WINDOWS_DEFERRED_MESSAGE,
  WindowsDeferredHint,
} from "@/components/ui/WindowsDeferredHint";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import { SafeUpgradeWizardModal } from "@/server_manager/components/p55/SafeUpgradeWizardModal";
import { ServerP55SettingsCard } from "@/server_manager/components/p55/ServerP55SettingsCard";
import { ServerModeConversionCard } from "@/server_manager/components/ServerModeConversionCard";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useServerActiveOperation } from "@/operations/hooks/useServerActiveOperation";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { formatUpgradeStatus } from "@/server_manager/utils/versioningFormat";
import type { ServerDetailResponse } from "@/server_manager/types";

export interface UpgradesModeTabProps {
  serverId: string;
  server: ServerDetailResponse;
  canWrite: boolean;
  canManageVersioning: boolean;
  isWorktreeLocked?: boolean;
  initialChangeVersionOpen?: boolean;
  onChangeVersionConsumed?: () => void;
}

const TERMINAL_STATUSES = new Set(["confirmed", "rolled_back", "failed", "cancelled"]);

export function UpgradesModeTab({
  serverId,
  server,
  canWrite,
  canManageVersioning,
  isWorktreeLocked = false,
  initialChangeVersionOpen = false,
  onChangeVersionConsumed,
}: UpgradesModeTabProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const branchCtx = useServerBranchContext();
  const activeBranch = branchCtx?.gitBacked ? branchCtx.branch : "main";
  const isNonMainBranch = Boolean(branchCtx?.gitBacked && activeBranch !== "main");
  const { isServerLocked } = useServerActiveOperation(serverId);
  const { isWindowsDeferred } = useDeploymentProfile();
  const canLaunchChangeVersion =
    canWrite && !isWorktreeLocked && !isServerLocked && !isWindowsDeferred;
  const [isChangeVersionOpen, setIsChangeVersionOpen] = useState(false);
  const [changeVersionNotice, setChangeVersionNotice] = useState<string | null>(null);
  const [handledArrival, setHandledArrival] = useState(false);

  // Decide the deep-link arrival exactly once, whatever the launch state is
  // at that moment. A handled arrival is never re-triggered later when a lock
  // clears or the tab remounts with a stale URL.
  if (initialChangeVersionOpen && !handledArrival) {
    setHandledArrival(true);
    if (isWindowsDeferred) {
      setChangeVersionNotice(
        `Change Version is unavailable on native Windows. ${WINDOWS_DEFERRED_MESSAGE}`,
      );
    } else if (canLaunchChangeVersion) {
      setIsChangeVersionOpen(true);
    } else if (!canWrite) {
      setChangeVersionNotice(
        "Change Version is unavailable because this server is read-only for your account.",
      );
    } else if (isWorktreeLocked) {
      setChangeVersionNotice(
        "Change Version cannot open right now because a branch container is running. Stop the running branch container before changing versions.",
      );
    } else if (isServerLocked) {
      setChangeVersionNotice(
        "Change Version cannot open right now because another lifecycle operation is running on this server. Try again once it finishes.",
      );
    } else {
      setChangeVersionNotice(
        "Change Version cannot open right now. Please try again in a moment.",
      );
    }
  } else if (!initialChangeVersionOpen && handledArrival) {
    setHandledArrival(false);
  }

  useEffect(() => {
    if (initialChangeVersionOpen && handledArrival) {
      onChangeVersionConsumed?.();
    }
  }, [initialChangeVersionOpen, handledArrival, onChangeVersionConsumed]);

  const upgradesQuery = useQuery({
    queryKey: queryKeys.p55.upgrades(serverId),
    queryFn: async () => api.listServerUpgrades?.(serverId) ?? null,
    enabled: typeof api.listServerUpgrades === "function" && Boolean(serverId),
    staleTime: 30_000,
  });

  const rawActiveUpgrade = upgradesQuery.data?.active_upgrade ?? null;
  const activeUpgrade =
    rawActiveUpgrade && rawActiveUpgrade.kind !== "modpack_install"
      ? rawActiveUpgrade
      : null;
  const hasResumableUpgrade = Boolean(
    activeUpgrade && !TERMINAL_STATUSES.has(activeUpgrade.status),
  );

  return (
    <div className="space-y-6" data-testid="server-settings-tab-lifecycle">
      <header className="space-y-1">
        <h2 className="text-lg font-semibold tracking-tight text-text-primary">
          Upgrades &amp; Mode
        </h2>
        <p className="text-xs text-text-muted">
          Version changes, safe upgrade gates, download hosts, and server mode.
        </p>
      </header>

      {changeVersionNotice && (
        <div
          data-testid="change-version-blocked-notice"
          role="status"
          className="notice-warning flex items-start gap-3"
        >
          <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-surface-card text-status-warning border border-status-warning-border">
            <Icon name="alert" size={18} />
          </span>
          <p className="text-sm text-text-secondary">{changeVersionNotice}</p>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="ml-auto shrink-0"
            onClick={() => setChangeVersionNotice(null)}
          >
            Dismiss
          </Button>
        </div>
      )}

      <section
        data-testid="server-version-loader-card"
        className="rounded-xl border border-border-default bg-surface-card p-5 shadow-2xs space-y-4"
      >
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="flex items-center gap-2">
              <Icon name="version-switch" size={16} className="text-accent-primary" />
              <h3 className="text-sm font-bold text-text-primary">
                Server Version &amp; Loader
              </h3>
              {isNonMainBranch && (
                <span
                  data-testid="upgrades-active-branch-pill"
                  className="inline-flex items-center rounded-full border border-status-info-border bg-status-info-bg px-2 py-0.5 font-mono text-[10px] font-semibold text-status-info"
                >
                  Branch: {activeBranch}
                </span>
              )}
            </div>
            <p className="text-xs text-text-muted">
              Review compatibility before changing Minecraft or the loader.
            </p>
          </div>
          {canWrite && (
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                data-testid="open-change-version-btn"
                variant="primary"
                size="sm"
                icon="version-switch"
                disabled={
                  isWindowsDeferred ||
                  isChangeVersionOpen ||
                  isWorktreeLocked ||
                  isServerLocked
                }
                title={
                  isWindowsDeferred
                    ? WINDOWS_DEFERRED_MESSAGE
                    : isWorktreeLocked
                      ? "Stop the running branch container before changing versions."
                      : isServerLocked
                        ? "Another lifecycle operation is currently running on this server."
                        : undefined
                }
                onClick={() => {
                  if (isWindowsDeferred) return;
                  setChangeVersionNotice(null);
                  setIsChangeVersionOpen(true);
                }}
              >
                {isChangeVersionOpen
                  ? "Change Version Open"
                  : hasResumableUpgrade
                    ? "Resume Change Version"
                    : "Change Version"}
              </Button>
              {isWindowsDeferred && (
                <WindowsDeferredHint
                  feature="Change Version"
                  testId="change-version-windows-hint"
                />
              )}
            </div>
          )}
        </div>
        {canWrite && !changeVersionNotice && (isWorktreeLocked || isServerLocked) && (
          <p className="text-sm text-text-secondary">{isWorktreeLocked
            ? "Stop the running branch container before changing versions."
            : "Wait for the current lifecycle operation to finish before changing versions."}</p>
        )}

        <div className="grid grid-cols-[repeat(auto-fit,minmax(150px,1fr))] gap-3">
          <div className="min-w-0 py-1">
            <p className="text-[11px] font-medium uppercase tracking-wider text-text-muted">
              Minecraft Version
            </p>
            <p className="mt-1 font-mono text-sm font-semibold text-text-primary">
              {server.minecraft_version ?? "Unknown"}
            </p>
          </div>
          <div className="min-w-0 py-1">
            <p className="text-[11px] font-medium uppercase tracking-wider text-text-muted">
              Software / Loader
            </p>
            <div className="mt-1 flex items-center gap-2">
              <LoaderBadge loader={server.server_type} />
            </div>
          </div>
          <div className="min-w-0 py-1">
            <p className="text-[11px] font-medium uppercase tracking-wider text-text-muted">
              Active Change Status
            </p>
            <p className="mt-1 font-mono text-xs font-semibold text-text-primary">
              {hasResumableUpgrade && activeUpgrade
                ? `${formatUpgradeStatus(activeUpgrade.status)} → MC ${activeUpgrade.target_mc}`
                : "No active change"}
            </p>
          </div>
        </div>
      </section>

      <ServerP55SettingsCard
        key={`${serverId}-p55-settings`}
        serverId={serverId}
        serverType={server.server_type}
        readOnly={!canWrite}
      />

      <ServerModeConversionCard
        key={`${serverId}-mode-conversion`}
        serverId={serverId}
        server={server}
        readOnly={!canManageVersioning}
      />

      <SafeUpgradeWizardModal
        key={`${serverId}-${activeBranch}-change-version-wizard`}
        serverId={serverId}
        serverName={server.name}
        isOpen={isChangeVersionOpen}
        onClose={() => setIsChangeVersionOpen(false)}
        serverMode={server.mode}
        serverType={server.server_type}
        currentMc={server.minecraft_version}
      />
    </div>
  );
}

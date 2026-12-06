import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";
import type { ServerMode } from "@/server_manager/types";

export interface TargetContextBannerProps {
  serverMode: ServerMode;
  branch?: string | null;
  isGitBacked?: boolean;
  serverStatus?: string | null;
  branchOnline?: boolean;
  inPlace?: boolean;
  isMainProtected?: boolean;
  isWorktreeLocked?: boolean;
  workflow: "modpack" | "upgrade";
  onSwitchBranch?: () => void;
}

/**
 * Shared target-context banner rendered across Steps 1, 2, and 3 of both
 * ModpackInstallWizardModal and SafeUpgradeWizardModal.
 */
export function TargetContextBanner({
  serverMode,
  branch,
  isGitBacked = false,
  serverStatus,
  branchOnline = false,
  inPlace = false,
  isMainProtected = false,
  isWorktreeLocked = false,
  workflow,
  onSwitchBranch,
}: TargetContextBannerProps) {
  const effectiveBranch = branch?.trim() || "main";
  const isAdvancedBranch = serverMode === "advanced" && isGitBacked;
  const isServerRunning =
    serverStatus === "running" || serverStatus === "starting";
  const showMainBlocker =
    isAdvancedBranch &&
    effectiveBranch === "main" &&
    isMainProtected &&
    workflow === "modpack";

  return (
    <div
      data-testid="target-context-banner"
      className="space-y-2"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border-subtle bg-surface-muted px-3.5 py-2.5 text-xs">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <Icon
            name={isAdvancedBranch ? "settings" : "server"}
            size={14}
            className="shrink-0 text-text-muted"
          />
          {isAdvancedBranch ? (
            <>
              <span className="font-medium text-text-secondary">Branch:</span>
              <span
                data-testid="target-context-branch-pill"
                className="inline-flex items-center rounded-full border border-border-default bg-surface-card px-2 py-0.5 font-mono text-[11px] font-semibold text-text-primary"
              >
                {effectiveBranch}
              </span>
              {effectiveBranch !== "main" && (
                <span className="text-text-muted">
                  {branchOnline || !inPlace
                    ? "Running branch — changes will stage on a new branch so live runtime stays untouched."
                    : "Offline branch — changes will commit directly in place without touching main."}
                </span>
              )}
              {effectiveBranch === "main" && workflow === "upgrade" && (
                <span className="text-text-muted">
                  Production main — test on an isolated branch or apply with automatic rollback backup.
                </span>
              )}
            </>
          ) : (
            <>
              <span className="font-semibold text-text-primary">Live Server</span>
              <span className="text-text-muted">
                {workflow === "modpack"
                  ? "Simple Mode — installs directly onto this server."
                  : "Simple Mode — backs up files before updating around your worlds."}
              </span>
            </>
          )}
        </div>

        {isServerRunning && !isAdvancedBranch && (
          <span
            data-testid="target-context-running-pill"
            className="inline-flex items-center gap-1.5 rounded-full border border-status-warning-border bg-status-warning-bg px-2.5 py-0.5 text-[11px] font-semibold text-status-warning"
          >
            <span className="h-1.5 w-1.5 rounded-full bg-status-warning" />
            Server online
          </span>
        )}
      </div>

      {isServerRunning && !isAdvancedBranch && (
        <p
          data-testid="target-context-running-notice"
          className="flex items-center gap-2 rounded-lg border border-status-warning-border bg-status-warning-bg/50 px-3 py-2 text-xs text-text-secondary"
        >
          <Icon name="info" size={14} className="shrink-0 text-status-warning" />
          <span>
            Connected players will be disconnected while the server stops.
          </span>
        </p>
      )}

      {(showMainBlocker || isWorktreeLocked) && (
        <div
          data-testid="target-context-blocker"
          className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-status-warning-border bg-status-warning-bg/60 px-3.5 py-2.5 text-xs"
        >
          <div className="flex items-center gap-2 min-w-0 text-text-primary">
            <Icon name="alert" size={15} className="shrink-0 text-status-warning" />
            <span>
              {showMainBlocker
                ? "Branch main is protected. Switch to or create a working branch before installing a modpack."
                : `Branch "${effectiveBranch}" is currently locked while running. Switch or create a branch to continue.`}
            </span>
          </div>
          {onSwitchBranch && (
            <Button
              type="button"
              size="sm"
              variant="secondary"
              data-testid="target-context-switch-branch-btn"
              onClick={onSwitchBranch}
            >
              Switch / Create Branch
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

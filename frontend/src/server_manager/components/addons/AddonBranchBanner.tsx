import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";

export interface AddonBranchBannerTestIds {
  protected: string;
  switchBranch: string;
  createBranch: string;
  uncommitted: string;
  commit: string;
}

export interface AddonBranchBannerProps {
  testIds: AddonBranchBannerTestIds;
  isMainProtected: boolean;
  protectedDescription: string;
  firstWorkingBranch: string | null;
  onSwitchToWorkingBranch: () => void;
  showCreateBranchControls: boolean;
  quickBranchName: string;
  onQuickBranchNameChange: (value: string) => void;
  onCreateWorkingBranch: () => void;
  isCreatingBranch: boolean;
  quickBranchPlaceholder: string;
  hasUncommitted: boolean;
  activeBranch?: string;
  onCommit: () => void;
  isCommitting: boolean;
  commitDisabled?: boolean;
}

/**
 * Shared branch-protection notice and dirty-branch commit banner used by
 * both the plugins and mods list pages.
 */
export function AddonBranchBanner({
  testIds,
  isMainProtected,
  protectedDescription,
  firstWorkingBranch,
  onSwitchToWorkingBranch,
  showCreateBranchControls,
  quickBranchName,
  onQuickBranchNameChange,
  onCreateWorkingBranch,
  isCreatingBranch,
  quickBranchPlaceholder,
  hasUncommitted,
  activeBranch,
  onCommit,
  isCommitting,
  commitDisabled = false,
}: AddonBranchBannerProps) {
  return (
    <>
      {isMainProtected && (
        <div
          data-testid={testIds.protected}
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-status-warning-border bg-status-warning-bg px-4 py-3 text-xs text-text-primary"
        >
          <div className="space-y-0.5">
            <p className="font-semibold text-status-warning">
              Branch &ldquo;main&rdquo; is protected
            </p>
            <p className="text-text-secondary">{protectedDescription}</p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {firstWorkingBranch && (
              <Button
                type="button"
                size="sm"
                data-testid={testIds.switchBranch}
                onClick={onSwitchToWorkingBranch}
              >
                Switch to {firstWorkingBranch}
              </Button>
            )}
            {showCreateBranchControls && (
              <>
                <input
                  type="text"
                  value={quickBranchName}
                  onChange={(e) => onQuickBranchNameChange(e.target.value)}
                  placeholder={quickBranchPlaceholder}
                  aria-label="New working branch name"
                  className="rounded-lg border border-border-default bg-surface-page px-2.5 py-1 text-xs text-text-primary focus:border-accent-primary focus:outline-none"
                />
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  data-testid={testIds.createBranch}
                  disabled={!quickBranchName.trim() || isCreatingBranch}
                  onClick={onCreateWorkingBranch}
                >
                  {isCreatingBranch ? "Creating..." : "Create Working Branch"}
                </Button>
              </>
            )}
          </div>
        </div>
      )}

      {hasUncommitted && (
        <div
          data-testid={testIds.uncommitted}
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-status-info-border bg-status-info-bg px-4 py-3 text-xs text-text-primary"
        >
          <div>
            <p className="font-semibold text-status-info">
              Uncommitted changes on &ldquo;{activeBranch}&rdquo;
            </p>
            <p className="text-text-secondary">
              Save &amp; commit your changes before testing or merging this branch.
            </p>
          </div>
          <Button
            type="button"
            size="sm"
            data-testid={testIds.commit}
            disabled={commitDisabled || isCommitting}
            onClick={onCommit}
          >
            <Icon name="check" size={14} />
            {isCommitting ? "Committing..." : "Save & Commit"}
          </Button>
        </div>
      )}
    </>
  );
}

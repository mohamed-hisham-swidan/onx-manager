import { useState, useEffect, useCallback, useMemo } from "react";
import { Modal } from "@/components/ui/Modal";
import { Icon } from "@/components/ui/Icon";
import { createAuthenticatedApi } from "@/services/api";
import { EditPreviewReview, useEditPreview } from "./EditPreviewReview";
import type { EditSelection } from "@/server_manager/types/editPreview";
import { formatBytes, formatDateTime } from "@/server_manager/utils/format";
import {
  formatServerTypeLabel,
  validateBranchName,
} from "@/server_manager/utils/versioningFormat";
import type {
  ClassCSnapshot,
  DiffResponse,
  DynamicClassCEntry,
  SecretMetadata,
  ServerBranch,
  ServerCommit,
} from "@/server_manager/types";

type AuthenticatedApi = ReturnType<typeof createAuthenticatedApi>;

// ==========================================
// 1. Create Branch Modal
// ==========================================
export interface CreateBranchSourceCommit {
  sha: string;
  shortSha: string;
  message: string;
}

interface CreateBranchModalProps {
  isOpen: boolean;
  branchName: string;
  onBranchNameChange: (val: string) => void;
  onSubmit: () => void;
  onClose: () => void;
  isPending?: boolean;
  sourceCommit?: CreateBranchSourceCommit | null;
}

export function CreateBranchModal({
  isOpen,
  branchName,
  onBranchNameChange,
  onSubmit,
  onClose,
  isPending = false,
  sourceCommit = null,
}: CreateBranchModalProps) {
  const [touched, setTouched] = useState(false);
  const [prevIsOpen, setPrevIsOpen] = useState(isOpen);
  if (isOpen !== prevIsOpen) {
    setPrevIsOpen(isOpen);
    if (isOpen) {
      setTouched(false);
    }
  }

  const validationError = branchName.trim() ? validateBranchName(branchName) : null;
  const canSubmit = Boolean(branchName.trim()) && !validationError && !isPending;

  return (
    <Modal
      open={isOpen}
      onClose={onClose}
      title="Create New Branch"
      description="Branches isolate config & plugin edits from production main."
      size="md"
      showCloseButton={false}
      closeOnBackdrop={false}
      closeOnEscape={!isPending}
      footer={
        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            disabled={isPending}
            className="rounded-lg border border-border-default bg-surface-page px-3 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
          >
            Cancel
          </button>
          <button
            type="submit"
            form="create-branch-form"
            disabled={!canSubmit}
            className="rounded-lg bg-accent-primary px-3.5 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer shadow-xs disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {isPending ? "Creating..." : "Create Branch"}
          </button>
        </div>
      }
    >
      <form
        id="create-branch-form"
        onSubmit={(e) => {
          e.preventDefault();
          setTouched(true);
          if (canSubmit) onSubmit();
        }}
        className="space-y-3"
      >
        {sourceCommit && (
          <div
            data-testid="create-branch-source-commit"
            className="flex items-start gap-2 rounded-lg border border-border-subtle bg-surface-muted px-3 py-2 text-xs text-text-secondary"
          >
            <Icon
              name="version-branch"
              size={14}
              className="mt-0.5 shrink-0 text-accent-primary"
            />
            <div className="min-w-0 break-words">
              <span className="font-medium text-text-muted">
                Starting from commit{" "}
              </span>
              <code className="font-mono font-semibold text-text-primary">
                {sourceCommit.shortSha}
              </code>
              {sourceCommit.message && (
                <span className="text-text-secondary">
                  {" — "}
                  {sourceCommit.message}
                </span>
              )}
            </div>
          </div>
        )}
        <div>
          <label
            htmlFor="branch-name-input"
            className="block text-xs font-medium text-text-secondary mb-1"
          >
            Branch Name
          </label>
          <input
            id="branch-name-input"
            type="text"
            value={branchName}
            onChange={(e) => {
              setTouched(true);
              onBranchNameChange(e.target.value);
            }}
            disabled={isPending}
            placeholder={sourceCommit ? "e.g. hotfix-1.21.4" : "e.g. feat-mod-upgrade"}
            className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:outline-none focus:border-accent-primary disabled:opacity-50"
          />
          <p className="mt-1 text-[11px] text-text-muted">
            Allowed: letters, numbers, dots, underscores, or hyphens (1–63 chars).
          </p>
          {touched && validationError && (
            <p className="mt-1 text-[11px] font-medium text-status-danger">
              {validationError}
            </p>
          )}
        </div>
      </form>
    </Modal>
  );
}

// ==========================================
// 2. Create Snapshot Commit Modal
// ==========================================
interface CreateCommitModalProps {
  isOpen: boolean;
  message: string;
  onMessageChange: (val: string) => void;
  forceBypass: boolean;
  onForceBypassChange: (val: boolean) => void;
  forceReason: string;
  onForceReasonChange: (val: string) => void;
  selectedBranch: string;
  currentBranchObj: ServerBranch | null;
  isDirectCommitBlocked: boolean;
  allowForceBypass: boolean;
  onSubmit: () => void;
  onClose: () => void;
  isPending?: boolean;
}

export function CreateCommitModal({
  isOpen,
  message,
  onMessageChange,
  forceBypass,
  onForceBypassChange,
  forceReason,
  onForceReasonChange,
  selectedBranch,
  currentBranchObj,
  isDirectCommitBlocked,
  allowForceBypass,
  onSubmit,
  onClose,
  isPending = false,
}: CreateCommitModalProps) {
  const isBranchProtected = currentBranchObj?.is_protected === true;
  const isArchived = currentBranchObj?.status === "archived";
  const submitDisabled =
    isPending ||
    isArchived ||
    !message.trim() ||
    (isDirectCommitBlocked &&
      (!allowForceBypass || !forceBypass || !forceReason.trim()));

  return (
    <Modal
      open={isOpen}
      onClose={onClose}
      title="Create Snapshot Commit"
      description={`Captures configs and addon lockfile changes into branch '${selectedBranch}'.`}
      size="md"
      showCloseButton={false}
      closeOnBackdrop={false}
      closeOnEscape={!isPending}
      footer={
        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            disabled={isPending}
            className="rounded-lg border border-border-default bg-surface-page px-3 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={onSubmit}
            disabled={submitDisabled}
            className="rounded-lg bg-accent-primary px-3.5 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer shadow-xs"
          >
            {isPending
              ? "Saving..."
              : forceBypass
                ? "Force Save Snapshot"
                : "Commit Snapshot"}
          </button>
        </div>
      }
    >
      <div className="space-y-4">
        {isBranchProtected && isDirectCommitBlocked && (
          <div className="flex items-start gap-2 rounded-lg border border-status-warning-border bg-status-warning-bg p-3 text-xs text-status-warning">
            <Icon name="alert" size={14} className="mt-0.5 shrink-0" />
            <span>
              Direct commits to{" "}
              <code className="font-mono font-semibold">{selectedBranch}</code> are blocked by
              its protection policy. Save snapshots on a working branch and merge instead.
            </span>
          </div>
        )}

        {isArchived && (
          <div className="flex items-center gap-2 rounded-lg bg-surface-hover p-3 text-xs text-text-secondary">
            <Icon name="alert" size={14} className="shrink-0 text-status-warning" />
            <span>
              Branch &lsquo;{selectedBranch}&rsquo; is archived and read-only. Committing is disabled.
            </span>
          </div>
        )}

        {isDirectCommitBlocked && (
          <div className="p-3 bg-status-warning-bg border border-status-warning/40 rounded-lg text-xs space-y-2">
            <div className="flex items-center gap-1.5 font-semibold text-status-warning">
              <Icon name="alert" size={14} />
              <span>Direct Commits Blocked by Protection Policy</span>
            </div>
            <p className="text-text-secondary">
              Branch &lsquo;{selectedBranch}&rsquo; has direct commits disabled in its protection rules.
            </p>
            {allowForceBypass ? (
              <div className="pt-2 border-t border-status-warning/30 space-y-2">
                <label className="flex items-center gap-2 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={forceBypass}
                    onChange={(e) => onForceBypassChange(e.target.checked)}
                    disabled={isPending}
                    className="rounded border-border-default text-accent-primary focus:ring-accent-primary disabled:opacity-50"
                  />
                  <span className="font-semibold text-text-primary">
                    Emergency Force Bypass
                  </span>
                </label>
                {forceBypass && (
                  <div>
                    <label className="block text-[11px] font-medium text-status-warning mb-1">
                      Bypass Reason (Audit Logged)
                    </label>
                    <input
                      type="text"
                      value={forceReason}
                      onChange={(e) => onForceReasonChange(e.target.value)}
                      disabled={isPending}
                      placeholder="e.g. Hotfix for critical crash"
                      className="w-full rounded border border-border-default bg-surface-page px-2.5 py-1 text-xs text-text-primary disabled:opacity-50"
                      required
                    />
                  </div>
                )}
              </div>
            ) : (
              <p className="text-status-danger font-semibold text-[11px]">
                Force bypass is disabled on this branch.
              </p>
            )}
          </div>
        )}

        <div>
          <label
            htmlFor="commit-message-input"
            className="block text-xs font-medium text-text-secondary mb-1"
          >
            Commit Message
          </label>
          <input
            id="commit-message-input"
            type="text"
            value={message}
            onChange={(e) => onMessageChange(e.target.value)}
            placeholder="e.g. Pre-WorldEdit update snapshot"
            disabled={isPending || isArchived}
            className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:outline-none focus:border-accent-primary disabled:opacity-50"
          />
        </div>
      </div>
    </Modal>
  );
}

// ==========================================
// 4. Deploy / Restore to Live Confirmation Modal
// ==========================================
export interface DeployLiveOptions {
  applyToLive: boolean;
  startAfterApply: boolean;
}

export interface DeployLiveModalProps {
  serverId: string;
  isOpen: boolean;
  targetCommit?: ServerCommit | null;
  mainHeadSha?: string | null;
  isPending?: boolean;
  serverRunning?: boolean;
  initialBootCheck?: boolean;
  onConfirm: (
    selection: EditSelection,
    targetCommitSha: string,
    runHealthGate: boolean,
    options: DeployLiveOptions,
  ) => Promise<void> | void;
  onClose: () => void;
}

export function DeployLiveModal({
  serverId,
  isOpen,
  targetCommit,
  mainHeadSha,
  isPending = false,
  serverRunning = false,
  initialBootCheck = false,
  onConfirm,
  onClose,
}: DeployLiveModalProps) {
  const review = useEditPreview(serverId, "deploy", isOpen, targetCommit?.id);
  const isRestore = Boolean(targetCommit);
  const [runHealthGate, setRunHealthGate] = useState(initialBootCheck);
  const [restartChecked, setRestartChecked] = useState(
    () => !isRestore && serverRunning,
  );
  const [startChecked, setStartChecked] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const openKey = `${serverId}:${isOpen ? "open" : "closed"}:${targetCommit?.id ?? "main"}`;
  const [prevOpenKey, setPrevOpenKey] = useState(openKey);
  if (openKey !== prevOpenKey) {
    setPrevOpenKey(openKey);
    if (isOpen) {
      review.reset();
      setError(null);
      setRunHealthGate(initialBootCheck);
      setRestartChecked(!isRestore && serverRunning);
      setStartChecked(false);
    }
  }

  const displaySha = targetCommit?.id ?? mainHeadSha ?? null;
  const unresolvedConflicts = (review.preview?.entries ?? []).filter(
    (entry) => entry.action === "conflict" && !review.choices[entry.path],
  );
  const deployDisabledReason =
    unresolvedConflicts.length > 0
      ? `Resolve ${unresolvedConflicts.length} file conflict${unresolvedConflicts.length === 1 ? "" : "s"} above (or click 'Use merged files for all') to continue.`
      : !review.preview && !review.error
        ? "Checking changes before deploying…"
        : null;
  const confirmDisabled = isPending || !review.selection;

  const handleConfirm = async () => {
    if (!review.selection || !review.preview?.saved_sha) return;
    setError(null);
    let applyToLive = true;
    let startAfterApply = false;
    if (serverRunning) {
      if (isRestore) {
        applyToLive = restartChecked;
        startAfterApply = restartChecked;
      } else {
        applyToLive = true;
        startAfterApply = restartChecked;
      }
    } else {
      applyToLive = true;
      startAfterApply = startChecked;
    }
    try {
      await onConfirm(review.selection, review.preview.saved_sha, runHealthGate, {
        applyToLive,
        startAfterApply,
      });
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Deployment failed.");
    }
  };

  return (
    <Modal
      open={isOpen}
      onClose={isPending ? () => undefined : onClose}
      title={isRestore ? "Restore Snapshot to Live Server" : "Deploy main to Live Server"}
      description={
        displaySha
          ? `Target snapshot: ${displaySha.slice(0, 8)}${targetCommit?.message ? ` — ${targetCommit.message}` : ""}`
          : "Exports main branch files safely onto your live server."
      }
      size="lg"
      closeOnBackdrop={!isPending}
      closeOnEscape={!isPending}
      footer={
        <div className="space-y-2">
          {deployDisabledReason && (
            <p role="status" className="text-right text-xs text-status-warning">
              {deployDisabledReason}
            </p>
          )}
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              disabled={isPending}
              className="rounded-lg border border-border-default bg-surface-page px-3.5 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer disabled:opacity-50"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={handleConfirm}
              disabled={confirmDisabled}
              className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer disabled:opacity-50 shadow-xs"
            >
              <Icon name={isRestore ? "restart" : "upload"} size={13} />
              {isPending
                ? isRestore
                  ? "Restoring..."
                  : "Applying..."
                : isRestore
                  ? "Restore"
                  : "Apply"}
            </button>
          </div>
        </div>
      }
    >
      <div className="space-y-4">
        {error && (
          <div
            role="alert"
            className="rounded-lg border border-status-danger-border bg-status-danger-bg p-3 text-xs text-status-danger"
          >
            {error}
          </div>
        )}

        <p className="text-xs text-text-secondary">
          {isRestore
            ? "Restores the selected snapshot to the live server with automatic backup protection. Worlds and player data are preserved."
            : "Applies merged changes from main to the live server with automatic backup protection. Worlds and player data are preserved."}
        </p>

        {serverRunning ? (
          <label
            htmlFor="deploy-restart"
            data-testid="deploy-restart-row"
            className="flex items-center gap-2.5 rounded-lg border border-border-default bg-surface-page px-3 py-2 cursor-pointer"
          >
            <input
              id="deploy-restart"
              data-testid="deploy-restart"
              type="checkbox"
              checked={restartChecked}
              onChange={(e) => setRestartChecked(e.target.checked)}
              disabled={isPending}
              className="h-3.5 w-3.5 rounded border-border-default accent-accent-primary cursor-pointer"
            />
            <span className="text-xs font-medium text-text-primary">Restart</span>
          </label>
        ) : (
          <label
            htmlFor="deploy-start"
            data-testid="deploy-start-row"
            className="flex items-center gap-2.5 rounded-lg border border-border-default bg-surface-page px-3 py-2 cursor-pointer"
          >
            <input
              id="deploy-start"
              data-testid="deploy-start"
              type="checkbox"
              checked={startChecked}
              onChange={(e) => setStartChecked(e.target.checked)}
              disabled={isPending}
              className="h-3.5 w-3.5 rounded border-border-default accent-accent-primary cursor-pointer"
            />
            <span className="text-xs font-medium text-text-primary">Start</span>
          </label>
        )}

        <label
          htmlFor="deploy-run-health-gate"
          data-testid="deploy-run-health-gate-row"
          className="flex items-center gap-2.5 rounded-lg border border-border-default bg-surface-page px-3 py-2 cursor-pointer"
        >
          <input
            id="deploy-run-health-gate"
            data-testid="deploy-run-health-gate"
            type="checkbox"
            checked={runHealthGate}
            onChange={(e) => setRunHealthGate(e.target.checked)}
            disabled={isPending}
            className="h-3.5 w-3.5 rounded border-border-default accent-accent-primary cursor-pointer"
          />
          <span className="text-xs font-medium text-text-primary">Boot check</span>
        </label>

        <EditPreviewReview review={review} disabled={isPending} isRestore={isRestore} />
      </div>
    </Modal>
  );
}

interface MergeConflictItem {
  path?: string;
  key_path?: string;
  base?: string;
  ours?: string;
  theirs?: string;
}

interface SecretFindingItem {
  path?: string;
  key_path?: string;
  pattern?: string;
  message?: string;
  line?: number;
}

interface MergeBranchModalProps {
  isOpen: boolean;
  serverId: string;
  branches: ServerBranch[];
  selectedBranch?: string;
  initialSourceBranch?: string | null;
  serverRunning?: boolean;
  onMerged?: () => void;
  onSourceBranchDeleted?: (branchName: string) => void;
  onDeployMain?: () => void;
  onApplyAndRestart?: () => void;
  onBootCheckBranch?: (branch: string) => void;
  onClose: () => void;
}

export function MergeBranchModal({
  isOpen,
  serverId,
  branches,
  selectedBranch,
  initialSourceBranch,
  serverRunning = false,
  onMerged,
  onSourceBranchDeleted,
  onDeployMain,
  onApplyAndRestart,
  onBootCheckBranch,
  onClose,
}: MergeBranchModalProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const nonArchived = useMemo(
    () => (branches || []).filter((b) => b.status !== "archived"),
    [branches],
  );

  const resolvePreferredSource = (target: string) =>
    initialSourceBranch && initialSourceBranch !== target
      ? initialSourceBranch
      : selectedBranch && selectedBranch !== target
        ? selectedBranch
        : nonArchived.find((b) => b.name !== target)?.name ?? "";

  const [targetBranch, setTargetBranch] = useState("main");
  const [sourceBranch, setSourceBranch] = useState(() =>
    isOpen ? resolvePreferredSource("main") : "",
  );
  const [message, setMessage] = useState("");
  const [forceBypass, setForceBypass] = useState(false);
  const [forceReason, setForceReason] = useState("");
  const [pending, setPending] = useState(false);
  const [mergeCompleted, setMergeCompleted] = useState(false);
  const [deleteAfterMerge, setDeleteAfterMerge] = useState(true);
  const [liveSync, setLiveSync] = useState<"applied" | "pending" | null>(null);
  const [liveSyncReason, setLiveSyncReason] = useState<string | null>(null);
  const [branchDeleteNotice, setBranchDeleteNotice] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [conflicts, setConflicts] = useState<MergeConflictItem[]>([]);
  const [findings, setFindings] = useState<SecretFindingItem[]>([]);
  const [dirtyState, setDirtyState] = useState<{
    branch: string;
    paths: string[];
    fromError: boolean;
  } | null>(null);
  const [confirmDiscardOpen, setConfirmDiscardOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [completedSnapshot, setCompletedSnapshot] = useState<{
    sourceBranch: string;
    targetBranch: string;
    liveSync: "applied" | "pending" | null;
    liveSyncReason: string | null;
    deleted: boolean;
  } | null>(null);
  const [sourceSelectionTouched, setSourceSelectionTouched] = useState(false);

  const [rawPreviewDiff, setRawPreviewDiff] = useState<DiffResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewNonce, setPreviewNonce] = useState(0);

  const [prevIsOpen, setPrevIsOpen] = useState(isOpen);
  if (isOpen !== prevIsOpen) {
    setPrevIsOpen(isOpen);
    if (isOpen) {
      const preferredTarget = "main";
      const preferredSource =
        initialSourceBranch && initialSourceBranch !== preferredTarget
          ? initialSourceBranch
          : selectedBranch && selectedBranch !== preferredTarget
            ? selectedBranch
            : nonArchived.find((b) => b.name !== preferredTarget)?.name ?? "";
      setTargetBranch(preferredTarget);
      setSourceBranch(preferredSource);
      setMessage("");
      setForceBypass(false);
      setForceReason("");
      setMergeCompleted(false);
      setDeleteAfterMerge(true);
      setLiveSync(null);
      setLiveSyncReason(null);
      setBranchDeleteNotice(null);
      setWarnings([]);
      setConflicts([]);
      setFindings([]);
      setDirtyState(null);
      setConfirmDiscardOpen(false);
      setError(null);
      setRawPreviewDiff(null);
      setPreviewError(null);
      setCompletedSnapshot(null);
      setSourceSelectionTouched(false);
    }
  }

  // Wait for the branch list before settling on a default source branch so
  // an initially empty list cannot latch an empty selection.
  if (
    isOpen &&
    !mergeCompleted &&
    !sourceSelectionTouched &&
    !sourceBranch &&
    nonArchived.length > 0
  ) {
    const preferredSource = resolvePreferredSource(targetBranch);
    if (preferredSource) {
      setSourceBranch(preferredSource);
    }
  }

  const canPreviewDiff =
    isOpen &&
    Boolean(serverId) &&
    Boolean(sourceBranch) &&
    Boolean(targetBranch) &&
    sourceBranch !== targetBranch;
  const previewDiff = canPreviewDiff ? rawPreviewDiff : null;

  // Live pre-merge diff preview
  useEffect(() => {
    if (!canPreviewDiff) {
      return;
    }
    let alive = true;
    void Promise.resolve().then(() => {
      if (alive) {
        setPreviewLoading(true);
        setPreviewError(null);
      }
    });
    api
      .diffCommits(serverId, targetBranch, sourceBranch)
      .then((res) => {
        if (alive) {
          setRawPreviewDiff(res);
          setPreviewError(null);
        }
      })
      .catch(() => {
        if (alive) {
          setRawPreviewDiff(null);
          setPreviewError("Could not load the change preview.");
        }
      })
      .finally(() => {
        if (alive) setPreviewLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [canPreviewDiff, serverId, sourceBranch, targetBranch, api, previewNonce]);

  // Proactive non-blocking check for uncommitted changes on the selected
  // source or target branch worktrees, so recovery actions can be offered
  // before a merge attempt fails.
  useEffect(() => {
    if (!isOpen || !serverId) {
      return;
    }
    if (typeof api.getLiveChanges !== "function") {
      return;
    }
    const branchesToScan = [sourceBranch, targetBranch].filter(
      (branch, index, all): branch is string =>
        Boolean(branch) && all.indexOf(branch) === index,
    );
    if (branchesToScan.length === 0) {
      return;
    }
    let alive = true;
    void (async () => {
      for (const branch of branchesToScan) {
        if (!alive) return;
        try {
          const res = await api.getLiveChanges(serverId, branch);
          if (!alive) return;
          const paths = Array.isArray(res?.changes)
            ? res.changes
                .map((c) => (typeof c?.path === "string" ? c.path : ""))
                .filter(Boolean)
            : [];
          if (paths.length > 0) {
            setDirtyState({ branch, paths, fromError: false });
            return;
          }
        } catch {
          // Non-blocking best-effort scan
        }
      }
      if (alive) {
        setDirtyState((prev) => (prev && !prev.fromError ? null : prev));
      }
    })();
    return () => {
      alive = false;
    };
  }, [isOpen, serverId, sourceBranch, targetBranch, api]);

  if (!isOpen) return null;

  const completedSourceBranch = completedSnapshot?.sourceBranch ?? sourceBranch;
  const completedTargetBranch = completedSnapshot?.targetBranch ?? targetBranch;
  const completedLiveSync = completedSnapshot ? completedSnapshot.liveSync : liveSync;
  const completedLiveSyncReason = completedSnapshot
    ? completedSnapshot.liveSyncReason
    : liveSyncReason;

  const sources = nonArchived.filter((b) => b.name !== targetBranch);
  const targetBranchObj = nonArchived.find((b) => b.name === targetBranch) ?? null;
  const sourceBranchObj = nonArchived.find((b) => b.name === sourceBranch) ?? null;
  const branchVersionLabel = (branch: ServerBranch | null) =>
    [
      branch?.server_type ? formatServerTypeLabel(branch.server_type) : "",
      branch?.minecraft_version ?? "",
    ]
      .filter(Boolean)
      .join(" ") || null;
  const requiresForceForCustomProtected = Boolean(
    targetBranch !== "main" &&
      targetBranchObj?.is_protected &&
      targetBranchObj.protection_policy &&
      !targetBranchObj.protection_policy.allow_direct_commit,
  );

  const legacyConfigChangeCount = previewDiff
    ? (Array.isArray(previewDiff.configs?.added)
        ? previewDiff.configs.added.length
        : Object.keys(previewDiff.configs?.added ?? {}).length) +
      (Array.isArray(previewDiff.configs?.modified)
        ? previewDiff.configs.modified.length
        : Object.keys(previewDiff.configs?.modified ?? {}).length) +
      (Array.isArray(previewDiff.configs?.removed)
        ? previewDiff.configs.removed.length
        : Object.keys(previewDiff.configs?.removed ?? {}).length)
    : 0;
  const legacyModChangeCount = previewDiff
    ? (previewDiff.mods?.added?.length ?? 0) +
      (previewDiff.mods?.modified?.length ?? 0) +
      (previewDiff.mods?.removed?.length ?? 0)
    : 0;
  const configChangeCount =
    typeof previewDiff?.config_files_changed === "number"
      ? previewDiff.config_files_changed
      : legacyConfigChangeCount;
  const modChangeCount =
    typeof previewDiff?.plugins_mods_changed === "number"
      ? previewDiff.plugins_mods_changed
      : legacyModChangeCount;
  const versionChanged = Boolean(
    previewDiff &&
      (previewDiff.version_changed ||
        previewDiff.core_jar_changed ||
        previewDiff.loader_changed ||
        previewDiff.minecraft_version ||
        previewDiff.server_type),
  );
  const settingsChanged = Boolean(
    previewDiff &&
      (previewDiff.settings_changed || (previewDiff.settings_changed_count ?? 0) > 0),
  );
  const commitsAhead = previewDiff?.commits_ahead ?? 0;
  const hasAnyChanges = Boolean(
    previewDiff &&
      (previewDiff.has_changes ||
        configChangeCount > 0 ||
        modChangeCount > 0 ||
        versionChanged ||
        settingsChanged ||
        commitsAhead > 0),
  );

  const isUpToDate = Boolean(previewDiff && !previewLoading && !hasAnyChanges);

  // The source can already be merged into main's history while the live
  // main server still runs an older version (for example when the
  // automatic live sync after the merge could not complete). The branch
  // list reports main's live version and the source branch's version, so
  // a mismatch here means deploying main — not merging again — is the
  // action that applies the source version to the live server.
  const liveMainLabel =
    targetBranch === "main" ? branchVersionLabel(targetBranchObj) : null;
  const sourceVersionLabel = branchVersionLabel(sourceBranchObj);
  const liveMainBehindSource = Boolean(
    isUpToDate &&
      targetBranch === "main" &&
      sourceBranch &&
      sourceBranch !== "main" &&
      liveMainLabel &&
      sourceVersionLabel &&
      (targetBranchObj?.minecraft_version !== sourceBranchObj?.minecraft_version ||
        (targetBranchObj?.server_type &&
          sourceBranchObj?.server_type &&
          targetBranchObj.server_type !== sourceBranchObj.server_type)),
  );

  const canSubmit =
    !pending &&
    !isUpToDate &&
    !previewLoading &&
    !previewError &&
    Boolean(sourceBranch) &&
    Boolean(targetBranch) &&
    sourceBranch !== targetBranch;

  const handleDeleteSourceBranchNow = async () => {
    if (!sourceBranch || sourceBranch === "main") return;
    if (typeof api.deleteServerBranch !== "function") return;
    setPending(true);
    setError(null);
    setBranchDeleteNotice(null);
    try {
      await api.deleteServerBranch(serverId, sourceBranch);
      onSourceBranchDeleted?.(sourceBranch);
      onMerged?.();
      onClose();
    } catch {
      setBranchDeleteNotice(
        `Branch '${sourceBranch}' could not be deleted. You can delete it from Manage Branches.`,
      );
    } finally {
      setPending(false);
    }
  };

  const submit = async (onDirty: "reject" | "commit" | "discard" = "reject") => {
    if (pending) return;
    if (onDirty === "reject") {
      if (!canSubmit) return;
    } else if (
      // Dirty-panel actions must run even when the committed preview looks
      // up to date: the pending changes are not in either branch head yet,
      // so the preview alone would block (and silently swallow) the save.
      // They apply whether the dirty worktree is the source or the target.
      !sourceBranch ||
      !targetBranch ||
      sourceBranch === targetBranch ||
      !dirtyState ||
      (dirtyState.branch !== sourceBranch && dirtyState.branch !== targetBranch)
    ) {
      return;
    }
    setPending(true);
    setLiveSyncReason(null);
    setBranchDeleteNotice(null);
    setWarnings([]);
    setConflicts([]);
    setFindings([]);
    setConfirmDiscardOpen(false);
    setError(null);
    try {
      const res = await api.mergeServerCommits(serverId, {
        target_branch_name: targetBranch,
        source_branch_name: sourceBranch,
        message: message.trim() || `Merge branch '${sourceBranch}' into ${targetBranch}`,
        force: forceBypass,
        force_reason: forceBypass ? forceReason.trim() || null : null,
        force_bypass_protection: forceBypass,
        ...(onDirty !== "reject" ? { on_dirty: onDirty } : {}),
      });
      setDirtyState(null);
      if (onDirty !== "reject") {
        // The save/discard just landed on the source branch; re-run the
        // compare preview against the new heads before continuing.
        setPreviewNonce((n) => n + 1);
      }
      const nextWarnings = Array.isArray(res?.warnings)
        ? res.warnings.map((w) => String(w))
        : [];
      const nextLiveSync =
        res?.live_sync === "applied" || res?.live_sync === "pending"
          ? res.live_sync
          : null;
      setLiveSync(nextLiveSync);
      setLiveSyncReason(
        typeof res?.live_sync_reason === "string" && res.live_sync_reason.trim()
          ? res.live_sync_reason
          : null,
      );
      setWarnings(nextWarnings);

      let deleteFailed = false;
      if (
        deleteAfterMerge &&
        sourceBranch &&
        sourceBranch !== "main" &&
        typeof api.deleteServerBranch === "function"
      ) {
        try {
          await api.deleteServerBranch(serverId, sourceBranch);
          onSourceBranchDeleted?.(sourceBranch);
        } catch {
          deleteFailed = true;
          setBranchDeleteNotice(
            `Merged successfully, but branch '${sourceBranch}' could not be deleted automatically. You can delete it from Manage Branches.`,
          );
        }
      }
      setCompletedSnapshot({
        sourceBranch,
        targetBranch,
        liveSync: nextLiveSync,
        liveSyncReason:
          typeof res?.live_sync_reason === "string" && res.live_sync_reason.trim()
            ? res.live_sync_reason
            : null,
        deleted: Boolean(
          deleteAfterMerge && sourceBranch && sourceBranch !== "main" && !deleteFailed,
        ),
      });
      onMerged?.();

      if (targetBranch === "main" || nextWarnings.length > 0 || deleteFailed) {
        setMergeCompleted(true);
      } else {
        onClose();
      }
    } catch (e: unknown) {
      const errObj = e as { code?: string; detail?: unknown; message?: string } | null;
      const detail = errObj?.detail ?? null;
      let handledDirty = false;
      if (detail && typeof detail === "object" && !Array.isArray(detail)) {
        const detailRec = detail as {
          conflicts?: unknown;
          findings?: unknown;
          branch?: unknown;
          dirty_paths?: unknown;
        };
        if (Array.isArray(detailRec.conflicts)) {
          setConflicts(detailRec.conflicts as MergeConflictItem[]);
        }
        if (Array.isArray(detailRec.findings)) {
          setFindings(detailRec.findings as SecretFindingItem[]);
        }
        if (errObj?.code === "DIRTY_WORKTREE" || Array.isArray(detailRec.dirty_paths)) {
          const dirtyBranch =
            typeof detailRec.branch === "string" && detailRec.branch.trim()
              ? detailRec.branch.trim()
              : sourceBranch;
          const dirtyPaths = Array.isArray(detailRec.dirty_paths)
            ? detailRec.dirty_paths.map((p) => String(p)).filter(Boolean)
            : [];
          setDirtyState({ branch: dirtyBranch, paths: dirtyPaths, fromError: true });
          handledDirty = true;
        }
      } else if (errObj?.code === "DIRTY_WORKTREE") {
        setDirtyState({ branch: sourceBranch, paths: [], fromError: true });
        handledDirty = true;
      }
      if (!handledDirty) {
        setError(errObj?.message ?? "Merge failed.");
      } else if (onDirty !== "reject") {
        setPreviewNonce((n) => n + 1);
      }
    } finally {
      setPending(false);
    }
  };

  return (
    <Modal
      open={isOpen}
      onClose={pending ? () => undefined : onClose}
      title="Merge Branch"
      description="Combine verified changes from a working branch into another branch."
      size="xl"
      closeOnBackdrop={!pending}
      closeOnEscape={!pending}
      footer={
        mergeCompleted ? (
          <div className="flex flex-wrap justify-end gap-2">
            {completedTargetBranch === "main" && completedLiveSync === "pending" && serverRunning ? (
              <>
                <button
                  type="button"
                  onClick={onClose}
                  className="rounded-lg border border-border-default bg-surface-page px-3.5 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer"
                >
                  Apply Later
                </button>
                {(onApplyAndRestart || onDeployMain) && (
                  <button
                    type="button"
                    onClick={() => {
                      onClose();
                      (onApplyAndRestart ?? onDeployMain)?.();
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer shadow-xs"
                  >
                    <Icon name="restart" size={13} />
                    Apply &amp; Restart Now
                  </button>
                )}
              </>
            ) : (
              <>
                <button
                  type="button"
                  onClick={onClose}
                  className="rounded-lg border border-border-default bg-surface-page px-3.5 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer"
                >
                  Done
                </button>
                {completedTargetBranch === "main" && completedLiveSync === "pending" && !serverRunning && onDeployMain && (
                  <button
                    type="button"
                    onClick={() => {
                      onClose();
                      onDeployMain();
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer shadow-xs"
                  >
                    <Icon name="upload" size={13} />
                    Apply
                  </button>
                )}
                {completedTargetBranch === "main" && completedLiveSync === null && onDeployMain && (
                  <button
                    type="button"
                    onClick={() => {
                      onClose();
                      onDeployMain();
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer shadow-xs"
                  >
                    <Icon name="upload" size={13} />
                    Apply
                  </button>
                )}
              </>
            )}
          </div>
        ) : (
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              disabled={pending}
              className="rounded-lg border border-border-default bg-surface-page px-3.5 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer disabled:opacity-50"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={() => void submit("reject")}
              disabled={!canSubmit}
              className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed shadow-xs"
            >
              <Icon name="version-branch" size={13} />
              {pending ? "Merging..." : "Merge Branch"}
            </button>
          </div>
        )
      }
    >
      {mergeCompleted ? (
        <div className="space-y-4">
          <div className="rounded-lg border border-status-success-border bg-status-success-bg p-3.5 text-xs text-status-success space-y-1">
            <div className="font-semibold flex items-center gap-1.5">
              <Icon name="check" size={14} />
              <span>
                Merged <code className="font-mono">{completedSourceBranch}</code> into{" "}
                <code className="font-mono">{completedTargetBranch}</code>
              </span>
            </div>
            {completedTargetBranch === "main" && completedLiveSync === "applied" && (
              <p className="text-text-secondary">
                These changes are now live on your server. The next time you press Start, the
                merged plugins, mods and settings will be used — no extra steps needed.
              </p>
            )}
            {completedTargetBranch === "main" && completedLiveSync === "pending" && serverRunning && (
              <p className="text-text-secondary">
                Changes merged to main. Restart the server now to apply them, or apply later?
              </p>
            )}
            {completedTargetBranch === "main" && completedLiveSync === "pending" && !serverRunning && (
              <p className="text-text-secondary">
                Your changes are merged into <code className="font-mono">main</code>, but they are
                not live on your server yet. Apply them before starting the server so the merged
                plugins, mods and settings are used.
              </p>
            )}
            {completedTargetBranch === "main" && completedLiveSync === null && (
              <p className="text-text-secondary">
                Your changes are now committed on <code className="font-mono">main</code>. Deploy{" "}
                <code className="font-mono">main</code> to apply them to the running live server.
              </p>
            )}
          </div>

          {completedLiveSyncReason && completedLiveSync === "pending" && (
            <p className="rounded-lg border border-status-warning-border bg-status-warning-bg p-3 text-xs text-status-warning">
              {completedLiveSyncReason}
            </p>
          )}

          {branchDeleteNotice && (
            <div
              role="status"
              className="rounded-lg border border-status-warning-border bg-status-warning-bg p-3 text-xs text-status-warning"
            >
              {branchDeleteNotice}
            </div>
          )}

          {warnings.length > 0 && (
            <div className="rounded-lg border border-status-warning-border bg-status-warning-bg p-3 text-xs text-status-warning space-y-1">
              <div className="font-semibold">Merge Warnings</div>
              <ul className="list-disc pl-4 space-y-0.5 text-text-primary">
                {warnings.map((w, i) => (
                  <li key={i}>{w}</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      ) : (
        <div className="space-y-4">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label
                htmlFor="merge-source-select"
                className="block text-xs font-medium text-text-secondary mb-1"
              >
                Source Branch (changes from)
              </label>
              <select
                id="merge-source-select"
                value={sourceBranch}
                onChange={(e) => {
                  setSourceSelectionTouched(true);
                  setSourceBranch(e.target.value);
                  setDirtyState(null);
                  setConfirmDiscardOpen(false);
                  if (e.target.value === "main") {
                    setDeleteAfterMerge(false);
                  }
                }}
                disabled={pending}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:outline-none focus:border-accent-primary"
              >
                <option value="">Select source branch</option>
                {sources.map((b) => (
                  <option key={b.id ?? b.name} value={b.name}>
                    {b.name}
                  </option>
                ))}
              </select>
            </div>

            <div>
              <label
                htmlFor="merge-target-select"
                className="block text-xs font-medium text-text-secondary mb-1"
              >
                Target Branch (merge into)
              </label>
              <select
                id="merge-target-select"
                value={targetBranch}
                onChange={(e) => {
                  setTargetBranch(e.target.value);
                }}
                disabled={pending}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:outline-none focus:border-accent-primary"
              >
                {nonArchived.map((b) => (
                  <option key={b.id ?? b.name} value={b.name}>
                    {b.name}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {targetBranch === "main" && sourceBranch && !isUpToDate && onBootCheckBranch && (
            <div
              data-testid="merge-boot-check-row"
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border-subtle bg-surface-page p-3 text-xs"
            >
              <div className="min-w-0">
                <p className="font-semibold text-text-primary">
                  Want to check this branch boots cleanly first?
                </p>
                <p className="text-text-muted">
                  Starts an isolated test copy of{" "}
                  <code className="font-mono">{sourceBranch}</code>. Nothing on your live server
                  changes.
                </p>
              </div>
              <button
                type="button"
                disabled={pending}
                onClick={() => onBootCheckBranch(sourceBranch)}
                className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-3 py-1.5 text-xs font-semibold text-text-primary hover:bg-surface-hover disabled:opacity-50 cursor-pointer shrink-0"
              >
                <Icon name="play" size={12} />
                Boot check
              </button>
            </div>
          )}

          {/* Pre-merge Diff Preview */}
          {sourceBranch && targetBranch && sourceBranch !== targetBranch && (
            <div className="min-h-[72px] rounded-lg border border-border-subtle bg-surface-page p-3 text-xs space-y-1.5">
              <div className="font-semibold text-text-secondary flex items-center justify-between">
                <span>
                  Preview: <code className="font-mono">{targetBranch}</code> ←{" "}
                  <code className="font-mono">{sourceBranch}</code>
                </span>
                {previewLoading && (
                  <span className="text-[11px] text-text-muted italic">
                    Checking changes...
                  </span>
                )}
              </div>
              {!previewLoading && previewError && (
                <div
                  role="alert"
                  data-testid="merge-preview-error"
                  className="flex flex-wrap items-center justify-between gap-2 text-status-danger"
                >
                  <span>{previewError}</span>
                  <button
                    type="button"
                    disabled={pending}
                    onClick={() => {
                      setPreviewError(null);
                      setPreviewNonce((n) => n + 1);
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-2.5 py-1 text-[11px] font-semibold text-text-primary hover:bg-surface-hover disabled:opacity-50 cursor-pointer shrink-0"
                  >
                    Retry Preview
                  </button>
                </div>
              )}
              {previewLoading && (
                <p data-testid="merge-preview-loading" className="text-[11px] text-text-muted">
                  Loading changes…
                </p>
              )}
              {!previewLoading && previewDiff && (
                <div className="flex flex-wrap items-center gap-3 text-[11px] text-text-muted">
                  <span>
                    <strong className="text-text-primary">{configChangeCount}</strong> config file
                    {configChangeCount === 1 ? "" : "s"} changed
                  </span>
                  <span>·</span>
                  <span>
                    <strong className="text-text-primary">{modChangeCount}</strong> plugin/mod
                    {modChangeCount === 1 ? "" : "s"} changed
                  </span>
                  {settingsChanged && (
                    <>
                      <span>·</span>
                      <span>
                        <strong className="text-text-primary">
                          {previewDiff.settings_changed_count ?? 0}
                        </strong>{" "}
                        settings changed
                      </span>
                    </>
                  )}
                  {versionChanged &&
                    previewDiff.source_version &&
                    previewDiff.target_version && (
                      <>
                        <span>·</span>
                        <span>
                          Version: {previewDiff.source_version} → {previewDiff.target_version}
                        </span>
                      </>
                    )}
                  {versionChanged &&
                    !(previewDiff.source_version && previewDiff.target_version) && (
                      <>
                        <span>·</span>
                        <span>
                          Version:{" "}
                          {previewDiff.runtime_changes ??
                            [
                              previewDiff.server_type
                                ? formatServerTypeLabel(previewDiff.server_type.from)
                                : "",
                              previewDiff.minecraft_version?.from ?? "",
                            ]
                              .filter(Boolean)
                              .join(" ")}
                          {" → "}
                          {[
                            previewDiff.server_type
                              ? formatServerTypeLabel(previewDiff.server_type.to)
                              : "",
                            previewDiff.minecraft_version?.to ?? "",
                          ]
                            .filter(Boolean)
                            .join(" ") || "core server changed"}
                        </span>
                      </>
                    )}
                  {!versionChanged && previewDiff.server_type && (
                    <>
                      <span>·</span>
                      <span>
                        Loader: {formatServerTypeLabel(previewDiff.server_type.from)} →{" "}
                        {formatServerTypeLabel(previewDiff.server_type.to)}
                      </span>
                    </>
                  )}
                  {!versionChanged && previewDiff.minecraft_version && (
                    <>
                      <span>·</span>
                      <span>
                        MC: {previewDiff.minecraft_version.from} →{" "}
                        {previewDiff.minecraft_version.to}
                      </span>
                    </>
                  )}
                </div>
              )}
            </div>
          )}

          {isUpToDate && (
            <div
              data-testid="merge-up-to-date-note"
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border-subtle bg-surface-page p-3 text-xs text-text-secondary"
            >
              {liveMainBehindSource ? (
                <div>
                  <p>
                    {sourceBranch} is already merged into {targetBranch}.
                  </p>
                  <p>
                    The live main server is still on {liveMainLabel} — deploy main
                    to apply {sourceVersionLabel}.
                  </p>
                </div>
              ) : (
                <p>
                  This branch has no unmerged changes relative to {targetBranch}.
                </p>
              )}
              <div className="flex flex-wrap items-center gap-2 shrink-0">
                {liveMainBehindSource && onDeployMain && (
                  <button
                    type="button"
                    disabled={pending}
                    onClick={() => {
                      onClose();
                      onDeployMain();
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 cursor-pointer shrink-0"
                  >
                    <Icon name="upload" size={12} />
                    Deploy main to Live
                  </button>
                )}
                {sourceBranch && sourceBranch !== "main" && (
                  <button
                    type="button"
                    disabled={pending}
                    onClick={() => void handleDeleteSourceBranchNow()}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-3 py-1.5 text-xs font-semibold text-text-primary hover:bg-surface-hover disabled:opacity-50 cursor-pointer shrink-0"
                  >
                    <Icon name="trash" size={12} />
                    Delete branch '{sourceBranch}'
                  </button>
                )}
              </div>
            </div>
          )}

          {branchDeleteNotice && (
            <div
              role="status"
              className="rounded-lg border border-status-warning-border bg-status-warning-bg p-3 text-xs text-status-warning"
            >
              {branchDeleteNotice}
            </div>
          )}

          {sourceBranch && sourceBranch !== "main" && (
            <label className="flex items-center gap-2 text-xs text-text-primary cursor-pointer">
              <input
                type="checkbox"
                data-testid="merge-delete-branch-after-merge"
                checked={deleteAfterMerge}
                onChange={(e) => setDeleteAfterMerge(e.target.checked)}
                disabled={pending}
                className="rounded border-border-default accent-accent-primary cursor-pointer disabled:opacity-50"
              />
              <span>
                Delete branch '{sourceBranch}' after merging
              </span>
            </label>
          )}

          <div>
            <label
              htmlFor="merge-message-input"
              className="block text-xs font-medium text-text-secondary mb-1"
            >
              Merge Commit Message (optional)
            </label>
            <input
              id="merge-message-input"
              value={message}
              onChange={(e) => setMessage(e.target.value)}
              disabled={pending}
              placeholder={
                sourceBranch
                  ? `Merge branch '${sourceBranch}' into ${targetBranch}`
                  : "Merge message"
              }
              className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:outline-none focus:border-accent-primary"
            />
          </div>

          {requiresForceForCustomProtected && (
            <div className="rounded-lg border border-status-warning-border bg-status-warning-bg p-3 text-xs space-y-2">
              <label className="flex items-center gap-2 font-semibold text-status-warning cursor-pointer">
                <input
                  type="checkbox"
                  checked={forceBypass}
                  onChange={(e) => setForceBypass(e.target.checked)}
                />
                Override branch protection on &lsquo;{targetBranch}&rsquo;
              </label>
              {forceBypass && (
                <input
                  value={forceReason}
                  onChange={(e) => setForceReason(e.target.value)}
                  placeholder="Override reason (audit logged)"
                  className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-1.5 text-xs text-text-primary"
                />
              )}
            </div>
          )}

          {conflicts.length > 0 && (
            <div
              role="alert"
              className="rounded-lg border border-status-danger-border bg-status-danger-bg p-3 text-xs space-y-2"
            >
              <div className="font-semibold text-status-danger">
                Merge Conflicts Detected ({conflicts.length})
              </div>
              <div className="max-h-44 overflow-y-auto space-y-2">
                {conflicts.map((c, i) => (
                  <div
                    key={i}
                    className="rounded border border-status-danger-border/60 bg-surface-card p-2 space-y-1 break-all"
                  >
                    <div className="font-mono font-semibold text-text-primary">
                      {c.path || "(unknown path)"}
                      {c.key_path ? ` → ${c.key_path}` : ""}
                    </div>
                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-1.5 font-mono text-[11px]">
                      <div className="rounded bg-surface-page p-1.5 text-text-muted">
                        <span className="block text-[10px] uppercase">Base</span>
                        {c.base ?? "—"}
                      </div>
                      <div className="rounded bg-surface-page p-1.5 text-text-primary">
                        <span className="block text-[10px] uppercase text-text-muted">
                          Target ({targetBranch})
                        </span>
                        {c.ours ?? "—"}
                      </div>
                      <div className="rounded bg-surface-page p-1.5 text-accent-primary">
                        <span className="block text-[10px] uppercase text-text-muted">
                          Incoming ({sourceBranch})
                        </span>
                        {c.theirs ?? "—"}
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {findings.length > 0 && (
            <div
              role="alert"
              className="rounded-lg border border-status-danger-border bg-status-danger-bg p-3 text-xs space-y-2"
            >
              <div className="font-semibold text-status-danger">
                Secret Scan Blocked Merge ({findings.length} finding
                {findings.length === 1 ? "" : "s"})
              </div>
              <p className="text-text-secondary">
                Extract sensitive tokens into the encrypted Secret Vault (Sync &amp; Vault tab) before merging.
              </p>
              <div className="max-h-36 overflow-y-auto space-y-1.5">
                {findings.map((f, i) => (
                  <div
                    key={i}
                    className="rounded border border-status-danger-border/60 bg-surface-card p-2 font-mono text-[11px] text-text-primary break-all"
                  >
                    {f.path || "config"}{" "}
                    {f.key_path ? `· ${f.key_path}` : ""}{" "}
                    {f.pattern ? `(${f.pattern})` : ""}{" "}
                    {f.message ? `— ${f.message}` : ""}
                  </div>
                ))}
              </div>
            </div>
          )}

          {dirtyState && (
            <div
              role="alert"
              data-testid="merge-dirty-worktree-panel"
              className="rounded-lg border border-status-warning-border bg-status-warning-bg p-3.5 text-xs space-y-2.5"
            >
              <div className="flex items-start gap-2 font-semibold text-status-warning">
                <Icon name="alert" size={15} className="mt-0.5 shrink-0" />
                <span>
                  Uncommitted changes detected on{" "}
                  <code className="font-mono">{dirtyState.branch}</code>
                  {dirtyState.paths.length > 0
                    ? ` (${dirtyState.paths.length} file${dirtyState.paths.length === 1 ? "" : "s"})`
                    : ""}
                </span>
              </div>

              {dirtyState.paths.length > 0 && (
                <ul
                  data-testid="merge-dirty-paths-list"
                  className="max-h-36 overflow-y-auto rounded-md border border-status-warning-border/50 bg-surface-card divide-y divide-border-subtle font-mono text-[11px]"
                >
                  {dirtyState.paths.map((filePath) => (
                    <li
                      key={filePath}
                      className="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5 text-text-primary break-all"
                    >
                      <span>{filePath}</span>
                      {filePath === "onx-jars.lock.json" && (
                        <span className="rounded bg-status-info-bg border border-status-info-border px-1.5 py-0.5 font-sans text-[10px] font-semibold text-status-info">
                          Pending plugin/mod changes
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              )}

              {dirtyState.branch === "main" ? (
                <div className="space-y-2 pt-1">
                  <p className="text-text-secondary">
                    Production branch <code className="font-mono">main</code> has uncommitted
                    changes in its worktree that must be resolved before merging. Automatic
                    discard is disabled for <code className="font-mono">main</code>.
                  </p>
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      data-testid="merge-save-target-btn"
                      disabled={pending}
                      onClick={() => void submit("commit")}
                      className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 cursor-pointer"
                    >
                      <Icon name="check" size={12} />
                      {pending ? "Saving & Merging..." : "Save Changes & Retry Merge"}
                    </button>
                  </div>
                </div>
              ) : dirtyState.branch === sourceBranch || dirtyState.branch === targetBranch ? (
                <div className="space-y-2 pt-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      data-testid="merge-save-and-continue-btn"
                      disabled={pending}
                      onClick={() => void submit("commit")}
                      className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 cursor-pointer"
                    >
                      <Icon name="check" size={12} />
                      {pending ? "Saving & Merging..." : "Save Changes & Merge"}
                    </button>
                    <button
                      type="button"
                      data-testid="merge-discard-and-continue-btn"
                      disabled={pending}
                      onClick={() => setConfirmDiscardOpen((open) => !open)}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-status-danger-border bg-status-danger-bg px-3 py-1.5 text-xs font-semibold text-status-danger hover:opacity-90 disabled:opacity-50 cursor-pointer"
                    >
                      <Icon name="trash" size={12} />
                      Discard Changes &amp; Merge
                    </button>
                  </div>

                  {confirmDiscardOpen && (
                    <div
                      data-testid="merge-discard-confirm-box"
                      className="rounded-lg border border-status-danger-border bg-status-danger-bg p-2.5 space-y-2"
                    >
                      <p className="text-text-primary">
                        This permanently discards the uncommitted edits listed above on{" "}
                        <code className="font-mono font-semibold">&lsquo;{dirtyState.branch}&rsquo;</code>{" "}
                        before merging.
                      </p>
                      <div className="flex justify-end gap-2">
                        <button
                          type="button"
                          onClick={() => setConfirmDiscardOpen(false)}
                          disabled={pending}
                          className="rounded-lg border border-border-default bg-surface-card px-2.5 py-1 text-[11px] font-medium text-text-secondary hover:bg-surface-hover cursor-pointer"
                        >
                          Cancel
                        </button>
                        <button
                          type="button"
                          data-testid="merge-confirm-discard-btn"
                          disabled={pending}
                          onClick={() => void submit("discard")}
                          className="rounded-lg bg-status-danger px-2.5 py-1 text-[11px] font-semibold text-accent-contrast-text hover:opacity-90 disabled:opacity-50 cursor-pointer"
                        >
                          {pending ? "Discarding & Merging..." : "Confirm Discard & Merge"}
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              ) : (
                <p className="text-text-secondary">
                  Commit or discard the uncommitted files on{" "}
                  <code className="font-mono">{dirtyState.branch}</code> before retrying this merge.
                </p>
              )}
            </div>
          )}

          {error && (
            <div
              role="alert"
              className="rounded-lg border border-status-danger-border bg-status-danger-bg p-2.5 text-xs text-status-danger"
            >
              {error}
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}

// ==========================================
// 6. Live Data & Secret Vault Modal (upgraded to size="xl" + sticky footer)
// ==========================================
interface ClassCVaultModalProps {
  isOpen: boolean;
  serverId: string;
  canEdit?: boolean;
  onClose: () => void;
}

export function ClassCVaultModal({
  isOpen,
  serverId,
  canEdit = true,
  onClose,
}: ClassCVaultModalProps) {
  const [tab, setTab] = useState("snapshots");
  const [snapshots, setSnapshots] = useState<ClassCSnapshot[]>([]);
  const [dynamic, setDynamic] = useState<DynamicClassCEntry[]>([]);
  const [secrets, setSecrets] = useState<SecretMetadata[]>([]);
  const [pinned, setPinned] = useState(false);
  const [branch, setBranch] = useState("");
  const [path, setPath] = useState("");
  const [keyName, setKeyName] = useState("");
  const [secretValue, setSecretValue] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  const fetchVaultData = useCallback(async () => {
    const api = (await import("@/services/api")).createAuthenticatedApi();
    const [s, d, sec] = await Promise.all([
      api.listClassCSnapshots(serverId),
      api.listDynamicClassC(serverId),
      api.listSecrets(serverId),
    ]);
    return { snapshots: s, dynamic: d, secrets: sec };
  }, [serverId]);

  const applyVaultData = useCallback(
    (data: {
      snapshots: ClassCSnapshot[];
      dynamic: DynamicClassCEntry[];
      secrets: SecretMetadata[];
    }) => {
      setSnapshots(Array.isArray(data.snapshots) ? data.snapshots : []);
      setDynamic(Array.isArray(data.dynamic) ? data.dynamic : []);
      setSecrets(Array.isArray(data.secrets) ? data.secrets : []);
      setLoadError(null);
    },
    [],
  );

  const reloadVault = useCallback(async () => {
    try {
      const data = await fetchVaultData();
      applyVaultData(data);
    } catch (e: unknown) {
      setLoadError(
        e instanceof Error ? e.message : "Failed to load vault data.",
      );
    }
  }, [fetchVaultData, applyVaultData]);

  useEffect(() => {
    if (!isOpen) return;
    let active = true;
    void (async () => {
      try {
        const data = await fetchVaultData();
        if (!active) return;
        applyVaultData(data);
      } catch (e: unknown) {
        if (active) {
          setLoadError(
            e instanceof Error ? e.message : "Failed to load vault data.",
          );
        }
      }
    })();
    return () => {
      active = false;
    };
  }, [isOpen, fetchVaultData, applyVaultData]);

  if (!isOpen) return null;

  const apiCall = async <T,>(fn: (api: AuthenticatedApi) => Promise<T>): Promise<T> => {
    const api = (await import("@/services/api")).createAuthenticatedApi();
    return fn(api);
  };

  return (
    <Modal
      open={isOpen}
      onClose={onClose}
      title="Live Data & Secret Vault"
      size="xl"
      footer={
        <div className="flex justify-end">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-border-default bg-surface-page px-4 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer"
          >
            Close
          </button>
        </div>
      }
    >
      <div className="space-y-3">
        {loadError && (
          <div
            role="alert"
            data-testid="vault-load-error"
            className="flex items-center justify-between gap-3 rounded-lg border border-status-danger-border bg-status-danger-bg px-3 py-2 text-xs text-status-danger"
          >
            <span>
              Could not load vault data: {loadError}
            </span>
            <button
              type="button"
              onClick={() => void reloadVault()}
              className="shrink-0 rounded-lg border border-status-danger-border bg-surface-card px-2.5 py-1 font-medium text-status-danger hover:bg-surface-hover cursor-pointer"
            >
              Retry
            </button>
          </div>
        )}
        <div className="flex gap-2 border-b border-border-subtle pb-2">
          <button
            type="button"
            onClick={() => setTab("snapshots")}
            className={`rounded-md px-2.5 py-1 text-xs font-medium cursor-pointer transition-colors ${
              tab === "snapshots"
                ? "bg-accent-primary text-accent-contrast-text"
                : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
            }`}
          >
            Snapshots
          </button>
          <button
            type="button"
            onClick={() => setTab("dynamic")}
            className={`rounded-md px-2.5 py-1 text-xs font-medium cursor-pointer transition-colors ${
              tab === "dynamic"
                ? "bg-accent-primary text-accent-contrast-text"
                : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
            }`}
          >
            Live Runtime
          </button>
          <button
            type="button"
            onClick={() => setTab("secrets")}
            className={`rounded-md px-2.5 py-1 text-xs font-medium cursor-pointer transition-colors ${
              tab === "secrets"
                ? "bg-accent-primary text-accent-contrast-text"
                : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
            }`}
          >
            Secrets
          </button>
        </div>

        {tab === "snapshots" && (
          <div className="space-y-2">
            {canEdit && (
              <div className="flex items-center justify-between gap-2">
                <label className="inline-flex items-center gap-1.5 text-xs text-text-secondary cursor-pointer">
                  <input
                    type="checkbox"
                    checked={pinned}
                    onChange={(e) => setPinned(e.target.checked)}
                    className="rounded border-border-default text-accent-primary focus:ring-accent-primary"
                  />
                  Pin snapshot
                </label>
                <button
                  type="button"
                  onClick={async () => {
                    try {
                      await apiCall((api) => api.createClassCSnapshot(serverId, { pinned }));
                      setMessage(null);
                      await reloadVault();
                    } catch (e: unknown) {
                      setMessage(e instanceof Error ? e.message : "Failed to create snapshot");
                    }
                  }}
                  className="rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer"
                >
                  Create Live Data Snapshot
                </button>
              </div>
            )}
            {snapshots.map((s) => (
              <div
                key={s.snapshot_id}
                className="flex items-center justify-between gap-2 text-xs border border-border-subtle bg-surface-page rounded-lg p-2.5"
              >
                <div className="min-w-0">
                  <div className="font-mono text-text-primary truncate">{s.snapshot_id}</div>
                  <div className="text-text-muted">
                    {formatDateTime(s.created_at)} · {s.entry_count} entries ·{" "}
                    {formatBytes(s.archive_size_bytes)}
                    {s.manifest_sha256 ? ` · ${s.manifest_sha256.slice(0, 8)}` : ""}
                  </div>
                  {s.pinned && (
                    <span className="text-[10px] font-medium text-accent-primary">Pinned</span>
                  )}
                </div>
                {canEdit && (
                  <div className="flex gap-1.5 shrink-0">
                    <button
                      type="button"
                      onClick={async () => {
                        try {
                          await apiCall((api) =>
                            api.restoreClassCSnapshot(serverId, s.snapshot_id),
                          );
                          setMessage("Live data snapshot restored.");
                        } catch (e: unknown) {
                          setMessage(
                            e instanceof Error
                              ? e.message
                              : "Server must be stopped before restoring a live data snapshot",
                          );
                        }
                        await reloadVault();
                      }}
                      className="rounded border border-border-default bg-surface-card px-2 py-1 text-xs text-text-primary hover:bg-surface-hover cursor-pointer"
                    >
                      Restore
                    </button>
                    <button
                      type="button"
                      disabled={s.pinned}
                      title={
                        s.pinned
                          ? "Pinned snapshot cannot be deleted until pins are released"
                          : undefined
                      }
                      onClick={async () => {
                        try {
                          await apiCall((api) =>
                            api.deleteClassCSnapshot(serverId, s.snapshot_id),
                          );
                          setMessage(null);
                          await reloadVault();
                        } catch (e: unknown) {
                          setMessage(
                            e instanceof Error ? e.message : "Failed to delete snapshot",
                          );
                        }
                      }}
                      className="rounded border border-border-default bg-surface-card px-2 py-1 text-xs text-status-danger hover:bg-status-danger-bg disabled:opacity-40 cursor-pointer"
                    >
                      Delete
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}

        {tab === "dynamic" && (
          <div className="space-y-2">
            {dynamic.map((e) => (
              <div
                key={e.relpath}
                className="flex items-center justify-between gap-2 text-xs border border-border-subtle bg-surface-page rounded-lg p-2.5"
              >
                <div className="min-w-0">
                  <div className="font-mono text-text-primary truncate">{e.relpath}</div>
                  <div className="text-[11px] text-text-muted">
                    Promoted {formatDateTime(e.promoted_at)}
                    {e.main_commit_sha ? ` · ${e.main_commit_sha.slice(0, 8)}` : ""}
                  </div>
                </div>
                {canEdit && (
                  <button
                    type="button"
                    onClick={async () => {
                      try {
                        await apiCall((api) => api.resetDynamicClassC(serverId, e.relpath));
                        setMessage(null);
                        await reloadVault();
                      } catch (err: unknown) {
                        setMessage(err instanceof Error ? err.message : "Failed to reset file");
                      }
                    }}
                    className="rounded border border-border-default bg-surface-card px-2 py-1 text-xs text-text-primary hover:bg-surface-hover cursor-pointer shrink-0"
                  >
                    Track in Git (from main)
                  </button>
                )}
              </div>
            ))}
          </div>
        )}

        {tab === "secrets" && (
          <div className="space-y-2">
            {secrets.map((s) => (
              <div
                key={s.key_name}
                className="flex items-center justify-between gap-2 text-xs border border-border-subtle bg-surface-page rounded-lg p-2.5"
              >
                <div className="min-w-0">
                  <div className="font-semibold text-text-primary truncate">
                    {s.key_name}{" "}
                    <code className="font-mono font-normal text-text-secondary">
                      {s.placeholder}
                    </code>
                  </div>
                  <div className="text-[11px] text-text-muted">
                    Key v{s.kek_version} · Updated {formatDateTime(s.updated_at)}
                  </div>
                </div>
                {canEdit && (
                  <button
                    type="button"
                    onClick={async () => {
                      try {
                        await apiCall((api) => api.deleteSecret(serverId, s.key_name));
                        setMessage(null);
                        await reloadVault();
                      } catch (err: unknown) {
                        setMessage(
                          err instanceof Error ? err.message : "Failed to delete secret",
                        );
                      }
                    }}
                    className="rounded border border-border-default bg-surface-card px-2 py-1 text-xs text-status-danger hover:bg-status-danger-bg cursor-pointer shrink-0"
                  >
                    Delete
                  </button>
                )}
              </div>
            ))}
            {canEdit && (
              <div className="space-y-2 border-t border-border-subtle pt-3">
                <input
                  value={branch}
                  onChange={(e) => setBranch(e.target.value)}
                  placeholder="Branch"
                  className="w-full rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary placeholder:text-text-muted focus:outline-hidden focus:border-accent-primary"
                />
                <input
                  value={path}
                  onChange={(e) => setPath(e.target.value)}
                  placeholder="Config File Path"
                  className="w-full rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary placeholder:text-text-muted focus:outline-hidden focus:border-accent-primary"
                />
                <input
                  value={keyName}
                  onChange={(e) => setKeyName(e.target.value)}
                  placeholder="Secret Key Name"
                  className="w-full rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary placeholder:text-text-muted focus:outline-hidden focus:border-accent-primary"
                />
                <input
                  type="password"
                  autoComplete="off"
                  value={secretValue}
                  onChange={(e) => setSecretValue(e.target.value)}
                  placeholder="Secret Plaintext Value"
                  className="w-full rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary placeholder:text-text-muted focus:outline-hidden focus:border-accent-primary"
                />
                <button
                  type="button"
                  onClick={async () => {
                    const value = secretValue;
                    setSecretValue("");
                    try {
                      await apiCall((api) =>
                        api.extractSecret(serverId, {
                          branch,
                          path,
                          key_name: keyName,
                          secret_value: value,
                        }),
                      );
                      setMessage(null);
                      await reloadVault();
                    } catch (e: unknown) {
                      setMessage(e instanceof Error ? e.message : "Extract failed");
                    }
                  }}
                  className="rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer"
                >
                  Extract Secret
                </button>
              </div>
            )}
          </div>
        )}
        {message && <div className="text-xs text-text-secondary">{message}</div>}
      </div>
    </Modal>
  );
}

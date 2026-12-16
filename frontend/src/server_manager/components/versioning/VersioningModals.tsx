import { useState, useEffect, useMemo } from "react";
import { Modal } from "@/components/ui/Modal";
import { Icon } from "@/components/ui/Icon";
import { createAuthenticatedApi } from "@/services/api";
import { EditPreviewReview, useEditPreview } from "./EditPreviewReview";
import type { EditSelection } from "@/server_manager/types/editPreview";
import {
  formatServerTypeLabel,
  validateBranchName,
} from "@/server_manager/utils/versioningFormat";
import type {
  DiffResponse,
  EnvironmentSummary,
  MergeCommitsResponse,
  ServerBranch,
  ServerCommit,
} from "@/server_manager/types";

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
      title="Commit unsaved changes"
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
                ? "Force commit changes"
                : "Commit changes"}
          </button>
        </div>
      }
    >
      <div className="space-y-4">
        {isBranchProtected && isDirectCommitBlocked && (
          <div role="status" className="notice-warning flex items-start gap-2">
            <Icon name="alert" size={14} className="mt-0.5 shrink-0" />
            <span>
              Direct commits to{" "}
              <code className="font-mono font-semibold">{selectedBranch}</code> are blocked by
              its protection policy. Commit on a working branch and merge instead.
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
          <div role="status" className="notice-warning space-y-2">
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
  conflictMode?: boolean;
  operationError?: string;
  trackingOperation?: boolean;
  onRestoreConfirm?: (
    targetCommitSha: string,
    options: { restart: boolean; start: boolean },
  ) => Promise<void> | void;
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
  conflictMode = false,
  operationError,
  trackingOperation = false,
  onRestoreConfirm,
  onConfirm,
  onClose,
}: DeployLiveModalProps) {
  const isRestore = Boolean(targetCommit) && !conflictMode;
  const cleanRestore = isRestore && Boolean(onRestoreConfirm);
  const showPreview = conflictMode || !cleanRestore;
  const review = useEditPreview(serverId, "deploy", isOpen && showPreview, targetCommit?.id);
  const [runHealthGate, setRunHealthGate] = useState(initialBootCheck);
  const [restartChecked, setRestartChecked] = useState(
    () => !isRestore && serverRunning,
  );
  const [startChecked, setStartChecked] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const openKey = `${serverId}:${isOpen ? "open" : "closed"}:${conflictMode ? "conflict" : targetCommit?.id ?? "main"}`;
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
  const confirmDisabled = cleanRestore
    ? isPending
    : isPending || !review.selection || !review.preview?.saved_sha;

  const handleConfirm = async () => {
    setError(null);
    if (cleanRestore && targetCommit) {
      try {
        await onRestoreConfirm?.(targetCommit.id, {
          restart: serverRunning ? restartChecked : false,
          start: !serverRunning ? startChecked : false,
        });
      } catch (err: unknown) {
        setError(err instanceof Error ? err.message : "Restore failed.");
      }
      return;
    }
    if (!review.selection || !review.preview?.saved_sha) return;
    let applyToLive = true;
    let startAfterApply = false;
    if (conflictMode) {
      startAfterApply = serverRunning || runHealthGate;
    } else if (serverRunning) {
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

  const confirmLabel = conflictMode
    ? serverRunning
      ? "Apply changes and restart server"
      : runHealthGate ? "Apply changes and start server" : "Apply changes"
    : isRestore
      ? "Restore"
      : "Sync";
  const submitting = isPending && !trackingOperation;
  const pendingLabel = conflictMode
    ? "Resolving..."
    : isRestore
      ? "Restoring..."
      : "Syncing...";

  return (
    <Modal
      open={isOpen}
      onClose={onClose}
      disableClose={submitting}
      title={
        conflictMode
          ? "Resolve conflicts"
          : isRestore
            ? "Restore Snapshot to Live Server"
            : "Sync main to Live Server"
      }
      description={
        conflictMode
          ? "Some live files differ from main. Choose which version to keep for each file."
          : displaySha
            ? `Target snapshot: ${displaySha.slice(0, 8)}${targetCommit?.message ? ` — ${targetCommit.message}` : ""}`
            : "Exports main branch files safely onto your live server."
      }
      size={conflictMode ? "xl" : "lg"}
      ariaBusy={isPending}
      footer={
        <div className="space-y-2">
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              disabled={submitting}
              className="rounded-lg border border-border-default bg-surface-page px-3.5 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer disabled:opacity-50"
            >
              {trackingOperation ? "Continue in background" : "Cancel"}
            </button>
            <button
              type="button"
              onClick={handleConfirm}
              disabled={confirmDisabled}
              className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer disabled:opacity-50 shadow-xs"
            >
              <Icon name={isRestore || conflictMode ? "restart" : "upload"} size={13} />
              {isPending ? pendingLabel : confirmLabel}
            </button>
          </div>
        </div>
      }
    >
      <div className="space-y-4">
        {(error || operationError) && (
          <div role="alert" className="notice-danger flex flex-wrap items-center justify-between gap-2">
            {error || operationError}
            {showPreview && !isPending && (
              <button type="button" className="text-text-accent underline" onClick={review.reload}>Reload preview</button>
            )}
          </div>
        )}
        {!conflictMode && (
          <p className="text-xs text-text-secondary">
            {isRestore
              ? "Restores the selected snapshot to main. Worlds and player data are preserved."
              : "Syncs merged changes from main to the live server with automatic backup protection. Worlds and player data are preserved."}
          </p>
        )}

        {!conflictMode &&
          (serverRunning ? (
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
        ))}

        {showPreview && (
          <EditPreviewReview review={review} disabled={isPending} isRestore={isRestore} />
        )}
        {!cleanRestore && (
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
          <span className="text-xs font-medium text-text-primary">
            {conflictMode ? (serverRunning ? "Verify startup after restarting" : "Start the server and verify startup") : "Boot check"}
            <span className="mt-0.5 block font-normal text-text-secondary">Boot check starts the server and restores the previous files if startup fails.</span>
          </span>
        </label>
        )}
      </div>
    </Modal>
  );
}

type SetupChoice = "source" | "target";
type SetupComparison = {
  source: EnvironmentSummary;
  target: EnvironmentSummary;
  online_mode_warning?: boolean;
};
type SyncState = NonNullable<MergeCommitsResponse["live_sync"]> | null;

function SetupPicker({ setup, choice, onChoose, disabled }: {
  setup: SetupComparison;
  choice: SetupChoice | null;
  onChoose: (side: SetupChoice) => void;
  disabled: boolean;
}) {
  return (
    <fieldset disabled={disabled} className="min-w-0 space-y-3 text-sm text-text-primary">
      <legend className="font-semibold">Which server setup should {setup.target.branch} use?</legend>
      <p className="text-text-secondary">These branches use different Minecraft versions or loaders. Choose one complete setup.</p>
      <div className="grid gap-3 sm:grid-cols-2">
        {(["source", "target"] as const).map((side) => {
          const summary = setup[side];
          const source = side === "source";
          const label = (source ? "Use " : "Keep ") + summary.branch;
          return (
            <label key={side} className={`flex cursor-pointer items-start gap-3 rounded-lg border p-3 break-words focus-within:ring-2 focus-within:ring-accent-primary ${choice === side ? "border-accent-primary bg-surface-card" : "border-border-default bg-surface-page"}`}>
              <input type="radio" name="server-setup" aria-label={label} checked={choice === side}
                onChange={() => onChoose(side)} className="mt-1 shrink-0 accent-accent-primary" />
              <span className="min-w-0 space-y-1 block">
                <strong className="block">{label}</strong>
                <span className="block font-medium">{formatServerTypeLabel(summary.loader)} {summary.minecraft_version} · build {summary.loader_version}</span>
                <span className="block">{summary.plugins_count} plugins/mods</span>
                {!!summary.added_plugins_sample?.length && (
                  <span className="block text-xs text-text-secondary">Includes {summary.added_plugins_sample.join(", ")}</span>
                )}
                <span className="block text-xs text-text-secondary">
                  {source ? `Use all settings, plugins/mods, and configs from ${summary.branch}.`
                    : `Keep ${summary.branch}'s current Minecraft version, plugins/mods, and settings.`}
                </span>
              </span>
            </label>
          );
        })}
      </div>
      <p className="text-xs text-text-secondary">Your worlds and player data will be kept. A backup will be created before applying changes.</p>
      {choice === "source" && setup.online_mode_warning && (
        <p role="alert" className="notice-warning">Review: {setup.source.branch} turns off Minecraft account verification (online-mode=false).</p>
      )}
    </fieldset>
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
  onRestartMain?: () => void;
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
  onApplyAndRestart,
  onRestartMain,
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
  const [liveSync, setLiveSync] = useState<SyncState>(null);
  const [setup, setSetup] = useState<SetupComparison | null>(null);
  const [choice, setChoice] = useState<SetupChoice | null>(null);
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
    liveSync: SyncState;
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
      setSetup(null);
      setChoice(null);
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
          setChoice(null);
          setSetup(res?.requires_environment_choice && res.source_summary && res.target_summary
            ? { source: res.source_summary, target: res.target_summary, online_mode_warning: res.online_mode_disabled_warning }
            : null);
          setPreviewError(null);
        }
      })
      .catch(() => {
        if (alive) {
          setRawPreviewDiff(null);
          setSetup(null);
          setChoice(null);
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

  const isUpToDate = Boolean(!setup && previewDiff && !previewLoading && !hasAnyChanges);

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
    (!setup || choice !== null) &&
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
    if (pending || (setup && !choice)) return;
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
        ...(setup && choice ? {
          environment_choice: choice,
          expected_target_sha: setup.target.sha,
          expected_source_sha: setup.source.sha,
        } : {}),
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
        res?.live_sync === "applied" || res?.live_sync === "pending" || res?.live_sync === "syncing"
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
      let deleted = false;
      const waiting = targetBranch === "main" && nextLiveSync !== "applied";
      if (waiting && deleteAfterMerge && sourceBranch !== "main") {
        setBranchDeleteNotice(`${sourceBranch} was kept until changes finish applying safely.`);
      }
      if (
        deleteAfterMerge && !waiting &&
        sourceBranch &&
        sourceBranch !== "main" &&
        typeof api.deleteServerBranch === "function"
      ) {
        try {
          await api.deleteServerBranch(serverId, sourceBranch);
          deleted = true;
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
        deleted,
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
      if (errObj?.code === "BRANCH_MOVED") {
        setChoice(null);
        setPreviewNonce((n) => n + 1);
        setError("A branch changed. Review the latest setup and choose again.");
        return;
      }
      if (errObj?.code === "ENVIRONMENT_CHOICE_REQUIRED" && detail && typeof detail === "object"
        && "source" in detail && "target" in detail) {
        setSetup(detail as SetupComparison);
        setChoice(null);
        return;
      }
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
            {completedTargetBranch === "main" &&
            completedLiveSync !== "applied" &&
            completedLiveSync !== "syncing" &&
            serverRunning ? (
              <>
                <button
                  type="button"
                  onClick={onClose}
                  className="rounded-lg border border-border-default bg-surface-page px-3.5 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer"
                >
                  Later
                </button>
                {(onRestartMain || onApplyAndRestart) && (
                  <button
                    type="button"
                    onClick={() => {
                      onClose();
                      (onRestartMain ?? onApplyAndRestart)?.();
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer shadow-xs"
                  >
                    <Icon name="restart" size={13} />
                    Restart
                  </button>
                )}
              </>
            ) : (
              <button
                type="button"
                onClick={onClose}
                className="rounded-lg border border-border-default bg-surface-page px-3.5 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover cursor-pointer"
              >
                Done
              </button>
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
              {pending ? "Merging..." : !setup ? "Merge Branch" : choice === "target"
                ? `Keep ${targetBranch} setup` : `Apply ${sourceBranch} to ${targetBranch}`}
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
            {completedLiveSync === "syncing" && (
              <p role="status">Applying changes to your server. Check progress in the Operation Inbox.</p>
            )}
            {completedTargetBranch === "main" && completedLiveSync === "applied" && (
              <p className="text-text-secondary">
                These changes are now live on your server. The next time you press Start, the
                merged plugins, mods and settings will be used — no extra steps needed.
              </p>
            )}
            {completedTargetBranch === "main" && completedLiveSync === "pending" && serverRunning && (
              <p className="text-text-secondary">
                Changes merged to main. Restart to sync them now.
              </p>
            )}
            {completedTargetBranch === "main" && completedLiveSync === "pending" && !serverRunning && (
              <p className="text-text-secondary">
                Your changes are merged into <code className="font-mono">main</code>. They sync on
                Start.
              </p>
            )}
            {completedTargetBranch === "main" && completedLiveSync === null && (
              <p className="text-text-secondary">
                Your changes are now committed on <code className="font-mono">main</code>. Restart
                to sync them to the live server.
              </p>
            )}
          </div>

          {completedLiveSyncReason && completedLiveSync === "pending" && (
            <p role="status" className="notice-warning">
              {completedLiveSyncReason}
            </p>
          )}

          {branchDeleteNotice && (
            <div
              role="status"
              className="notice-warning"
            >
              {branchDeleteNotice}
            </div>
          )}

          {warnings.length > 0 && (
            <div role="status" className="notice-warning space-y-1">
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
                  setSetup(null);
                  setChoice(null);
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
                  setSetup(null);
                  setChoice(null);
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

          {setup && !previewLoading && !previewError && (
            <SetupPicker setup={setup} choice={choice} onChoose={setChoice} disabled={pending} />
          )}
          {(!setup || previewLoading || previewError) && sourceBranch && targetBranch && sourceBranch !== targetBranch && (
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
                    The live main server is still on {liveMainLabel} — Restart
                    to sync {sourceVersionLabel}.
                  </p>
                </div>
              ) : (
                <p>
                  This branch has no unmerged changes relative to {targetBranch}.
                </p>
              )}
              <div className="flex flex-wrap items-center gap-2 shrink-0">
                {liveMainBehindSource && serverRunning && (onRestartMain || onApplyAndRestart) && (
                  <button
                    type="button"
                    disabled={pending}
                    onClick={() => {
                      onClose();
                      (onRestartMain ?? onApplyAndRestart)?.();
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 cursor-pointer shrink-0"
                  >
                    <Icon name="restart" size={12} />
                    Restart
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
              className="notice-warning"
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
              Optional description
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
            <div role="status" className="notice-warning space-y-2">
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
              className="notice-danger space-y-2"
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
                        <span className="block text-[10px] uppercase">Previous shared version</span>
                        {c.base ?? "—"}
                      </div>
                      <div className="rounded bg-surface-page p-1.5 text-text-primary">
                        <span className="block text-[10px] uppercase text-text-muted">
                          Current {targetBranch}
                        </span>
                        {c.ours ?? "—"}
                      </div>
                      <div className="rounded bg-surface-page p-1.5 text-accent-primary">
                        <span className="block text-[10px] uppercase text-text-muted">
                          From {sourceBranch}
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
              className="notice-danger space-y-2"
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
              className="notice-warning space-y-2.5"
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
                    Production branch <code className="font-mono">main</code> has unsaved
                    changes that must be resolved before merging. Automatic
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
                      role="alert"
                      className="notice-danger space-y-2"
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
              className="notice-danger"
            >
              {error}
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}

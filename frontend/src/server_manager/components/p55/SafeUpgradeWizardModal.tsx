import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Banner } from "@/components/ui/Banner";
import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import { Modal } from "@/components/ui/Modal";
import { WindowsDeferredLockedNotice } from "@/components/ui/WindowsDeferredHint";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import {
  HealthGateChecklist,
  OperationStepper,
} from "@/operations/components/OperationStepper";
import { useOperationPoller } from "@/operations/hooks/useOperationPoller";
import { isOperationTerminalStatus } from "@/operations/types";
import type {
  OperationDetail,
  OperationHealthCheckItem,
  OperationStep,
} from "@/operations/types";
import { useOperationStore } from "@/operations/stores/operationStore";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { createAuthenticatedApi, ApiError } from "@/services/api";
import { invalidateServerMutationQueries, queryKeys } from "@/services/queryClient";
import {
  isUpgradeOutcomeDismissed,
  readDismissedUpgradeOutcomeIds,
  writeDismissedUpgradeOutcomeId,
} from "./upgradeDismissal";
import type {
  CompatibilityMatrixPayload,
  ManualDownloadBlockerItem,
  MatrixEntryItem,
  P55LoaderId,
  PrepareUpgradeTestResponse,
  ServerMode,
  ServerUpgradeResponse,
  UpgradeMergeConflictItem,
} from "@/server_manager/types";
import { AdvancedOptionsDisclosure } from "./AdvancedOptionsDisclosure";
import {
  LifecycleWizardModal,
  type WizardStepDefinition,
} from "./LifecycleWizardModal";
import {
  ManualBlockerUploadList,
  getManualBlockerKey,
} from "./ManualBlockerUploadList";
import { TargetContextBanner } from "./TargetContextBanner";

export interface SafeUpgradeWizardModalProps {
  serverId: string;
  serverName?: string;
  isOpen: boolean;
  onClose: () => void;
  serverMode?: ServerMode;
  serverType?: string | null;
  currentMc?: string | null;
  stagedPackId?: string | null;
  onApplied?: (upgrade: ServerUpgradeResponse) => void;
}

type MatrixFilter = "all" | "blockers" | "updates" | "custom";

const UPGRADE_WIZARD_STEPS: WizardStepDefinition[] = [
  { step: 1, label: "Target" },
  { step: 2, label: "Compatibility" },
  { step: 3, label: "Apply" },
  { step: 4, label: "Complete" },
];

const LOADERS: P55LoaderId[] = [
  "fabric",
  "quilt",
  "forge",
  "neoforge",
  "paper",
  "purpur",
];
const SUPPORTED_LOADER_SET = new Set<string>(LOADERS);
const TERMINAL_UPGRADE_STATUSES = new Set([
  "confirmed",
  "rolled_back",
  "failed",
  "cancelled",
]);

function buildDefaultStep(stepId: string, sequence: number): OperationStep {
  return {
    id: `seed-${stepId}`,
    step_id: stepId,
    sequence,
    status: "PENDING",
    progress: 0,
    elapsed_ms: 0,
    message_key: null,
    safe_to_retry: true,
    context: {},
    started_at: null,
    completed_at: null,
  };
}

const DEFAULT_UPGRADE_STEPS: OperationStep[] = [
  buildDefaultStep("PREPARE_AND_DOWNLOAD", 0),
  buildDefaultStep("BACKUP_AND_MERGE", 1),
  buildDefaultStep("STAGE_FILES", 2),
  buildDefaultStep("SWAP_LIVE_TREE", 3),
  buildDefaultStep("HEALTH_GATE", 4),
  buildDefaultStep("FINALIZE", 5),
];

const DEFAULT_PREPARE_TEST_STEPS: OperationStep[] = [
  buildDefaultStep("PREPARE_AND_DOWNLOAD", 0),
  buildDefaultStep("STAGE_FILES", 1),
  buildDefaultStep("START_TEST", 2),
];

function readSavedUpgradeStep(upgradeId: string): 1 | 2 | 3 | null {
  try {
    const raw = window.sessionStorage.getItem(`onx.upgradeStep.${upgradeId}`);
    if (raw === "2") return 2;
    if (raw === "3") return 3;
    return null;
  } catch {
    return null;
  }
}

function writeSavedUpgradeStep(upgradeId: string, step: 1 | 2 | 3): void {
  try {
    window.sessionStorage.setItem(`onx.upgradeStep.${upgradeId}`, String(step));
  } catch {
    // Ignore storage unavailability in test/privacy contexts
  }
}

const LOADER_DISPLAY_NAMES: Record<P55LoaderId, string> = {
  fabric: "Fabric",
  quilt: "Quilt",
  forge: "Forge",
  neoforge: "NeoForge",
  paper: "Paper",
  purpur: "Purpur",
};

function formatLoaderName(loader: string | null | undefined): string {
  const norm = (loader ?? "").trim().toLowerCase();
  if (norm in LOADER_DISPLAY_NAMES) {
    return LOADER_DISPLAY_NAMES[norm as P55LoaderId];
  }
  if (norm === "vanilla") return "Vanilla";
  return norm ? norm.charAt(0).toUpperCase() + norm.slice(1) : "Unknown";
}

function resolveInitialLoader(serverType: string | null | undefined): {
  loader: P55LoaderId;
  isUnsupportedSource: boolean;
} {
  const norm = (serverType ?? "").trim().toLowerCase();
  if (SUPPORTED_LOADER_SET.has(norm)) {
    return { loader: norm as P55LoaderId, isUnsupportedSource: false };
  }
  if (norm === "spigot" || norm === "bukkit" || norm === "folia") {
    return { loader: "paper", isUnsupportedSource: false };
  }
  return { loader: "paper", isUnsupportedSource: Boolean(norm) };
}

function defaultLoaderVersionFor(_loader: P55LoaderId): string {
  return "latest";
}

function loaderVersionPlaceholder(loader: P55LoaderId): string {
  switch (loader) {
    case "fabric":
    case "quilt":
      return "Latest (recommended) or e.g. 0.16.10";
    case "paper":
    case "purpur":
      return "Latest (recommended) or build #";
    case "forge":
      return "Latest (recommended) or e.g. 47.3.0";
    case "neoforge":
      return "Latest (recommended) or e.g. 21.1.72";
  }
}

function isConcurrencyConflictError(
  message: string,
  code?: string | null,
): boolean {
  const lower = `${code ?? ""} ${message}`.toLowerCase();
  return (
    lower.includes("mutating operation") ||
    lower.includes("is already active") ||
    lower.includes("operation_concurrency_conflict")
  );
}

function extractOperationIdFromError(error: ApiError | null): string | null {
  if (
    !error?.detail ||
    typeof error.detail !== "object" ||
    Array.isArray(error.detail)
  ) {
    return null;
  }
  const candidate = (error.detail as Record<string, unknown>).operation_id;
  return typeof candidate === "string" && candidate.trim().length > 0
    ? candidate.trim()
    : null;
}

function isAwaitingConfirmationError(message: string): boolean {
  const lower = message.toLowerCase();
  return (
    lower.includes("awaiting confirmation") ||
    lower.includes("previous update snapshot") ||
    lower.includes("previous tree retained") ||
    lower.includes("until confirmation")
  );
}

function buildUpgradeRecoveryHint(
  message: string,
  code?: string | null,
): string {
  const lower = `${code ?? ""} ${message}`.toLowerCase();
  if (isConcurrencyConflictError(message, code)) {
    return "A version change is already running in the background for this server.";
  }
  if (isAwaitingConfirmationError(message) || lower.includes("until_confirm")) {
    return "Confirm or roll back the previous version change before starting a new one.";
  }
  if (lower.includes("no changes to commit")) {
    return "This branch already matches the target version. Retry or start a fresh plan.";
  }
  if (
    lower.includes("port") ||
    lower.includes("concurrent") ||
    lower.includes("docker") ||
    lower.includes("container")
  ) {
    return "Check running test containers or host ports, or discard the test and retry.";
  }
  if (
    lower.includes("404") ||
    lower.includes("not found") ||
    lower.includes("download") ||
    lower.includes("allowlist")
  ) {
    return "Verify the target Minecraft and loader version exist upstream, or pick another version.";
  }
  if (lower.includes("conflict") || lower.includes("needs_resolution")) {
    return "Choose Keep Current or Use Incoming for each conflicting file above.";
  }
  return "Review the error above, then retry or start a fresh plan.";
}

function parseNumericMcTuple(raw: string | null | undefined): number[] | null {
  const cleaned = (raw ?? "").trim().split("-")[0] ?? "";
  if (!cleaned) return null;
  const parts = cleaned.split(".");
  if (parts.length < 2 || parts.length > 3) return null;
  const nums: number[] = [];
  for (const part of parts) {
    if (!/^\d+$/.test(part)) return null;
    nums.push(Number.parseInt(part, 10));
  }
  while (nums.length < 3) nums.push(0);
  return nums;
}

function isMcDowngrade(
  currentMc: string | null | undefined,
  targetMc: string | null | undefined,
): boolean {
  const cur = parseNumericMcTuple(currentMc);
  const tgt = parseNumericMcTuple(targetMc);
  if (!cur || !tgt) return false;
  for (let i = 0; i < 3; i += 1) {
    if (tgt[i] < cur[i]) return true;
    if (tgt[i] > cur[i]) return false;
  }
  return false;
}

function isMcForwardUpgrade(
  currentMc: string | null | undefined,
  targetMc: string | null | undefined,
): boolean {
  const cur = parseNumericMcTuple(currentMc);
  const tgt = parseNumericMcTuple(targetMc);
  if (!cur || !tgt) return false;
  for (let i = 0; i < 3; i += 1) {
    if (tgt[i] > cur[i]) return true;
    if (tgt[i] < cur[i]) return false;
  }
  return false;
}

function resolveActionBadge(entry: MatrixEntryItem): {
  label: string;
  tone: string;
} {
  const labelKey = entry.action_label ?? "";

  if (
    entry.excluded_by_operator ||
    entry.status === "remove" ||
    labelKey === "excluded"
  ) {
    return {
      label: "Excluded",
      tone: "border-border-subtle bg-surface-muted text-text-muted",
    };
  }
  if (entry.kept_by_operator || labelKey === "kept_current") {
    return {
      label: "Kept Current",
      tone: "border-status-info-border bg-status-info-bg text-status-info",
    };
  }
  if (entry.status === "add") {
    return {
      label: "Add Dependency",
      tone: "border-status-success-border bg-status-success-bg text-status-success",
    };
  }
  if (entry.status === "carried" || labelKey === "will_upgrade") {
    return {
      label: "Will Update",
      tone: "border-status-success-border bg-status-success-bg text-status-success",
    };
  }
  if (entry.status === "unchanged" || labelKey === "compatible") {
    return {
      label: "Compatible",
      tone: "border-status-success-border bg-status-success-bg text-status-success",
    };
  }
  if (
    entry.status === "warning: unresolved_carried" ||
    labelKey === "unresolved_carried"
  ) {
    return {
      label: "Custom (Carried)",
      tone: "border-status-warning-border bg-status-warning-bg text-status-warning",
    };
  }
  if (entry.status === "warning") {
    return {
      label: "Notice",
      tone: "border-status-warning-border bg-status-warning-bg text-status-warning",
    };
  }
  if (
    entry.status === "blocker: manual_download_required" ||
    labelKey === "manual_upload"
  ) {
    return {
      label: "Manual Upload",
      tone: "border-status-danger-border bg-status-danger-bg text-status-danger",
    };
  }
  if (entry.status === "blocker: no_target_build") {
    return {
      label: "No Compatible Build",
      tone: "border-status-danger-border bg-status-danger-bg text-status-danger",
    };
  }
  if (
    entry.status === "blocker: missing_dependency" ||
    entry.status === "blocker: missing_transitive_dependency"
  ) {
    return {
      label: "Missing Dependency",
      tone: "border-status-danger-border bg-status-danger-bg text-status-danger",
    };
  }
  if (entry.status === "blocker: incompatible") {
    return {
      label: "Incompatible",
      tone: "border-status-danger-border bg-status-danger-bg text-status-danger",
    };
  }
  if (entry.status === "blocker: untrusted_host") {
    return {
      label: "Untrusted Host",
      tone: "border-status-danger-border bg-status-danger-bg text-status-danger",
    };
  }
  return {
    label: entry.is_blocker ? "Blocker" : entry.status,
    tone: entry.is_blocker
      ? "border-status-danger-border bg-status-danger-bg text-status-danger"
      : "border-border-default bg-surface-muted text-text-secondary",
  };
}

function isPhantomOptionalEntry(entry: MatrixEntryItem): boolean {
  if (entry.path.includes("#optional:")) return true;
  return Boolean(
    entry.status === "warning" &&
      !entry.is_blocker &&
      !entry.source_version_id &&
      !entry.target_version_id &&
      entry.detail &&
      /^Optional dependency .+ is not installed$/i.test(entry.detail.trim()),
  );
}

function filterPhantomOptionalEntries(
  entries: MatrixEntryItem[],
): MatrixEntryItem[] {
  return entries.filter((entry) => !isPhantomOptionalEntry(entry));
}

function hasVisibleBlockers(
  matrix: CompatibilityMatrixPayload | null | undefined,
): boolean {
  if (!matrix) return false;
  return filterPhantomOptionalEntries(matrix.entries ?? []).some(
    (entry) => entry.is_blocker,
  );
}

function isAddonEntryPath(path: string): boolean {
  return path.startsWith("mods/") || path.startsWith("plugins/");
}

function isIncompatibleAddonEntry(
  entry: MatrixEntryItem,
  knownIncompatible?: ReadonlySet<string>,
): boolean {
  if (!isAddonEntryPath(entry.path)) return false;
  if (entry.status === "blocker: no_target_build") return true;
  if (entry.has_compatible_build === false) return true;
  if (knownIncompatible?.has(entry.path)) return true;
  return false;
}

function collectIncompatiblePaths(entries: MatrixEntryItem[]): string[] {
  return entries
    .filter(
      (entry) =>
        isAddonEntryPath(entry.path) &&
        (entry.status === "blocker: no_target_build" ||
          entry.has_compatible_build === false),
    )
    .map((entry) => entry.path);
}

function applyDefaultIncompatibleExclusions(
  matrix: CompatibilityMatrixPayload | null | undefined,
  baseExcluded: string[],
  baseKept: string[],
): string[] {
  if (!matrix) return baseExcluded;
  const keptSet = new Set(baseKept);
  const nextExcluded = new Set(baseExcluded);
  for (const entry of filterPhantomOptionalEntries(matrix.entries ?? [])) {
    if (
      isAddonEntryPath(entry.path) &&
      entry.status === "blocker: no_target_build" &&
      !entry.kept_by_operator &&
      !entry.excluded_by_operator &&
      !keptSet.has(entry.path)
    ) {
      nextExcluded.add(entry.path);
    }
  }
  return Array.from(nextExcluded);
}

function isBlockerLocallyResolved(
  entry: MatrixEntryItem,
  excludedPaths: string[],
  keepPaths: string[],
): boolean {
  if (!entry.is_blocker) return true;
  if (entry.manual_blocker?.resolved) return true;
  if (excludedPaths.includes(entry.path)) return true;
  if (keepPaths.includes(entry.path) && !entry.manual_blocker) return true;
  return false;
}

function describeRemainingBlockers(
  matrix: CompatibilityMatrixPayload | null | undefined,
): string {
  const blockers = filterPhantomOptionalEntries(matrix?.entries ?? []).filter(
    (entry) => entry.is_blocker,
  );
  const depBlockers = blockers.filter(
    (entry) =>
      entry.status === "blocker: missing_dependency" ||
      entry.status === "blocker: missing_transitive_dependency",
  );
  if (depBlockers.length > 0) {
    const details = depBlockers
      .slice(0, 3)
      .map((entry) =>
        entry.detail ? `${entry.path} (${entry.detail})` : entry.path,
      )
      .join("; ");
    return `Required dependency blockers remain: ${details}. Keep the required dependency or exclude the dependent add-on.`;
  }
  if (blockers.length > 0) {
    const names = blockers
      .slice(0, 3)
      .map((entry) => entry.path)
      .join(", ");
    return `Compatibility blockers remain for ${names}. Resolve them before continuing.`;
  }
  return "Compatibility blockers remain. Resolve them before continuing.";
}

function recomputeMatrix(
  matrix: CompatibilityMatrixPayload,
  entries: MatrixEntryItem[],
): CompatibilityMatrixPayload {
  const filteredEntries = filterPhantomOptionalEntries(entries);
  const blockersCount = filteredEntries.filter((entry) => entry.is_blocker).length;
  const warningsCount = filteredEntries.filter(
    (entry) =>
      entry.status === "warning" ||
      entry.status === "warning: unresolved_carried",
  ).length;
  return {
    ...matrix,
    entries: filteredEntries,
    blockers_count: blockersCount,
    warnings_count: warningsCount,
    has_blockers: blockersCount > 0,
  };
}

function sameSortedList(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  const sa = [...a].sort();
  const sb = [...b].sort();
  return sa.every((v, i) => v === sb[i]);
}

const OPERATOR_DISCARD_RE =
  /operator\s+discarded|discarded\s+upgrade\s+plan|cancelled\s+by\s+operator|operator_discarded/i;

function isOperatorDiscardedOutcome(upgrade: {
  status?: string | null;
  error_message?: string | null;
  error_code?: string | null;
}): boolean {
  if (upgrade.status === "cancelled") {
    return true;
  }
  const code = (upgrade.error_code ?? "").trim().toUpperCase();
  if (code === "OPERATOR_DISCARDED" || code === "CANCELLED") {
    return true;
  }
  const reason = [upgrade.error_message, upgrade.error_code]
    .filter(Boolean)
    .join(" ");
  return OPERATOR_DISCARD_RE.test(reason);
}

const TERMINAL_OUTCOME_MAX_AGE_MS = 24 * 60 * 60 * 1000;

type TerminalOutcomeRecord = {
  updated_at?: string | null;
  completed_at?: string | null;
  created_at?: string | null;
  rolled_back_at?: string | null;
  confirmed_at?: string | null;
};

function parseTerminalOutcomeTimestamp(item: TerminalOutcomeRecord): number | null {
  const raw =
    item.updated_at ?? item.completed_at ?? item.rolled_back_at ?? item.created_at ?? null;
  if (!raw) return null;
  const timestamp = Date.parse(raw);
  return Number.isFinite(timestamp) ? timestamp : null;
}

function isTerminalOutcomeFresh(item: TerminalOutcomeRecord): boolean {
  const timestamp = parseTerminalOutcomeTimestamp(item);
  if (timestamp === null) {
    // Fail closed: an outcome without a usable timestamp never resumes.
    return false;
  }
  return Date.now() - timestamp <= TERMINAL_OUTCOME_MAX_AGE_MS;
}

interface NormalizedConflict {
  path: string;
  keyPath: string | null;
  reason: string | null;
  ours: unknown;
  theirs: unknown;
}

function normalizeMergeConflicts(
  raw: Array<UpgradeMergeConflictItem | string> | undefined,
): NormalizedConflict[] {
  if (!Array.isArray(raw) || raw.length === 0) return [];
  const byPath = new Map<string, NormalizedConflict>();
  for (const item of raw) {
    if (typeof item === "string") {
      const path = item.trim();
      if (path && !byPath.has(path)) {
        byPath.set(path, {
          path,
          keyPath: null,
          reason: null,
          ours: null,
          theirs: null,
        });
      }
    } else if (item && typeof item === "object" && typeof item.path === "string") {
      const path = item.path.trim();
      if (path && !byPath.has(path)) {
        byPath.set(path, {
          path,
          keyPath: item.key_path ?? null,
          reason: item.reason ?? null,
          ours: item.ours ?? null,
          theirs: item.theirs ?? null,
        });
      }
    }
  }
  return Array.from(byPath.values());
}

function serializeConflictChoice(
  conflict: NormalizedConflict,
  choice: "ours" | "theirs",
): string {
  const value = choice === "ours" ? conflict.ours : conflict.theirs;
  if (typeof value === "string" && value.length > 0) {
    return value;
  }
  if (value !== null && value !== undefined) {
    try {
      return JSON.stringify(value, null, 2);
    } catch {
      return String(value);
    }
  }
  return choice;
}

function formatSnippet(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "string") {
    return value.length > 160 ? `${value.slice(0, 160)}…` : value;
  }
  try {
    const str = JSON.stringify(value);
    return str.length > 160 ? `${str.slice(0, 160)}…` : str;
  } catch {
    return String(value);
  }
}

function SafeUpgradeWizardModalInner({
  serverId,
  serverName = serverId,
  onClose,
  serverMode = "simple",
  serverType,
  currentMc,
  stagedPackId,
  onApplied,
}: SafeUpgradeWizardModalProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const branchCtx = useServerBranchContext();
  const activeBranch = branchCtx?.gitBacked ? branchCtx.branch : "main";
  const isGitAdvanced =
    serverMode === "advanced" && Boolean(branchCtx?.gitBacked);

  const branchesQuery = useQuery({
    queryKey: queryKeys.versioning.branches(serverId),
    queryFn: async () => (await api.getServerBranches?.(serverId)) ?? [],
    enabled:
      serverMode === "advanced" &&
      typeof api.getServerBranches === "function" &&
      Boolean(serverId),
    staleTime: 10_000,
    retry: false,
  });
  const activeBranchInfo =
    (branchesQuery.data ?? []).find((b) => b.name === activeBranch) ?? null;
  const activeBranchOnline = Boolean(
    activeBranchInfo &&
      (activeBranchInfo.runtime_status === "running" ||
        activeBranchInfo.runtime_status === "starting" ||
        activeBranchInfo.worktree_locked),
  );
  const runningBranches = useMemo(
    () =>
      (branchesQuery.data ?? [])
        .filter(
          (b) =>
            b.name !== "main" &&
            (b.runtime_status === "running" || b.runtime_status === "starting"),
        )
        .map((b) => b.name),
    [branchesQuery.data],
  );
  const lockedOnlyBranches = useMemo(
    () =>
      (branchesQuery.data ?? [])
        .filter(
          (b) =>
            b.name !== "main" &&
            Boolean(b.worktree_locked) &&
            b.runtime_status !== "running" &&
            b.runtime_status !== "starting",
        )
        .map((b) => b.name),
    [branchesQuery.data],
  );
  const directApplyBlockedBranches = useMemo(
    () => [...runningBranches, ...lockedOnlyBranches],
    [runningBranches, lockedOnlyBranches],
  );

  const initialLoader = useMemo(
    () => resolveInitialLoader(serverType),
    [serverType],
  );

  const [step, setStep] = useState<1 | 2 | 3 | 4>(1);
  const [targetMc, setTargetMc] = useState(currentMc ?? "");
  const [targetLoaderId, setTargetLoaderId] = useState<P55LoaderId>(
    initialLoader.loader,
  );
  const [targetLoaderVersion, setTargetLoaderVersion] = useState(
    defaultLoaderVersionFor(initialLoader.loader),
  );
  const [versionTypes, setVersionTypes] = useState<Record<string, boolean>>({
    release: true,
    beta: false,
    alpha: false,
  });

  const upgradesQuery = useQuery({
    queryKey: queryKeys.p55.upgrades(serverId),
    queryFn: async () => api.listServerUpgrades?.(serverId) ?? null,
    enabled: typeof api.listServerUpgrades === "function" && Boolean(serverId),
    staleTime: 2_000,
    refetchInterval: (query) => {
      const current = query.state.data?.active_upgrade;
      return current &&
        current.kind !== "modpack_install" &&
        current.status === "applying"
        ? 1_500
        : false;
    },
    retry: false,
  });

  const availableVersionsQuery = useQuery({
    queryKey: queryKeys.software.versions(targetLoaderId),
    queryFn: () => api.listSoftwareVersions(targetLoaderId),
    enabled: typeof api.listSoftwareVersions === "function",
    staleTime: 60_000,
    retry: false,
  });
  const availableMcVersions = availableVersionsQuery.data ?? [];

  const exposureQuery = useQuery({
    queryKey: ["p55", "server-exposure", serverId],
    queryFn: async () => api.getServerExposure?.(serverId, "main") ?? null,
    enabled: typeof api.getServerExposure === "function" && Boolean(serverId),
    staleTime: 30_000,
    retry: false,
  });
  const exposureData = exposureQuery.data ?? null;
  const javaExposureTarget =
    exposureData?.targets?.find(
      (t) => t.service_type === "java" && Boolean(t.public_address),
    ) ??
    exposureData?.targets?.find((t) => Boolean(t.public_address)) ??
    null;
  const hasActiveExposure = Boolean(
    exposureData &&
      exposureData.desired_state === "ENABLED" &&
      javaExposureTarget?.public_address,
  );
  const exposureMethodLabel = exposureData?.method ?? "tunnel";
  const exposurePublicAddress = javaExposureTarget?.public_address ?? null;

  // Step 2 options (Advanced Options)
  const [verifyPublicNetworkOverride, setVerifyPublicNetworkOverride] = useState<
    boolean | null
  >(null);
  const effectiveVerifyPublicNetwork =
    verifyPublicNetworkOverride ?? hasActiveExposure;
  const [runHealthGate, setRunHealthGate] = useState(true);
  const [forceUpgradeWorld, setForceUpgradeWorld] = useState(false);
  const [timeoutSeconds, setTimeoutSeconds] = useState<number | null>(null);
  const [matrixFilter, setMatrixFilter] = useState<MatrixFilter>("all");

  const [startedFresh, setStartedFresh] = useState(false);
  const [hydratedRunId, setHydratedRunId] = useState<string | null>(null);
  const [upgrade, setUpgrade] = useState<ServerUpgradeResponse | null>(null);
  const [excludedPaths, setExcludedPaths] = useState<string[]>([]);
  const [keepPaths, setKeepPaths] = useState<string[]>([]);
  const [incompatiblePaths, setIncompatiblePaths] = useState<Set<string>>(
    () => new Set(),
  );
  const [mainApplyMode, setMainApplyMode] = useState<"direct" | "sandbox">(
    "direct",
  );
  const [planError, setPlanError] = useState<string | null>(null);
  const [isPlanning, setIsPlanning] = useState(false);

  // Interactive conflict picker selections: path -> "ours" | "theirs"
  const [conflictChoices, setConflictChoices] = useState<
    Record<string, "ours" | "theirs">
  >({});

  const [runtime, setRuntime] =
    useState<PrepareUpgradeTestResponse["runtime"]>(null);
  const [isPreparing, setIsPreparing] = useState(false);
  const [prepareError, setPrepareError] = useState<string | null>(null);
  const [isDiscarding, setIsDiscarding] = useState(false);

  const [isApplying, setIsApplying] = useState(false);
  const [isCancellingOp, setIsCancellingOp] = useState(false);
  const [isConfirming, setIsConfirming] = useState(false);
  const [isRollingBack, setIsRollingBack] = useState(false);
  const [confirmRollbackArm, setConfirmRollbackArm] = useState(false);
  const [rollbackWasManual, setRollbackWasManual] = useState(false);
  const [activeOperationId, setActiveOperationId] = useState<string | null>(
    null,
  );
  const [applyResult, setApplyResult] = useState<ServerUpgradeResponse | null>(
    null,
  );
  const [applyError, setApplyError] = useState<ApiError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [showActivityLogs, setShowActivityLogs] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [isRestartingAfterDone, setIsRestartingAfterDone] = useState(false);
  const [dismissedOutcomeKeys, setDismissedOutcomeKeys] = useState<Set<string>>(
    () => readDismissedUpgradeOutcomeIds(),
  );

  const setOperation = useOperationStore((s) => s.setOperation);

  const upgradeTargetsMain = upgrade
    ? upgrade.targets_main !== false
    : activeBranch === "main";
  const upgradeInPlace = upgrade
    ? Boolean(upgrade.in_place)
    : activeBranch !== "main" && !activeBranchOnline;
  const upgradeSourceBranch = upgrade?.source_branch ?? activeBranch;

  // Filter out modpack_install rows when scanning active upgrades
  const rawActiveRun = upgradesQuery.data?.active_upgrade ?? null;
  const activeRun =
    rawActiveRun && rawActiveRun.kind !== "modpack_install"
      ? rawActiveRun
      : null;

  const activeRunMatchesBranch =
    !activeRun ||
    activeRun.status === "active_pinned" ||
    !branchCtx?.gitBacked ||
    (activeRun.source_branch ?? "main") === activeBranch ||
    activeRun.upgrade_branch === activeBranch;

  // Hydrate an active non-terminal run via useEffect (zero render-time setState!)
  useEffect(() => {
    if (
      startedFresh ||
      upgrade ||
      !activeRun ||
      !activeRunMatchesBranch ||
      TERMINAL_UPGRADE_STATUSES.has(activeRun.status) ||
      hydratedRunId === activeRun.id
    ) {
      return;
    }
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled) return;
      setHydratedRunId(activeRun.id);
      setUpgrade(activeRun);
      setTargetMc(activeRun.target_mc);
      if (SUPPORTED_LOADER_SET.has(activeRun.target_loader_id)) {
        setTargetLoaderId(activeRun.target_loader_id as P55LoaderId);
      }
      setTargetLoaderVersion(activeRun.target_loader_version);
      const hydratedEntries = filterPhantomOptionalEntries(
        activeRun.matrix?.entries ?? [],
      );
      const hydratedKept = activeRun.matrix?.kept_paths ?? [];
      const hydratedExcluded = applyDefaultIncompatibleExclusions(
        activeRun.matrix,
        activeRun.matrix?.excluded_paths ?? [],
        hydratedKept,
      );
      setIncompatiblePaths(new Set(collectIncompatiblePaths(hydratedEntries)));
      setExcludedPaths(hydratedExcluded);
      setKeepPaths(hydratedKept);
      if (activeRun.operation_id && activeRun.status === "applying") {
        setActiveOperationId(activeRun.operation_id);
      }
      const savedStep = readSavedUpgradeStep(activeRun.id);
      if (activeRun.status === "active_pinned") {
        setApplyResult(activeRun);
        setStep(4);
      } else if (
        activeRun.status === "staging" ||
        activeRun.status === "testing" ||
        activeRun.status === "needs_resolution" ||
        activeRun.status === "ready" ||
        activeRun.status === "applying" ||
        Boolean(activeRun.error_message) ||
        (savedStep === 3 && !hasVisibleBlockers(activeRun.matrix))
      ) {
        setStep(3);
      } else {
        setStep(2);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [activeRun, activeRunMatchesBranch, hydratedRunId, startedFresh, upgrade]);

  // Sync local state when a background apply finishes (via useEffect — zero render-time setState!)
  const matchedServerRun = upgrade
    ? (upgradesQuery.data?.items?.find(
        (item) => item.id === upgrade.id && item.kind !== "modpack_install",
      ) ?? (activeRun?.id === upgrade.id ? activeRun : null))
    : null;

  useEffect(() => {
    if (!upgrade || !matchedServerRun || matchedServerRun.id !== upgrade.id) {
      return;
    }
    if (
      upgrade.status === "applying" &&
      (matchedServerRun.status === "active_pinned" ||
        matchedServerRun.status === "rolled_back" ||
        matchedServerRun.status === "failed" ||
        matchedServerRun.status === "confirmed")
    ) {
      let cancelled = false;
      queueMicrotask(() => {
        if (cancelled) return;
        setUpgrade(matchedServerRun);
        setApplyResult(matchedServerRun);
        setIsRollingBack(false);
        setStep(4);
      });
      return () => {
        cancelled = true;
      };
    }
  }, [matchedServerRun, upgrade]);

  const storeActivePrepareTestOpId = useOperationStore((s) => {
    for (const op of Object.values(s.operations)) {
      if (
        op.target_type === "server" &&
        op.target_id === serverId &&
        op.type === "PREPARE_UPGRADE_TEST" &&
        !isOperationTerminalStatus(op.status)
      ) {
        return op.id;
      }
    }
    return null;
  });

  const trackedOpId =
    activeOperationId ??
    storeActivePrepareTestOpId ??
    (upgrade?.status === "applying" ? upgrade.operation_id : null) ??
    (activeRun?.status === "applying" ? activeRun.operation_id : null) ??
    null;

  const trackedOperation = useOperationStore((s) =>
    trackedOpId ? s.operations[trackedOpId] : undefined,
  );
  const trackedOperationLogs = useOperationStore((s) =>
    trackedOpId ? s.logs[trackedOpId] : undefined,
  );

  const isTrackedOpTerminal = Boolean(
    trackedOperation && isOperationTerminalStatus(trackedOperation.status),
  );

  // Single reference-counted poller
  useOperationPoller(
    trackedOpId,
    Boolean(trackedOpId) && !isTrackedOpTerminal,
  );

  // Live 1s elapsed timer while operation is running
  const isOpRunning = Boolean(trackedOpId && !isTrackedOpTerminal);
  useEffect(() => {
    if (!isOpRunning) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [isOpRunning]);

  const autoNavigatedOpIdRef = useRef<string | null>(null);
  const handledTerminalOpRef = useRef<string | null>(null);

  useEffect(() => {
    const op = trackedOperation;
    if (!op) return;

    const hgStep = op.steps?.find((s) => s.step_id === "HEALTH_GATE");
    const stepBranch =
      typeof hgStep?.context?.branch === "string" &&
      hgStep.context.branch.trim()
        ? hgStep.context.branch.trim()
        : null;
    const metaBranch =
      typeof op.metadata?.branch === "string" && op.metadata.branch.trim()
        ? op.metadata.branch.trim()
        : null;
    const consoleBranch = upgradeTargetsMain
      ? "main"
      : stepBranch ||
        upgrade?.upgrade_branch ||
        metaBranch ||
        activeBranch ||
        "main";

    if (isOperationTerminalStatus(op.status)) {
      if (handledTerminalOpRef.current !== op.id) {
        handledTerminalOpRef.current = op.id;
        setIsCancellingOp(false);
        void invalidateServerMutationQueries(
          queryClient,
          serverId,
          consoleBranch,
        );
        if (op.type === "PREPARE_UPGRADE_TEST" && op.status === "CANCELLED") {
          queueMicrotask(() => setActiveOperationId(null));
        }
        if (upgrade && typeof api.getServerUpgrade === "function") {
          void Promise.resolve(api.getServerUpgrade(serverId, upgrade.id))
            .then((fresh) => {
              if (!fresh) return;
              setUpgrade(fresh);
              if (
                op.type === "PREPARE_UPGRADE_TEST" &&
                op.status === "COMPLETED" &&
                fresh.upgrade_branch
              ) {
                void invalidateServerMutationQueries(
                  queryClient,
                  serverId,
                  fresh.upgrade_branch,
                );
                branchCtx?.setBranch(fresh.upgrade_branch);
                onClose();
                navigate(
                  `/servers/${serverId}/console?branch=${encodeURIComponent(fresh.upgrade_branch)}`,
                );
                return;
              }
              if (
                op.type === "PREPARE_UPGRADE_TEST" &&
                (op.status === "FAILED" || op.status === "TIMED_OUT")
              ) {
                setPrepareError(
                  fresh.error_message ||
                    op.error_message ||
                    "Preparing the test branch failed.",
                );
                return;
              }
              if (
                fresh.status === "active_pinned" ||
                fresh.status === "confirmed" ||
                fresh.status === "rolled_back" ||
                fresh.status === "failed"
              ) {
                setApplyResult(fresh);
                setIsRollingBack(false);
                setStep(4);
              }
            })
            .catch(() => {
              // Refetch via invalidation will reconcile
            });
        }
      }
      return;
    }

    const healthGateActive =
      op.current_step_id === "HEALTH_GATE" ||
      Boolean(
        hgStep &&
          (hgStep.status === "IN_PROGRESS" ||
            (hgStep.status as string) === "RUNNING"),
      );

    const healthGateSkipped =
      op.metadata?.run_health_gate === false || !runHealthGate;
    if (
      healthGateActive &&
      !healthGateSkipped &&
      autoNavigatedOpIdRef.current !== op.id
    ) {
      autoNavigatedOpIdRef.current = op.id;
      void invalidateServerMutationQueries(
        queryClient,
        serverId,
        consoleBranch,
      );
      if (serverMode === "advanced" && branchCtx?.gitBacked) {
        if (branchCtx.branch !== consoleBranch) {
          branchCtx.setBranch(consoleBranch);
        }
      }
      onClose();
      navigate(
        upgradeTargetsMain
          ? `/servers/${serverId}/console`
          : `/servers/${serverId}/console?branch=${encodeURIComponent(consoleBranch)}`,
      );
    }
  }, [
    trackedOperation,
    queryClient,
    serverId,
    serverMode,
    branchCtx,
    activeBranch,
    upgrade,
    upgradeTargetsMain,
    runHealthGate,
    api,
    onClose,
    navigate,
  ]);

  const selectedVersionTypes = (["release", "beta", "alpha"] as const).filter(
    (item) => versionTypes[item],
  );
  const effectiveVersionTypes: Array<"release" | "beta" | "alpha"> =
    selectedVersionTypes.length > 0 ? selectedVersionTypes : ["release"];

  const matrix = upgrade?.matrix ?? null;
  const entries = useMemo(
    () => filterPhantomOptionalEntries(matrix?.entries ?? []),
    [matrix?.entries],
  );
  const hasBlockers = useMemo(() => hasVisibleBlockers(matrix), [matrix]);
  const hasUnresolvedBlockers = useMemo(
    () =>
      entries.some(
        (entry) => !isBlockerLocallyResolved(entry, excludedPaths, keepPaths),
      ),
    [entries, excludedPaths, keepPaths],
  );
  const needsResolution = upgrade?.status === "needs_resolution";
  const planMatchesTarget = upgrade?.target_mc === targetMc.trim() && upgrade.target_loader_id === targetLoaderId;
  const downgradeDetail = planMatchesTarget ? matrix?.downgrade_world_and_config_warning : null;
  const showDowngradeAdvisory = isMcDowngrade(planMatchesTarget ? upgrade.source_mc ?? currentMc : currentMc, targetMc) || Boolean(downgradeDetail);
  const isForwardMcUpgrade = isMcForwardUpgrade(
    upgrade?.source_mc ?? currentMc,
    upgrade?.target_mc ?? targetMc,
  );
  const showLoaderSwitchAdvisory =
    !initialLoader.isUnsupportedSource &&
    targetLoaderId !== initialLoader.loader;

  const mergeConflicts = useMemo(
    () =>
      normalizeMergeConflicts(
        upgrade?.merge_conflicts?.length
          ? upgrade.merge_conflicts
          : matrix?.merge_conflicts,
      ),
    [upgrade?.merge_conflicts, matrix?.merge_conflicts],
  );

  // Compute resolvedConflicts Record<string, string> from interactive picker choices
  const resolvedConflictsPayload = useMemo(() => {
    const out: Record<string, string> = {};
    for (const conflict of mergeConflicts) {
      const choice = conflictChoices[conflict.path];
      if (choice) {
        out[conflict.path] = serializeConflictChoice(conflict, choice);
      }
    }
    return out;
  }, [mergeConflicts, conflictChoices]);

  const allConflictsResolved =
    !needsResolution ||
    mergeConflicts.length === 0 ||
    mergeConflicts.every((c) => Boolean(conflictChoices[c.path]));

  const matrixSelectionDirty = Boolean(
    matrix &&
      (!sameSortedList(excludedPaths, matrix.excluded_paths ?? []) ||
        !sameSortedList(keepPaths, matrix.kept_paths ?? [])),
  );

  // Manual upload blockers extracted from matrix entries + upgrade.manual_blockers
  const matrixManualBlockers = useMemo(() => {
    const byKey = new Map<string, ManualDownloadBlockerItem>();
    for (const entry of entries) {
      if (entry.manual_blocker) {
        byKey.set(getManualBlockerKey(entry.manual_blocker), entry.manual_blocker);
      }
    }
    for (const b of upgrade?.manual_blockers ?? []) {
      const key = getManualBlockerKey(b);
      if (!byKey.has(key)) byKey.set(key, b);
    }
    return Array.from(byKey.values());
  }, [entries, upgrade?.manual_blockers]);

  // Sorted & filtered matrix entries (blockers hoisted to top automatically)
  const sortedEntries = useMemo(() => {
    const rank = (entry: MatrixEntryItem): number => {
      if (entry.is_blocker) return 0;
      if (
        entry.status === "warning" ||
        entry.status === "warning: unresolved_carried"
      ) {
        return 1;
      }
      if (entry.status === "carried" || entry.status === "add") return 2;
      if (entry.status === "unchanged") return 3;
      return 4;
    };
    return [...entries].sort((a, b) => rank(a) - rank(b));
  }, [entries]);

  const filteredEntries = useMemo(() => {
    if (matrixFilter === "all") return sortedEntries;
    if (matrixFilter === "blockers") {
      return sortedEntries.filter((e) => e.is_blocker);
    }
    if (matrixFilter === "updates") {
      return sortedEntries.filter(
        (e) => e.status === "carried" || e.status === "add",
      );
    }
    // "custom": unresolved/carried, kept, or excluded
    return sortedEntries.filter(
      (e) =>
        e.status === "warning: unresolved_carried" ||
        e.status === "warning" ||
        keepPaths.includes(e.path) ||
        excludedPaths.includes(e.path),
    );
  }, [sortedEntries, matrixFilter, keepPaths, excludedPaths]);

  const matrixCounts = useMemo(() => {
    let updates = 0;
    let compatible = 0;
    let blockers = 0;
    let custom = 0;
    for (const e of entries) {
      if (e.is_blocker) blockers += 1;
      else if (e.status === "carried" || e.status === "add") updates += 1;
      else if (e.status === "unchanged") compatible += 1;
      if (
        e.status === "warning: unresolved_carried" ||
        e.status === "warning" ||
        keepPaths.includes(e.path) ||
        excludedPaths.includes(e.path)
      ) {
        custom += 1;
      }
    }
    return { updates, compatible, blockers, custom };
  }, [entries, keepPaths, excludedPaths]);

  function invalidateUpgradeQueries() {
    void invalidateServerMutationQueries(queryClient, serverId, activeBranch);
  }

  function handleStartFresh(skipAbandon = false) {
    const previous = upgrade;
    if (previous) {
      try {
        window.sessionStorage.removeItem(`onx.upgradeStep.${previous.id}`);
      } catch {
        // ignore
      }
    }
    if (
      !skipAbandon &&
      previous &&
      !TERMINAL_UPGRADE_STATUSES.has(previous.status) &&
      previous.status !== "active_pinned" &&
      typeof api.rollbackServerUpgrade === "function"
    ) {
      void Promise.resolve(
        api.rollbackServerUpgrade(serverId, previous.id, {
          reason: "operator started fresh plan",
          async_mode: true,
        }),
      )
        .catch(() => null)
        .finally(() => {
          invalidateUpgradeQueries();
        });
    }
    setStartedFresh(true);
    setUpgrade(null);
    setTargetLoaderVersion("latest");
    setRuntime(null);
    setApplyResult(null);
    setActiveOperationId(null);
    setExcludedPaths([]);
    setKeepPaths([]);
    setIncompatiblePaths(new Set());
    setMainApplyMode("direct");
    setConflictChoices({});
    setPlanError(null);
    setPrepareError(null);
    setApplyError(null);
    setNotice(null);
    setConfirmRollbackArm(false);
    setRollbackWasManual(false);
    setStep(1);
  }

  function setEntryMode(path: string, mode: "auto" | "keep" | "exclude") {
    if (mode === "keep") {
      setKeepPaths((prev) => [...new Set([...prev, path])]);
      setExcludedPaths((prev) => prev.filter((item) => item !== path));
    } else if (mode === "exclude") {
      setExcludedPaths((prev) => [...new Set([...prev, path])]);
      setKeepPaths((prev) => prev.filter((item) => item !== path));
    } else {
      setExcludedPaths((prev) => prev.filter((item) => item !== path));
      setKeepPaths((prev) => prev.filter((item) => item !== path));
    }
  }

  async function handlePlan() {
    if (typeof api.planServerUpgrade !== "function") return;
    setPlanError(null);
    if (!targetMc.trim()) {
      setPlanError("Target Minecraft version is required.");
      return;
    }
    const effectiveLoaderVersion = targetLoaderVersion.trim() || "latest";
    setIsPlanning(true);
    try {
      const response = await api.planServerUpgrade(serverId, {
        target_mc: targetMc.trim(),
        target_loader_id: targetLoaderId,
        target_loader_version: effectiveLoaderVersion,
        staged_pack_id: stagedPackId ?? null,
        ...(branchCtx?.gitBacked ? { branch: branchCtx.branch } : {}),
        excluded_paths: excludedPaths,
        keep_paths: keepPaths,
        version_types: effectiveVersionTypes,
      });
      setStartedFresh(false);
      setHydratedRunId(response.id);
      setUpgrade(response);
      const plannedEntries = filterPhantomOptionalEntries(
        response.matrix?.entries ?? [],
      );
      const nextKept = response.matrix?.kept_paths ?? keepPaths;
      const nextExcluded = applyDefaultIncompatibleExclusions(
        response.matrix,
        response.matrix?.excluded_paths ?? excludedPaths,
        nextKept,
      );
      setIncompatiblePaths(new Set(collectIncompatiblePaths(plannedEntries)));
      setExcludedPaths(nextExcluded);
      setKeepPaths(nextKept);
      setMainApplyMode("direct");
      setMatrixFilter("all");
      setStep(2);
      invalidateUpgradeQueries();
    } catch (error) {
      setPlanError(
        error instanceof ApiError
          ? error.message
          : "Compatibility planning failed",
      );
    } finally {
      setIsPlanning(false);
    }
  }

  async function handleReevaluate(): Promise<ServerUpgradeResponse | null> {
    if (typeof api.planServerUpgrade !== "function") return null;
    setIsPlanning(true);
    setPlanError(null);
    try {
      const response = await api.planServerUpgrade(serverId, {
        target_mc: targetMc.trim(),
        target_loader_id: targetLoaderId,
        target_loader_version: targetLoaderVersion.trim() || "latest",
        staged_pack_id: stagedPackId ?? null,
        ...(branchCtx?.gitBacked ? { branch: branchCtx.branch } : {}),
        excluded_paths: excludedPaths,
        keep_paths: keepPaths,
        version_types: effectiveVersionTypes,
      });
      setUpgrade(response);
      const refreshedEntries = filterPhantomOptionalEntries(
        response.matrix?.entries ?? [],
      );
      const nextIncompatible = collectIncompatiblePaths(refreshedEntries);
      if (nextIncompatible.length > 0) {
        setIncompatiblePaths((prev) => new Set([...prev, ...nextIncompatible]));
      }
      const nextKept = response.matrix?.kept_paths ?? keepPaths;
      const nextExcluded = applyDefaultIncompatibleExclusions(
        response.matrix,
        response.matrix?.excluded_paths ?? excludedPaths,
        nextKept,
      );
      setExcludedPaths(nextExcluded);
      setKeepPaths(nextKept);
      invalidateUpgradeQueries();
      return response;
    } catch (error) {
      setPlanError(
        error instanceof ApiError
          ? error.message
          : error instanceof Error
            ? error.message
            : "Matrix re-evaluation failed",
      );
      return null;
    } finally {
      setIsPlanning(false);
    }
  }

  async function handleContinueToApply() {
    setPlanError(null);
    if (matrixSelectionDirty) {
      const refreshed = await handleReevaluate();
      if (!refreshed) return;
      if (hasVisibleBlockers(refreshed.matrix)) {
        setPlanError(describeRemainingBlockers(refreshed.matrix));
        return;
      }
      writeSavedUpgradeStep(refreshed.id, 3);
    } else if (hasBlockers) {
      setPlanError(describeRemainingBlockers(matrix));
      return;
    } else if (upgrade) {
      writeSavedUpgradeStep(upgrade.id, 3);
    }
    setStep(3);
  }

  async function handleManualUpload(
    blocker: ManualDownloadBlockerItem,
    uploadedFile: File,
  ) {
    if (!upgrade || typeof api.resolveUpgradeManualUpload !== "function") {
      return;
    }
    const response = await api.resolveUpgradeManualUpload(
      serverId,
      upgrade.id,
      uploadedFile,
      { file_id: blocker.file_id, path: blocker.path },
    );

    // Functional state update prevents stale-closure bugs on multi-file drops
    setUpgrade((prev) => {
      if (!prev) return response;
      if (response.matrix) {
        return response;
      }
      const prevMatrix = prev.matrix;
      if (!prevMatrix) {
        return { ...prev, ...response };
      }
      const resolvedItem: ManualDownloadBlockerItem = {
        ...blocker,
        resolved: true,
      };
      const patchedEntries = prevMatrix.entries.map((entry) =>
        entry.path === blocker.path ||
        (entry.manual_blocker &&
          getManualBlockerKey(entry.manual_blocker) ===
            getManualBlockerKey(blocker))
          ? {
              ...entry,
              status: "add" as const,
              is_blocker: false,
              manual_blocker: resolvedItem,
            }
          : entry,
      );
      return {
        ...prev,
        ...response,
        matrix: recomputeMatrix(prevMatrix, patchedEntries),
      };
    });
    if (response.matrix) {
      setExcludedPaths(response.matrix.excluded_paths ?? excludedPaths);
      setKeepPaths(response.matrix.kept_paths ?? keepPaths);
    }
    invalidateUpgradeQueries();
  }

  function seedOperationIfPresent(
    opId: string | null | undefined,
    opType: "SERVER_UPGRADE" | "PREPARE_UPGRADE_TEST" | "BACKUP_RESTORE",
  ) {
    if (!opId) return;
    handledTerminalOpRef.current = null;
    const defaultSteps =
      opType === "PREPARE_UPGRADE_TEST"
        ? DEFAULT_PREPARE_TEST_STEPS
        : DEFAULT_UPGRADE_STEPS;
    const seeded: OperationDetail = {
      id: opId,
      type: opType,
      status: "QUEUED",
      target_type: "server",
      target_id: serverId,
      actor_id: null,
      idempotency_key: null,
      current_step_id: defaultSteps[0].step_id,
      last_event_seq: 0,
      failure_code: null,
      error_message: null,
      cancellation_requested: false,
      timeout_seconds: timeoutSeconds ?? 900,
      steps: defaultSteps,
      created_at: new Date().toISOString(),
      started_at: null,
      finished_at: null,
      elapsed_ms: 0,
      metadata: {
        branch: upgrade?.upgrade_branch ?? activeBranch,
        run_health_gate: runHealthGate,
      },
    };
    setOperation(seeded);
    setActiveOperationId(opId);
  }

  async function handlePrepareTest() {
    if (!upgrade || typeof api.prepareServerUpgradeTest !== "function") return;
    setIsPreparing(true);
    setPrepareError(null);
    setNotice(null);
    try {
      const response = await api.prepareServerUpgradeTest(
        serverId,
        upgrade.id,
        {
          resolved_conflicts: resolvedConflictsPayload,
          start_test: true,
          async_mode: true,
          ...(forceUpgradeWorld && isForwardMcUpgrade
            ? { force_upgrade_world: true }
            : {}),
          ...(timeoutSeconds != null
            ? { timeout_seconds: timeoutSeconds }
            : {}),
        },
      );
      setUpgrade(response.upgrade);
      setRuntime(response.runtime);
      const opId = response.operation_id ?? response.upgrade.operation_id;
      if (
        opId &&
        response.upgrade.status !== "testing" &&
        response.upgrade.status !== "needs_resolution" &&
        !TERMINAL_UPGRADE_STATUSES.has(response.upgrade.status)
      ) {
        seedOperationIfPresent(opId, "PREPARE_UPGRADE_TEST");
      }
      invalidateUpgradeQueries();

      if (response.upgrade.status === "needs_resolution") {
        setNotice(
          "Resolve the conflicting config files below before starting the test.",
        );
      } else if (
        response.upgrade.targets_main === false &&
        response.upgrade.upgrade_branch
      ) {
        const targetBranch = response.upgrade.upgrade_branch;
        branchCtx?.setBranch(targetBranch);
        onClose();
        navigate(
          `/servers/${serverId}/console?branch=${encodeURIComponent(targetBranch)}`,
        );
      } else if (!opId) {
        setNotice(
          response.upgrade.upgrade_branch
            ? `Test branch "${response.upgrade.upgrade_branch}" is ready in the branch switcher.`
            : "Test container prepared from the upgrade branch.",
        );
      }
    } catch (error) {
      setPrepareError(
        error instanceof ApiError
          ? error.message
          : error instanceof Error
            ? error.message
            : "Preparing the test branch failed",
      );
      invalidateUpgradeQueries();
    } finally {
      setIsPreparing(false);
    }
  }

  async function handleDiscardTest() {
    if (!upgrade) return;
    setIsDiscarding(true);
    setPrepareError(null);
    try {
      const targetBranch = upgrade.upgrade_branch;
      const isInPlace = Boolean(upgrade.in_place);
      if (targetBranch && !isInPlace) {
        if (branchCtx?.branch === targetBranch) {
          branchCtx.setBranch("main");
        }
        if (typeof api.stopBranchRun === "function") {
          try {
            await api.stopBranchRun(serverId, targetBranch, {});
          } catch {
            // best-effort cleanup
          }
        }
        if (typeof api.destroyBranchRun === "function") {
          try {
            await api.destroyBranchRun(serverId, targetBranch, {});
          } catch {
            // best-effort cleanup
          }
        }
        if (
          typeof api.deleteServerBranch === "function" &&
          targetBranch !== "main" &&
          targetBranch.startsWith("upgrade-")
        ) {
          try {
            await api.deleteServerBranch(serverId, targetBranch, {
              force: true,
            });
          } catch {
            // best-effort cleanup
          }
        }
      }
      if (
        !TERMINAL_UPGRADE_STATUSES.has(upgrade.status) &&
        upgrade.status !== "active_pinned" &&
        typeof api.rollbackServerUpgrade === "function"
      ) {
        try {
          await api.rollbackServerUpgrade(serverId, upgrade.id, {
            reason: "operator discarded test branch",
            async_mode: true,
          });
        } catch {
          // best-effort cleanup
        }
      }
      invalidateUpgradeQueries();
      handleStartFresh(true);
    } catch (error) {
      setPrepareError(
        error instanceof ApiError
          ? error.message
          : "Failed to discard test branch",
      );
    } finally {
      setIsDiscarding(false);
    }
  }

  async function handleApply() {
    if (
      !upgrade ||
      isApplying ||
      upgrade.status === "applying" ||
      typeof api.applyServerUpgrade !== "function"
    ) {
      return;
    }
    setIsApplying(true);
    setApplyError(null);
    setApplyResult(null);
    setNotice(null);
    setRollbackWasManual(false);
    try {
      const response = await api.applyServerUpgrade(serverId, upgrade.id, {
        resolved_conflicts: resolvedConflictsPayload,
        async_mode: true,
        run_health_gate: runHealthGate,
        ...(upgradeTargetsMain && hasActiveExposure
          ? { verify_public_network: effectiveVerifyPublicNetwork }
          : {}),
        ...(timeoutSeconds != null ? { timeout_seconds: timeoutSeconds } : {}),
      });
      setUpgrade(response);
      invalidateUpgradeQueries();

      if (response.status === "applying") {
        seedOperationIfPresent(response.operation_id, "SERVER_UPGRADE");
        setStep(3);
      } else if (response.status === "needs_resolution") {
        setStep(3);
        setNotice("Resolve the conflicting config files below to continue.");
      } else if (
        response.status === "active_pinned" ||
        response.status === "confirmed" ||
        response.status === "rolled_back" ||
        response.status === "failed"
      ) {
        setApplyResult(response);
        setStep(4);
      } else {
        setApplyResult(response);
        setStep(3);
      }
      onApplied?.(response);
    } catch (error) {
      if (error instanceof ApiError) {
        setApplyError(error);
      } else {
        setApplyError(
          new ApiError(
            0,
            "UNKNOWN",
            error instanceof Error ? error.message : "Upgrade failed",
          ),
        );
      }
    } finally {
      setIsApplying(false);
    }
  }

  async function handleCancelActiveOp() {
    if (!trackedOpId || typeof api.cancelOperation !== "function") return;
    setIsCancellingOp(true);
    try {
      const updated = await api.cancelOperation(trackedOpId);
      setOperation(updated);
    } catch (error) {
      setApplyError(
        error instanceof ApiError
          ? error
          : new ApiError(0, "UNKNOWN", "Failed to cancel operation"),
      );
      setIsCancellingOp(false);
    }
  }

  async function handleViewLiveOperation(preferredId?: string | null) {
    let opId =
      preferredId ||
      extractOperationIdFromError(applyError) ||
      trackedOpId ||
      upgrade?.operation_id ||
      null;
    if (!opId && typeof api.listOperations === "function") {
      try {
        const ops = await api.listOperations({
          target_type: "server",
          target_id: serverId,
          limit: 10,
        });
        const activeOp = ops.find((item) =>
          ["QUEUED", "PREPARING", "RUNNING", "CANCEL_REQUESTED"].includes(
            item.status,
          ),
        );
        opId = activeOp?.id ?? ops[0]?.id ?? null;
      } catch {
        // Ignore lookup error
      }
    }
    if (opId) {
      useOperationStore.getState().openDetails(opId);
      onClose();
    } else {
      setNotice("Open the Operations panel from the top bar to view progress.");
    }
  }

  async function handleConfirm() {
    const target = applyResult ?? upgrade;
    if (!target || typeof api.confirmServerUpgrade !== "function") return;
    setIsConfirming(true);
    setApplyError(null);
    try {
      const response = await api.confirmServerUpgrade(serverId, target.id);
      setApplyResult(response);
      setUpgrade(response);
      setStep(4);
      invalidateUpgradeQueries();
      setNotice("Version change confirmed and rollback backup pin released.");
    } catch (error) {
      setApplyError(
        error instanceof ApiError
          ? error
          : new ApiError(0, "UNKNOWN", "Confirm failed"),
      );
    } finally {
      setIsConfirming(false);
    }
  }

  async function handleRollbackPinned() {
    const target = applyResult ?? upgrade;
    if (!target || typeof api.rollbackServerUpgrade !== "function") return;
    if (!confirmRollbackArm) {
      setConfirmRollbackArm(true);
      return;
    }
    setConfirmRollbackArm(false);
    setIsRollingBack(true);
    setApplyError(null);
    setRollbackWasManual(true);
    try {
      const response = await api.rollbackServerUpgrade(serverId, target.id, {
        reason: "operator rolled back version change",
        async_mode: true,
        run_health_gate: false,
        ...(timeoutSeconds != null ? { timeout_seconds: timeoutSeconds } : {}),
      });
      setUpgrade(response);
      if (response.status === "applying" && response.operation_id) {
        seedOperationIfPresent(response.operation_id, "SERVER_UPGRADE");
        setStep(3);
      } else {
        setApplyResult({
          ...response,
          status: response.status === "active_pinned" ? "rolled_back" : response.status,
        });
        setStep(4);
      }
      setNotice("Server rolled back to the previous version.");
      invalidateUpgradeQueries();
    } catch (error) {
      setApplyError(
        error instanceof ApiError
          ? error
          : new ApiError(0, "UNKNOWN", "Rollback failed"),
      );
    } finally {
      setIsRollingBack(false);
    }
  }

  const activePinnedUpgrade =
    upgradesQuery.data?.items?.find(
      (item) => item.status === "active_pinned" && item.kind !== "modpack_install",
    ) ??
    (activeRun?.status === "active_pinned" ? activeRun : null);

  async function handleUnblockConfirmPinned() {
    try {
      if (activePinnedUpgrade && typeof api.confirmServerUpgrade === "function") {
        await api.confirmServerUpgrade(serverId, activePinnedUpgrade.id);
      } else if (typeof api.confirmUpgrade === "function") {
        await api.confirmUpgrade(serverId, {});
      } else {
        return;
      }
      setApplyError(null);
      setPrepareError(null);
      setNotice("Previous upgrade confirmed. You can retry now.");
      invalidateUpgradeQueries();
    } catch (error) {
      setApplyError(
        error instanceof ApiError
          ? error
          : new ApiError(0, "UNKNOWN", "Confirming previous upgrade failed"),
      );
    }
  }

  async function handleUnblockRollbackPinned() {
    if (
      !activePinnedUpgrade ||
      typeof api.rollbackServerUpgrade !== "function"
    ) {
      return;
    }
    try {
      await api.rollbackServerUpgrade(serverId, activePinnedUpgrade.id, {
        reason: "operator rolled back previous pinned upgrade",
        async_mode: true,
      });
      setApplyError(null);
      setPrepareError(null);
      setNotice("Previous upgrade rolled back. You can retry now.");
      invalidateUpgradeQueries();
    } catch (error) {
      setApplyError(
        error instanceof ApiError
          ? error
          : new ApiError(0, "UNKNOWN", "Rolling back previous upgrade failed"),
      );
    }
  }

  async function handleRestartAfterDone() {
    setIsRestartingAfterDone(true);
    try {
      if (
        serverMode === "advanced" &&
        !upgradeTargetsMain &&
        typeof api.startBranchRun === "function"
      ) {
        const targetBranch = upgrade?.upgrade_branch ?? activeBranch;
        await api.startBranchRun(serverId, targetBranch, {});
        onClose();
        navigate(
          `/servers/${serverId}/console?branch=${encodeURIComponent(targetBranch)}`,
        );
      } else if (typeof api.startServer === "function") {
        await api.startServer(serverId);
        onClose();
        navigate(`/servers/${serverId}/console`);
      }
    } catch (error) {
      setApplyError(
        error instanceof ApiError
          ? error
          : new ApiError(0, "UNKNOWN", "Failed to start server"),
      );
    } finally {
      setIsRestartingAfterDone(false);
    }
  }

  const latestItem =
    upgradesQuery.data?.items?.find((item) => item.kind !== "modpack_install") ??
    null;
  const recentTerminalOutcome =
    !upgrade &&
    !applyResult &&
    !startedFresh &&
    latestItem &&
    (latestItem.status === "rolled_back" || latestItem.status === "failed") &&
    !isOperatorDiscardedOutcome(latestItem) &&
    !isUpgradeOutcomeDismissed(dismissedOutcomeKeys, latestItem) &&
    isTerminalOutcomeFresh(latestItem)
      ? latestItem
      : null;

  const rawOutcomeRecord =
    applyResult?.status === "rolled_back" || applyResult?.status === "failed"
      ? applyResult
      : (upgrade?.status === "rolled_back" || upgrade?.status === "failed") &&
          isTerminalOutcomeFresh(upgrade)
        ? upgrade
        : recentTerminalOutcome;

  const outcomeRecord =
    rawOutcomeRecord && !isOperatorDiscardedOutcome(rawOutcomeRecord)
      ? rawOutcomeRecord
      : null;

  const rolledBack =
    outcomeRecord?.status === "rolled_back" ||
    applyError?.code === "HEALTH_GATE_FAILED" ||
    (applyResult?.error_code === "HEALTH_GATE_FAILED" &&
      !isOperatorDiscardedOutcome(applyResult));

  const failedOnly = !rolledBack && outcomeRecord?.status === "failed";

  const isOperationInFlight =
    isApplying ||
    isRollingBack ||
    upgrade?.status === "applying" ||
    activeRun?.status === "applying" ||
    isOpRunning;

  const blockDismiss =
    isApplying || isPreparing || isDiscarding || isConfirming || isRollingBack;

  const combinedLogs = useMemo(() => {
    const live = (trackedOperationLogs ?? []).map((l) => l.line);
    if (live.length > 0) return live;
    const raw = trackedOperation?.metadata?.logs;
    if (!Array.isArray(raw)) return [];
    return raw.map((entry) =>
      typeof entry === "string"
        ? entry
        : typeof entry === "object" && entry !== null && "line" in entry
          ? String((entry as { line: unknown }).line)
          : String(entry),
    );
  }, [trackedOperationLogs, trackedOperation?.metadata?.logs]);

  const isPrepareTestFailed = Boolean(
    trackedOperation &&
      trackedOperation.type === "PREPARE_UPGRADE_TEST" &&
      (trackedOperation.status === "FAILED" ||
        trackedOperation.status === "TIMED_OUT"),
  );

  const effectiveStep: 1 | 2 | 3 | 4 =
    applyResult?.status === "active_pinned" ||
    applyResult?.status === "confirmed" ||
    rolledBack ||
    failedOnly ||
    isPrepareTestFailed
      ? 4
      : step;

  const step2AdvancedBadge = useMemo(() => {
    const parts: string[] = [];
    if (!runHealthGate) parts.push("Boot Check off");
    if (timeoutSeconds != null && timeoutSeconds !== 900) {
      parts.push(`${Math.round(timeoutSeconds / 60)}m timeout`);
    }
    if (hasActiveExposure && !effectiveVerifyPublicNetwork) {
      parts.push("Network probe off");
    }
    return parts.length > 0 ? parts.join(" · ") : null;
  }, [runHealthGate, timeoutSeconds, hasActiveExposure, effectiveVerifyPublicNetwork]);

  const outcomeChecks: OperationHealthCheckItem[] =
    (applyResult ?? outcomeRecord)?.matrix?.health_gate_checks ??
    ((trackedOperation?.steps?.find((s) => s.step_id === "HEALTH_GATE")
      ?.context?.checks as OperationHealthCheckItem[] | undefined) ??
      []);

  const outcomeFailureCode =
    applyError?.code ?? outcomeRecord?.error_code ?? trackedOperation?.failure_code ?? null;
  const outcomeFailureMessage =
    applyError?.message ?? outcomeRecord?.error_message ?? trackedOperation?.error_message ?? null;

  const downgradeNotice = showDowngradeAdvisory && (
    <div data-testid="downgrade-advisory-banner">
      <Banner variant="warning" title="Downgrade" description={
        <>Older software may fail to load this world or its settings. Back up the server first.
          {downgradeDetail && <details className="mt-1"><summary className="cursor-pointer">Technical details</summary>{downgradeDetail}</details>}
        </>
      } />
    </div>
  );
  const persistentWarnings = (
    <>
      {effectiveStep === 1 && downgradeNotice}
      {showLoaderSwitchAdvisory && effectiveStep < 4 && (
        <p
          data-testid="loader-switch-note"
          className="flex items-center gap-2 rounded-lg border border-status-info-border bg-status-info-bg/50 px-3 py-2 text-xs font-medium text-status-info"
        >
          <Icon name="info" size={14} className="shrink-0" />
          <span>
            Switching loader:{" "}
            {formatLoaderName(serverType || initialLoader.loader)} →{" "}
            {formatLoaderName(targetLoaderId)}
          </span>
        </p>
      )}
    </>
  );

  // Sticky footer per step
  const footer =
    effectiveStep === 1 ? (
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Button type="button" variant="ghost" onClick={onClose}>
          Cancel
        </Button>
        <Button
          type="button"
          data-testid="plan-upgrade-btn"
          variant="primary"
          icon="activity"
          loading={isPlanning}
          onClick={() => void handlePlan()}
        >
          Check Compatibility
        </Button>
      </div>
    ) : effectiveStep === 2 ? (
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Button type="button" variant="ghost" disabled={isPlanning} onClick={() => setStep(1)}>
          Back
        </Button>
        <Button
          type="button"
          data-testid="continue-upgrade-btn"
          variant="primary"
          icon="chevron-right"
          iconPosition="right"
          loading={isPlanning}
          disabled={hasUnresolvedBlockers}
          onClick={() => void handleContinueToApply()}
        >
          Review changes
        </Button>
      </div>
    ) : effectiveStep === 3 ? (
      <div className="flex flex-wrap items-center justify-between gap-2">
        {isOpRunning ? (
          <>
            <Button
              type="button"
              variant="danger"
              data-testid="cancel-upgrade-op-btn"
              loading={isCancellingOp}
              disabled={isCancellingOp}
              onClick={() => void handleCancelActiveOp()}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="secondary"
              data-testid="minimize-upgrade-op-btn"
              onClick={onClose}
            >
              Minimize to Background
            </Button>
          </>
        ) : (
          <>
            <Button
              type="button"
              variant="ghost"
              disabled={isOperationInFlight}
              onClick={() => {
                if (upgrade) writeSavedUpgradeStep(upgrade.id, 2);
                setStep(2);
              }}
            >
              Back to Matrix
            </Button>
            <Button type="button" variant="secondary" onClick={onClose}>
              Close
            </Button>
          </>
        )}
      </div>
    ) : (
      <div className="flex flex-wrap items-center justify-end gap-2">
        {applyResult?.status === "active_pinned" && !rolledBack ? (
          <>
            {typeof api.rollbackServerUpgrade === "function" && (
              <Button
                type="button"
                data-testid="wizard-rollback-pinned-btn"
                variant="danger"
                icon="restart"
                loading={isRollingBack}
                disabled={isConfirming || isRollingBack}
                onBlur={() => {
                  if (confirmRollbackArm) setConfirmRollbackArm(false);
                }}
                onClick={() => void handleRollbackPinned()}
              >
                {confirmRollbackArm
                  ? "Confirm Rollback?"
                  : `Rollback to ${applyResult.source_mc || currentMc || "Previous"}`}
              </Button>
            )}
            <Button
              type="button"
              data-testid="confirm-upgrade-unpin-btn"
              variant="primary"
              icon="check"
              loading={isConfirming}
              disabled={isConfirming || isRollingBack}
              onClick={() => void handleConfirm()}
            >
              Confirm &amp; Keep MC {applyResult.target_mc}
            </Button>
            <Button type="button" variant="ghost" onClick={onClose}>
              Close
            </Button>
          </>
        ) : applyResult?.status === "confirmed" ? (
          <>
            {serverMode === "advanced" && !upgradeTargetsMain ? (
              <>
                <Button
                  type="button"
                  variant="primary"
                  icon="terminal"
                  data-testid="upgrade-done-console-btn"
                  onClick={() => {
                    const targetBranch =
                      applyResult.upgrade_branch ?? activeBranch;
                    onClose();
                    navigate(
                      `/servers/${serverId}/console?branch=${encodeURIComponent(targetBranch)}`,
                    );
                  }}
                >
                  Open Branch Console
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  data-testid="upgrade-done-mods-btn"
                  onClick={() => {
                    const targetBranch =
                      applyResult.upgrade_branch ?? activeBranch;
                    onClose();
                    navigate(
                      `/servers/${serverId}/mods?branch=${encodeURIComponent(targetBranch)}`,
                    );
                  }}
                >
                  View Mods/Plugins
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  data-testid="upgrade-done-git-btn"
                  onClick={() => {
                    const targetBranch =
                      applyResult.upgrade_branch ?? activeBranch;
                    onClose();
                    navigate(
                      `/servers/${serverId}/versioning?branch=${encodeURIComponent(targetBranch)}`,
                    );
                  }}
                >
                  Open Git &amp; Versioning
                </Button>
              </>
            ) : (
              <>
                <Button
                  type="button"
                  variant="primary"
                  icon="terminal"
                  data-testid="upgrade-done-console-btn"
                  onClick={() => {
                    onClose();
                    navigate(`/servers/${serverId}/console`);
                  }}
                >
                  Open Console
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  icon="play"
                  data-testid="upgrade-done-start-btn"
                  loading={isRestartingAfterDone}
                  onClick={() => void handleRestartAfterDone()}
                >
                  Start / Restart Server
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  data-testid="upgrade-done-mods-btn"
                  onClick={() => {
                    onClose();
                    navigate(`/servers/${serverId}/mods`);
                  }}
                >
                  View Mods/Plugins
                </Button>
              </>
            )}
            <Button type="button" variant="ghost" onClick={onClose}>
              Close
            </Button>
          </>
        ) : (
          <Button type="button" variant="secondary" onClick={onClose}>
            Close
          </Button>
        )}
      </div>
    );

  const isAdvancedMainStep3 =
    effectiveStep === 3 &&
    Boolean(upgrade) &&
    serverMode === "advanced" &&
    upgradeTargetsMain;

  return (
    <LifecycleWizardModal
      open
      onClose={onClose}
      icon="version-switch"
      title="Change Version"
      subtitle={`${serverName} · ${serverMode === "simple" ? "Simple Mode · Live server" : activeBranch === "main" ? "Production (main)" : `Sandbox (${activeBranch})`} · Minecraft ${currentMc ?? "unknown"} → ${effectiveStep === 1 ? targetMc || "…" : upgrade?.target_mc ?? targetMc}`}
      steps={UPGRADE_WIZARD_STEPS}
      currentStep={effectiveStep}
      blockDismiss={blockDismiss}
      footer={footer}
      modalTestId="change-version-modal"
    >
      {/* Shared Target Context Banner across Steps 1, 2, 3 */}
      {effectiveStep < 4 && !isAdvancedMainStep3 && (
        <TargetContextBanner
          serverMode={serverMode}
          branch={activeBranch}
          isGitBacked={Boolean(branchCtx?.gitBacked)}
          branchOnline={activeBranchOnline}
          inPlace={upgradeInPlace}
          isMainProtected={
            (branchesQuery.data ?? []).find((b) => b.name === "main")
              ?.is_protected === true
          }
          workflow="upgrade"
          onSwitchBranch={() => {
            onClose();
            navigate(`/servers/${serverId}/versioning`);
          }}
        />
      )}

      {persistentWarnings}

      {/* STEP 1: Target Version & Loader Selection */}
      {effectiveStep === 1 && (
          <fieldset disabled={isPlanning} className="min-w-0 space-y-4">
          {isGitAdvanced && activeBranch !== "main" && (
            <div data-testid="upgrade-branch-policy-banner">
              <Banner
                variant={activeBranchOnline ? "warning" : "info"}
                title={
                  activeBranchOnline
                    ? `Running branch protected: ${activeBranch}`
                    : `In-place branch update: ${activeBranch}`
                }
                description={
                  activeBranchOnline
                    ? `"${activeBranch}" is running, so changes will stage on a new upgrade branch without touching main.`
                    : `"${activeBranch}" is offline, so changes will commit directly onto it without touching main.`
                }
              />
            </div>
          )}

          {initialLoader.isUnsupportedSource && (
            <Banner
              variant="warning"
              title={`Source type "${serverType}" does not auto-map to a managed loader`}
              description="Select a target loader below to plan your version change."
            />
          )}

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label
                htmlFor="upgrade-target-mc"
                className="mb-1 block text-xs font-medium text-text-secondary"
              >
                Target Minecraft
              </label>
              <input
                id="upgrade-target-mc"
                list="upgrade-mc-versions-list"
                value={targetMc}
                onChange={(event) => {
                  setTargetMc(event.target.value);
                  setTargetLoaderVersion("latest");
                  setIncompatiblePaths(new Set());
                }}
                placeholder={availableMcVersions[0] ?? "1.21.4"}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary placeholder:text-text-muted focus:border-accent-primary focus:outline-none focus:ring-1 focus:ring-accent-primary"
              />
              {availableMcVersions.length > 0 && (
                <datalist id="upgrade-mc-versions-list">
                  {availableMcVersions.slice(0, 30).map((ver) => (
                    <option key={ver} value={ver} />
                  ))}
                </datalist>
              )}
            </div>

            <div>
              <label
                htmlFor="upgrade-target-loader"
                className="mb-1 block text-xs font-medium text-text-secondary"
              >
                Target Loader
              </label>
              <select
                id="upgrade-target-loader"
                value={targetLoaderId}
                onChange={(event) => {
                  const nextLoader = event.target.value as P55LoaderId;
                  setTargetLoaderId(nextLoader);
                  setTargetLoaderVersion(defaultLoaderVersionFor(nextLoader));
                  setIncompatiblePaths(new Set());
                }}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-accent-primary focus:outline-none focus:ring-1 focus:ring-accent-primary"
              >
                {LOADERS.map((loader) => (
                  <option key={loader} value={loader}>
                    {formatLoaderName(loader)}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <AdvancedOptionsDisclosure
            title="Advanced Options"
            showTimeoutControl={false}
            testId="upgrade-step1-advanced-options"
            summaryBadge={
              targetLoaderVersion !== defaultLoaderVersionFor(targetLoaderId) ||
              versionTypes.beta ||
              versionTypes.alpha
                ? `${targetLoaderVersion} · ${effectiveVersionTypes.join("/")}`
                : null
            }
          >
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label
                  htmlFor="upgrade-target-loader-version"
                  className="mb-1 block text-xs font-medium text-text-secondary"
                >
                  Loader build
                </label>
                <input
                  id="upgrade-target-loader-version"
                  value={targetLoaderVersion}
                  onChange={(event) =>
                    setTargetLoaderVersion(event.target.value)
                  }
                  placeholder={loaderVersionPlaceholder(targetLoaderId)}
                  className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-1.5 text-sm text-text-primary placeholder:text-text-muted focus:border-accent-primary focus:outline-none focus:ring-1 focus:ring-accent-primary"
                />
                <p className="mt-1 text-xs text-text-muted">Latest requests the newest available build for this target.</p>
              </div>

              <div className="space-y-1.5">
                <p className="text-xs font-medium text-text-secondary">
                  Release Channels
                </p>
                <div className="flex flex-wrap gap-3 pt-1">
                  {(["release", "beta", "alpha"] as const).map((type) => (
                    <label
                      key={type}
                      className="inline-flex items-center gap-1.5 text-xs text-text-secondary cursor-pointer capitalize"
                    >
                      <input
                        type="checkbox"
                        checked={versionTypes[type]}
                        onChange={(event) =>
                          setVersionTypes((prev) => ({
                            ...prev,
                            [type]: event.target.checked,
                          }))
                        }
                        className="h-4 w-4 rounded border-border-default accent-accent-primary"
                      />
                      {type}
                    </label>
                  ))}
                </div>
              </div>
            </div>
          </AdvancedOptionsDisclosure>

          {stagedPackId && (
            <p className="text-xs text-text-muted">
              Planning from staged modpack{" "}
              <span className="font-mono text-text-secondary">
                {stagedPackId}
              </span>
              .
            </p>
          )}

          {planError && <Banner variant="danger" title={planError} />}
          </fieldset>
      )}

      {/* STEP 2: Responsive Compatibility Matrix & Collapsed Advanced Options */}
      {effectiveStep === 2 && upgrade && (
        <div
          className="space-y-4"
          data-testid="upgrade-compatibility-matrix"
        >
            <div className="space-y-1">
              <h3 className="text-base font-semibold text-text-primary wrap-anywhere">
                {formatLoaderName(upgrade.target_loader_id)} {matrix?.source_mc ?? upgrade.source_mc ?? "Current"} → {upgrade.target_mc}
              </h3>
              <p className="text-sm text-text-secondary">Loader build: {matrix?.target_loader.version ?? upgrade.target_loader_version}</p>
              {matrix && <p className="text-sm font-medium tabular-nums">
                <span className={matrixCounts.updates ? "text-status-info" : "text-text-secondary"}>{matrixCounts.updates} updates</span> · {" "}
                <span className={matrixCounts.compatible ? "text-status-success" : "text-text-secondary"}>{matrixCounts.compatible} compatible</span> · {" "}
                <span className={matrixCounts.blockers ? "text-status-danger" : "text-text-secondary"}>{matrixCounts.blockers} add-on blockers</span>
              </p>}
            </div>

          {hasUnresolvedBlockers && (
            <Banner
              variant="danger"
              title="Compatibility blockers found"
              description="Choose Keep, Exclude, or upload the required files below, then continue."
            />
          )}

          {/* Shared Manual Blocker Upload List */}
          {matrixManualBlockers.length > 0 && (
            <ManualBlockerUploadList
              blockers={matrixManualBlockers}
              onUploadFile={handleManualUpload}
              title="Manual Uploads Required"
              description="Download these files, then drop them anywhere on this list or pick them per row."
              testId="upgrade-manual-blockers"
              inputTestIdPrefix="upgrade-manual-upload-"
            />
          )}

          {/* Filter Chips */}
          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                ["all", `All (${entries.length})`],
                ["blockers", `Blockers (${matrixCounts.blockers})`],
                ["updates", `Updates (${matrixCounts.updates})`],
                ["custom", `Custom (${matrixCounts.custom})`],
              ] as Array<[MatrixFilter, string]>
            ).map(([filterId, label]) => (
              <button
                key={filterId}
                type="button"
                data-testid={`matrix-filter-${filterId}`}
                onClick={() => setMatrixFilter(filterId)}
                className={`rounded-full border px-3 py-1 text-xs font-medium transition-colors cursor-pointer ${
                  matrixFilter === filterId
                    ? "border-accent-primary bg-accent-primary/10 text-text-accent"
                    : "border-border-subtle bg-surface-card text-text-secondary hover:bg-surface-hover"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          {/* Spacious Responsive Matrix Rows (Blockers Hoisted First) */}
            <p className="text-sm text-text-secondary">Compatible items support Auto, Keep, or Exclude. Incompatible items default to Exclude, or choose Keep at your own risk.</p>
            <fieldset disabled={isPlanning} className="min-w-0 divide-y divide-border-subtle">
            {filteredEntries.length === 0 ? (
              <p className="px-4 py-5 text-center text-xs text-text-muted">
                No entries match this filter.
              </p>
            ) : (
              filteredEntries.map((entry) => {
                const badge = resolveActionBadge(entry);
                const isAddon = isAddonEntryPath(entry.path);
                const isIncompatible = isIncompatibleAddonEntry(
                  entry,
                  incompatiblePaths,
                );
                const isKept = keepPaths.includes(entry.path);
                const isExcluded = excludedPaths.includes(entry.path);
                const currentAction: "auto" | "keep" | "exclude" = isIncompatible
                  ? isKept
                    ? "keep"
                    : "exclude"
                  : isExcluded
                    ? "exclude"
                    : isKept
                      ? "keep"
                      : "auto";

                return (
                  <div
                    key={entry.path}
                    data-testid={`matrix-row-${entry.path}`}
                    className="flex flex-col gap-2 px-4 py-3 sm:flex-row sm:items-center sm:justify-between"
                  >
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                      <strong className="text-sm wrap-anywhere">{entry.path.split("/").pop()?.replace(/\.jar(?:\.disabled)?$/i, "")}</strong>
                      {/\.jar\.disabled$/i.test(entry.path) && <span className="text-xs text-text-secondary">Disabled</span>}
                        <span
                          title={entry.path}
                          className="font-mono text-xs order-last basis-full select-text text-text-muted break-all"
                        >
                          {entry.path}
                        </span>
                        <span
                          className={`inline-flex shrink-0 whitespace-nowrap rounded-full border px-2 py-0.5 text-[10px] font-semibold ${badge.tone}`}
                        >
                          {badge.label}
                        </span>
                      </div>
                      {entry.detail && (
                        <p className="text-xs text-text-muted break-words">
                          {entry.detail}
                        </p>
                      )}
                      {entry.required_by.length > 0 && (
                        <p className="text-[11px] text-text-muted">
                          Required by {entry.required_by.join(", ")}
                        </p>
                      )}
                    </div>

                    {isAddon && (
                      <div
                        role="group"
                        aria-label={`Action for ${entry.path}`}
                        className="inline-flex shrink-0 flex-nowrap gap-0.5 self-start sm:self-center rounded-lg border border-border-subtle bg-surface-muted p-0.5 text-[11px] font-medium"
                      >
                        {!isIncompatible && (
                          <button
                            type="button"
                            data-testid={`auto-entry-${entry.path}`}
                            title="Automatic — update to a compatible version"
                            onClick={() => setEntryMode(entry.path, "auto")}
                            className={`rounded-md px-2 py-1 transition-colors cursor-pointer ${
                              currentAction === "auto"
                                ? "bg-surface-card text-text-primary shadow-2xs"
                                : "text-text-muted hover:text-text-primary"
                            }`}
                          >
                            Auto
                          </button>
                        )}
                        <button
                          type="button"
                          data-testid={`keep-entry-${entry.path}`}
                          title="Keep Current — keep existing JAR file as-is"
                          aria-label="Keep Current"
                          onClick={() => setEntryMode(entry.path, "keep")}
                          className={`rounded-md px-2 py-1 transition-colors cursor-pointer whitespace-nowrap ${
                            currentAction === "keep"
                              ? "bg-accent-primary text-accent-contrast-text shadow-2xs"
                              : "text-text-muted hover:text-text-primary"
                          }`}
                        >
                          Keep
                        </button>
                        <button
                          type="button"
                          data-testid={`exclude-entry-${entry.path}`}
                          title="Exclude — remove this addon from the target version"
                          onClick={() => setEntryMode(entry.path, "exclude")}
                          className={`rounded-md px-2 py-1 transition-colors cursor-pointer ${
                            currentAction === "exclude"
                              ? "bg-status-danger-bg text-status-danger border border-status-danger-border"
                              : "text-text-muted hover:text-text-primary"
                          }`}
                        >
                          Exclude
                        </button>
                      </div>
                    )}
                  </div>
                );
              })
            )}
            </fieldset>

          {matrixSelectionDirty && (
            <p className="text-xs font-medium text-status-warning">
                Selections changed. Click Review changes to refresh the plan.
            </p>
          )}

          {/* Collapsed Advanced Options (Timeout + Boot Check + External Network) */}
          <AdvancedOptionsDisclosure
            title="Advanced Options"
            summaryBadge={step2AdvancedBadge}
            timeoutSeconds={timeoutSeconds}
            onTimeoutSecondsChange={setTimeoutSeconds}
            disabled={isPlanning || isOperationInFlight}
            testId="upgrade-step2-advanced-options"
          >
            <div className="space-y-3">
              <label className="flex items-start gap-2.5 text-xs text-text-secondary cursor-pointer">
                <input
                  type="checkbox"
                  id="upgrade-run-health-gate"
                  data-testid="upgrade-run-health-gate-toggle"
                  checked={runHealthGate}
                  disabled={isOperationInFlight}
                  onChange={(e) => setRunHealthGate(e.target.checked)}
                  className="mt-0.5 h-4 w-4 rounded border-border-default accent-accent-primary"
                />
                <span>
                  <span className="block font-semibold text-text-primary">
                    Run Boot Check
                  </span>
                  <span className="block text-[11px] text-text-muted">
                    {runHealthGate
                      ? "Boots the updated server to verify startup and rolls back automatically if checks fail."
                      : "Skipping Boot Check applies changes with the server stopped and no automatic rollback."}
                  </span>
                </span>
              </label>

              {hasActiveExposure && upgradeTargetsMain && (
                <label className="flex items-start gap-2.5 text-xs text-text-secondary cursor-pointer border-t border-border-subtle pt-3">
                  <input
                    type="checkbox"
                    data-testid="verify-public-network-toggle"
                    checked={effectiveVerifyPublicNetwork}
                    disabled={isOperationInFlight}
                    onChange={(event) =>
                      setVerifyPublicNetworkOverride(event.target.checked)
                    }
                    className="mt-0.5 h-4 w-4 rounded border-border-default accent-accent-primary"
                  />
                  <span>
                    <span className="flex flex-wrap items-center gap-2 font-semibold text-text-primary">
                      <span>Verify external network</span>
                      <span
                        data-testid="external-network-active-pill"
                        className="inline-flex items-center rounded-full border border-status-info-border bg-status-info-bg px-2 py-0.5 text-[10px] font-semibold text-status-info"
                      >
                        {exposureMethodLabel}
                      </span>
                    </span>
                    <span className="block text-[11px] text-text-muted">
                      Checks reachability via{" "}
                      {exposurePublicAddress ?? "your public tunnel"}.
                    </span>
                  </span>
                </label>
              )}
            </div>
          </AdvancedOptionsDisclosure>

          {planError && (
            <div data-testid="upgrade-error-banner">
              <Banner
                variant="danger"
                title={planError}
                description={buildUpgradeRecoveryHint(planError)}
              />
            </div>
          )}
        </div>
      )}

      {/* STEP 3: Always-Async Execution, Optional Test Sandbox & Interactive Conflict Picker */}
      {effectiveStep === 3 && upgrade && (
        <div className="space-y-4">
            {(!isOperationInFlight || isApplying) && <>
            {!isAdvancedMainStep3 && (keepPaths.length > 0 || excludedPaths.length > 0) && (
              <div className="text-sm text-text-secondary wrap-anywhere">
                {keepPaths.length > 0 && <p>Keep: {keepPaths.join(", ")}</p>}
                {excludedPaths.length > 0 && <p>Exclude: {excludedPaths.join(", ")}</p>}
              </div>
            )}
          {/* Interactive Merge Conflict Picker */}
          {needsResolution && (
            <div
              data-testid="upgrade-conflict-picker"
              role="status"
              className="rounded-lg border border-border-subtle bg-surface-muted p-3 space-y-2 text-sm text-text-secondary"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h4 className="text-sm font-bold text-text-primary">
                    Resolve Config Conflicts ({mergeConflicts.length})
                  </h4>
                  <p className="text-xs text-text-secondary">
                    Choose which version to keep for each conflicting file before continuing.
                  </p>
                </div>
                {mergeConflicts.length > 1 && (
                  <div className="flex items-center gap-1.5">
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      data-testid="conflict-keep-all-current-btn"
                      onClick={() => {
                        const all: Record<string, "ours" | "theirs"> = {};
                        for (const c of mergeConflicts) all[c.path] = "ours";
                        setConflictChoices(all);
                      }}
                    >
                      Keep All Current
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      data-testid="conflict-use-all-incoming-btn"
                      onClick={() => {
                        const all: Record<string, "ours" | "theirs"> = {};
                        for (const c of mergeConflicts) all[c.path] = "theirs";
                        setConflictChoices(all);
                      }}
                    >
                      Use All Incoming
                    </Button>
                  </div>
                )}
              </div>

              <div className="space-y-2">
                {mergeConflicts.map((conflict) => {
                  const chosen = conflictChoices[conflict.path];
                  const oursSnippet = formatSnippet(conflict.ours);
                  const theirsSnippet = formatSnippet(conflict.theirs);
                  return (
                    <div
                      key={conflict.path}
                      data-testid={`conflict-row-${conflict.path}`}
                      className="rounded-lg border border-border-subtle bg-surface-card p-3 space-y-2"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="min-w-0">
                          <p className="font-mono text-xs font-semibold text-text-primary break-all">
                            {conflict.path}
                          </p>
                          {(conflict.keyPath || conflict.reason) && (
                            <p className="text-[11px] text-text-muted">
                              {[conflict.keyPath, conflict.reason]
                                .filter(Boolean)
                                .join(" · ")}
                            </p>
                          )}
                        </div>
                        <div className="inline-flex shrink-0 items-center gap-1.5">
                          <button
                            type="button"
                            data-testid={`conflict-keep-current-${conflict.path}`}
                            onClick={() =>
                              setConflictChoices((prev) => ({
                                ...prev,
                                [conflict.path]: "ours",
                              }))
                            }
                            className={`rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer ${
                              chosen === "ours"
                                ? "border-accent-primary bg-accent-primary text-accent-contrast-text"
                                : "border-border-default bg-surface-page text-text-secondary hover:bg-surface-hover"
                            }`}
                          >
                            Keep Current
                          </button>
                          <button
                            type="button"
                            data-testid={`conflict-use-incoming-${conflict.path}`}
                            onClick={() =>
                              setConflictChoices((prev) => ({
                                ...prev,
                                [conflict.path]: "theirs",
                              }))
                            }
                            className={`rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer ${
                              chosen === "theirs"
                                ? "border-accent-primary bg-accent-primary text-accent-contrast-text"
                                : "border-border-default bg-surface-page text-text-secondary hover:bg-surface-hover"
                            }`}
                          >
                            Use Incoming
                          </button>
                        </div>
                      </div>

                      {(oursSnippet || theirsSnippet) && (
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 text-[11px]">
                          {oursSnippet && (
                            <div className="rounded-md border border-border-subtle bg-surface-page p-2">
                              <p className="text-[10px] font-semibold uppercase text-text-muted">
                                Current
                              </p>
                              <pre className="mt-1 whitespace-pre-wrap break-all font-mono text-text-secondary">
                                {oursSnippet}
                              </pre>
                            </div>
                          )}
                          {theirsSnippet && (
                            <div className="rounded-md border border-border-subtle bg-surface-page p-2">
                              <p className="text-[10px] font-semibold uppercase text-text-muted">
                                Incoming
                              </p>
                              <pre className="mt-1 whitespace-pre-wrap break-all font-mono text-text-secondary">
                                {theirsSnippet}
                              </pre>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* Action Cards (Advanced main / Advanced non-main / Simple Mode) */}
          {serverMode === "advanced" ? (
            <div className="space-y-4">
              {upgradeTargetsMain ? (
                <div className="space-y-3">
                  {/* Unified Single-Card Apply Panel */}
                  <div
                    data-testid="main-upgrade-apply-card"
                    className="rounded-xl border border-border-subtle bg-surface-card p-4 space-y-4"
                  >
                    <div
                      role="radiogroup"
                      aria-label="Apply mode"
                      className="grid grid-cols-1 gap-2.5 sm:grid-cols-2"
                    >
                      <label
                        data-testid="apply-mode-direct"
                        className={`flex items-start gap-2.5 rounded-lg border p-3 transition-colors cursor-pointer ${
                          mainApplyMode === "direct"
                            ? "border-accent-primary bg-accent-primary/5"
                            : "border-border-subtle bg-surface-page hover:border-border-hover"
                        }`}
                      >
                        <input
                          type="radio"
                          name="main-apply-mode"
                          value="direct"
                          checked={mainApplyMode === "direct"}
                          disabled={isOperationInFlight}
                          onChange={() => setMainApplyMode("direct")}
                          className="mt-0.5 h-4 w-4 accent-accent-primary"
                        />
                        <span className="min-w-0 space-y-0.5">
                          <span className="block text-sm font-semibold text-text-primary">
                            Apply directly to main
                          </span>
                          <span className="block text-xs text-text-muted">
                            {runHealthGate
                              ? "Creates a backup, updates main, and runs Boot Check with automatic rollback."
                              : "Creates a backup and updates main without running Boot Check."}
                          </span>
                        </span>
                      </label>

                      <label
                        data-testid="apply-mode-sandbox"
                        className={`flex items-start gap-2.5 rounded-lg border p-3 transition-colors cursor-pointer ${
                          mainApplyMode === "sandbox"
                            ? "border-accent-primary bg-accent-primary/5"
                            : "border-border-subtle bg-surface-page hover:border-border-hover"
                        }`}
                      >
                        <input
                          type="radio"
                          name="main-apply-mode"
                          value="sandbox"
                          checked={mainApplyMode === "sandbox"}
                          disabled={isOperationInFlight}
                          onChange={() => setMainApplyMode("sandbox")}
                          className="mt-0.5 h-4 w-4 accent-accent-primary"
                        />
                        <span className="min-w-0 space-y-0.5">
                          <span className="block text-sm font-semibold text-text-primary">
                            Test in isolated sandbox first
                          </span>
                          <span className="block text-xs text-text-muted">
                            Creates a separate test branch and container on isolated ports before touching main.
                          </span>
                        </span>
                      </label>
                    </div>

                    {runningBranches.length > 0 && (
                      <div data-testid="main-sandbox-lock-warning">
                        <Banner
                          variant="warning"
                          title={
                            mainApplyMode === "direct"
                              ? "Running sandbox blocks the main update"
                              : "Running sandbox blocks a new test"
                          }
                          description={
                            mainApplyMode === "direct"
                              ? `Stop running sandbox ${runningBranches.join(", ")} before updating main.`
                              : `Stop running sandbox ${runningBranches.join(", ")} first — only 1 active test branch can run per server.`
                          }
                        />
                      </div>
                    )}
                    {runningBranches.length === 0 &&
                      mainApplyMode === "direct" &&
                      lockedOnlyBranches.length > 0 && (
                        <div data-testid="main-sandbox-lock-warning">
                          <Banner
                            variant="warning"
                            title="Locked branch worktree blocks the main update"
                            description={`The worktree of ${lockedOnlyBranches.join(", ")} is locked. Unlock it before updating main directly, or choose "Test in isolated sandbox first".`}
                          />
                        </div>
                      )}

                    {mainApplyMode === "sandbox" && isForwardMcUpgrade && (
                      <label className="flex items-start gap-2.5 text-xs text-text-secondary cursor-pointer rounded-lg border border-border-subtle bg-surface-muted p-3">
                        <input
                          type="checkbox"
                          id="upgrade-force-upgrade-world"
                          data-testid="force-upgrade-world-toggle"
                          checked={forceUpgradeWorld}
                          disabled={isOperationInFlight || isPreparing}
                          onChange={(e) => setForceUpgradeWorld(e.target.checked)}
                          className="mt-0.5 h-4 w-4 rounded border-border-default accent-accent-primary"
                        />
                        <span>
                          <span className="block font-semibold text-text-primary">
                            Verify all chunks upfront (--forceUpgrade)
                          </span>
                          <span className="block text-[11px] text-text-muted">
                            Converts every chunk on the isolated test copy before booting. Slower and uses extra disk space on large worlds.
                          </span>
                        </span>
                      </label>
                    )}

                    {upgrade.upgrade_branch && (
                      <div className="space-y-2.5 rounded-lg border border-border-subtle bg-surface-muted p-3">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="wrap-anywhere font-mono text-xs text-text-secondary">
                            Branch: {upgrade.upgrade_branch}
                          </span>
                          <div className="flex flex-wrap items-center gap-2">
                            {branchCtx && (
                              <Button
                                type="button"
                                data-testid="switch-to-upgrade-branch-btn"
                                size="sm"
                                variant="primary"
                                icon="terminal"
                                onClick={() => {
                                  branchCtx.setBranch(upgrade.upgrade_branch!);
                                  onClose();
                                }}
                              >
                                Switch to Branch &amp; Inspect
                              </Button>
                            )}
                            <Button
                              type="button"
                              data-testid="discard-upgrade-test-btn"
                              size="sm"
                              variant="danger"
                              icon="x"
                              loading={isDiscarding}
                              disabled={isOperationInFlight}
                              onClick={() => void handleDiscardTest()}
                            >
                              Discard Test
                            </Button>
                          </div>
                        </div>

                        {(runtime || upgrade.data_template_id) && (
                          <dl className="grid grid-cols-1 gap-2 sm:grid-cols-3 text-xs">
                            <div className="rounded-lg border border-border-subtle bg-surface-card p-2.5">
                              <dt className="text-[10px] uppercase text-text-muted">
                                World Clone
                              </dt>
                              <dd className="mt-0.5 font-mono text-[11px] break-all">
                                {runtime?.data_template_id ??
                                  upgrade.data_template_id ??
                                  "—"}
                              </dd>
                            </div>
                            <div className="rounded-lg border border-border-subtle bg-surface-card p-2.5">
                              <dt className="text-[10px] uppercase text-text-muted">
                                Container
                              </dt>
                              <dd className="mt-0.5 font-mono text-[11px] break-all">
                                {runtime?.container_name ?? "Not started"}
                              </dd>
                            </div>
                            <div className="rounded-lg border border-border-subtle bg-surface-card p-2.5">
                              <dt className="text-[10px] uppercase text-text-muted">
                                Ports
                              </dt>
                              <dd className="mt-0.5 font-mono text-[11px]">
                                {runtime
                                  ? `game ${runtime.port_set.game_port} · rcon ${runtime.port_set.rcon_port}`
                                  : "—"}
                              </dd>
                            </div>
                          </dl>
                        )}
                      </div>
                    )}

                    {prepareError && (
                      <div data-testid="upgrade-error-banner">
                        <Banner
                          variant="danger"
                          title={prepareError}
                          description={buildUpgradeRecoveryHint(prepareError)}
                        />
                      </div>
                    )}

                    <div className="flex flex-wrap items-center justify-end gap-2 pt-1 border-t border-border-subtle">
                      {mainApplyMode === "direct" ? (
                        <Button
                          type="button"
                          data-testid="apply-upgrade-live-btn"
                          variant="primary"
                          icon="download"
                          loading={isOperationInFlight}
                          disabled={
                            hasBlockers ||
                            isOperationInFlight ||
                            !allConflictsResolved ||
                            directApplyBlockedBranches.length > 0
                          }
                          title={
                            runningBranches.length > 0
                              ? `Stop running sandbox ${runningBranches.join(", ")} before updating main.`
                              : lockedOnlyBranches.length > 0
                                ? `Unlock the worktree of ${lockedOnlyBranches.join(", ")} before updating main directly.`
                                : undefined
                          }
                          onClick={() => void handleApply()}
                        >
                          {isApplying
                            ? "Starting update…"
                            : isOperationInFlight
                              ? "Updating version…"
                              : `${showDowngradeAdvisory ? "Downgrade" : "Update"} main to ${upgrade.target_mc}`}
                        </Button>
                      ) : (
                        <Button
                          type="button"
                          data-testid="prepare-upgrade-test-btn"
                          variant="primary"
                          icon="server"
                          loading={
                            isPreparing ||
                            (isOpRunning &&
                              trackedOperation?.type === "PREPARE_UPGRADE_TEST")
                          }
                          disabled={
                            hasBlockers ||
                            isOperationInFlight ||
                            !allConflictsResolved ||
                            runningBranches.length > 0
                          }
                          title={
                            runningBranches.length > 0
                              ? `Stop running sandbox ${runningBranches.join(", ")} first — only 1 active test branch can run per server.`
                              : undefined
                          }
                          onClick={() => void handlePrepareTest()}
                        >
                          {isPreparing ||
                          (isOpRunning &&
                            trackedOperation?.type === "PREPARE_UPGRADE_TEST")
                            ? "Preparing sandbox…"
                            : "Test in sandbox"}
                        </Button>
                      )}
                    </div>
                  </div>
                </div>
              ) : (
                <div
                  data-testid="branch-scoped-upgrade-card"
                  className="rounded-xl border border-border-subtle bg-surface-card p-4 space-y-3"
                >
                  <div>
                    <h4 className="text-sm font-bold text-text-primary">
                      {upgradeInPlace
                        ? `Update Branch "${upgrade.upgrade_branch ?? upgradeSourceBranch}" In-Place`
                        : `Stage & Update off "${upgradeSourceBranch}"`}
                    </h4>
                    <p className="text-xs text-text-muted">
                      {upgradeInPlace
                        ? "Downloads target files and commits directly onto this offline branch without touching main."
                        : `Creates a new upgrade-${upgrade.target_mc} branch off "${upgradeSourceBranch}" so the running branch stays untouched.`}
                    </p>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      type="button"
                      data-testid="apply-branch-upgrade-btn"
                      variant="primary"
                      icon="download"
                      loading={isOperationInFlight}
                      disabled={
                        hasBlockers || isOperationInFlight || !allConflictsResolved
                      }
                      onClick={() => void handleApply()}
                    >
                      {isApplying
                        ? "Starting branch update…"
                        : isOperationInFlight
                          ? "Updating branch…"
                          : upgradeInPlace
                            ? `Upgrade Branch "${upgrade.upgrade_branch ?? upgradeSourceBranch}"`
                            : "Stage & Upgrade on New Branch"}
                    </Button>
                    <Button
                      type="button"
                      data-testid="discard-upgrade-test-btn"
                      size="sm"
                      variant="danger"
                      icon="x"
                      loading={isDiscarding}
                      disabled={isOperationInFlight}
                      onClick={() => void handleDiscardTest()}
                    >
                      Discard Plan
                    </Button>
                  </div>
                </div>
              )}
            </div>
          ) : (
            <div className="rounded-xl border border-border-subtle bg-surface-card p-4 space-y-3">
              <div>
                <h4 className="text-sm font-bold text-text-primary">
                  Apply Version Change
                </h4>
                <p className="text-xs text-text-muted">
                  {runHealthGate
                    ? "Stops the server, creates a rollback backup, updates files around your worlds, and verifies startup with Boot Check."
                    : "Stops the server, creates a rollback backup, and updates files around your worlds (server stays stopped)."}
                </p>
              </div>
              <Button
                type="button"
                data-testid="apply-upgrade-live-btn"
                variant="primary"
                icon="download"
                loading={isOperationInFlight}
                disabled={
                  hasBlockers || isOperationInFlight || !allConflictsResolved
                }
                onClick={() => void handleApply()}
              >
                {isApplying
                  ? "Starting update…"
                  : isOperationInFlight
                    ? "Updating version…"
                    : `${showDowngradeAdvisory ? "Downgrade" : "Update"} ${serverName} to ${upgrade.target_mc}`}
              </Button>
            </div>
          )}
            </>}

          {notice && <Banner variant="info" title={notice} />}

          {/* Live Inline OperationStepper */}
          {(isOperationInFlight || trackedOperation) && (
            <div
              data-testid="upgrade-live-progress-card"
              className="rounded-xl border border-status-info-border bg-surface-muted p-4 space-y-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h4 className="text-xs font-bold uppercase tracking-wider text-text-primary">
                  {isOpRunning ? "Live Progress" : "Operation Progress"}
                </h4>
                {isOpRunning && (
                  <p className="text-xs text-text-secondary">
                    Closing this dialog leaves the operation running in background tasks.
                  </p>
                )}
                <div className="flex items-center gap-2 shrink-0">
                  {trackedOpId && (
                    <Button
                      type="button"
                      data-testid="open-operation-details-btn"
                      size="sm"
                      variant="secondary"
                      icon="activity"
                      onClick={() => {
                        useOperationStore.getState().openDetails(trackedOpId);
                        onClose();
                      }}
                    >
                      View Live Logs
                    </Button>
                  )}
                </div>
              </div>

              <OperationStepper
                steps={
                  trackedOperation?.steps && trackedOperation.steps.length > 0
                    ? trackedOperation.steps
                    : trackedOperation?.type === "PREPARE_UPGRADE_TEST"
                      ? DEFAULT_PREPARE_TEST_STEPS
                      : DEFAULT_UPGRADE_STEPS
                }
                currentStepId={trackedOperation?.current_step_id}
                nowMs={nowMs}
                operationStatus={trackedOperation?.status ?? "QUEUED"}
              />

              {combinedLogs.length > 0 && (
                <div className="rounded-lg border border-border-subtle bg-surface-card overflow-hidden">
                  <button
                    type="button"
                    onClick={() => setShowActivityLogs((prev) => !prev)}
                    className="flex w-full items-center justify-between px-3 py-2 text-[11px] font-semibold text-text-secondary hover:bg-surface-hover cursor-pointer"
                  >
                    <span>Activity Log ({combinedLogs.length})</span>
                    <Icon
                      name={showActivityLogs ? "chevron-up" : "chevron-down"}
                      size={12}
                    />
                  </button>
                  {showActivityLogs && (
                    <div
                      data-testid="upgrade-inline-log-tail"
                      className="max-h-36 overflow-y-auto border-t border-border-subtle p-2.5 font-mono text-[11px] text-text-secondary space-y-0.5"
                    >
                      {combinedLogs.map((line, idx) => (
                        <p key={idx} className="break-all">
                          {line}
                        </p>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {/* Error Banner + Recovery Actions */}
          {applyError && !rolledBack && (
            <div data-testid="upgrade-error-banner" className="space-y-2">
              <Banner
                variant="danger"
                title={applyError.message}
                description={buildUpgradeRecoveryHint(
                  applyError.message,
                  applyError.code,
                )}
              />
              {isConcurrencyConflictError(
                applyError.message,
                applyError.code,
              ) && (
                <Button
                  type="button"
                  data-testid="view-conflict-operation-btn"
                  size="sm"
                  variant="secondary"
                  icon="activity"
                  onClick={() =>
                    void handleViewLiveOperation(
                      extractOperationIdFromError(applyError),
                    )
                  }
                >
                  View Live Progress
                </Button>
              )}
              {isAwaitingConfirmationError(applyError.message) && (
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    data-testid="inline-confirm-prev-upgrade-btn"
                    size="sm"
                    variant="primary"
                    icon="check"
                    onClick={() => void handleUnblockConfirmPinned()}
                  >
                    Confirm Previous Update &amp; Retry
                  </Button>
                  {activePinnedUpgrade && (
                    <Button
                      type="button"
                      data-testid="inline-rollback-prev-upgrade-btn"
                      size="sm"
                      variant="danger"
                      icon="restart"
                      onClick={() => void handleUnblockRollbackPinned()}
                    >
                      Rollback Previous Upgrade
                    </Button>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* STEP 4: Dedicated Completion, Confirmation & Rollback Cards */}
      {effectiveStep === 4 && (
        <div className="space-y-4">
          {isPrepareTestFailed ? (
            <div
              data-testid="upgrade-sandbox-failed-card"
              role="alert"
              className="space-y-4"
            >
              <div className="notice-danger space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2 text-status-danger">
                    <Icon name="alert" size={18} />
                    <h4 className="text-sm font-bold">Sandbox test failed</h4>
                  </div>
                  <span
                    data-testid="upgrade-outcome-badge"
                    className="inline-flex items-center rounded-full border border-status-danger-border bg-surface-card px-2 py-0.5 text-[10px] font-semibold text-status-danger"
                  >
                    Failed
                  </span>
                </div>
                <p className="text-xs text-text-secondary">
                  {upgrade?.upgrade_branch
                    ? `Branch "${upgrade.upgrade_branch}" was staged, but starting the isolated test server failed.`
                    : "Preparing the isolated sandbox test failed."}
                </p>
                {(prepareError ||
                  upgrade?.error_message ||
                  trackedOperation?.error_message) && (
                  <p className="font-mono text-[11px] text-status-danger break-words">
                    {upgrade?.error_code || trackedOperation?.failure_code
                      ? `${upgrade?.error_code || trackedOperation?.failure_code} — `
                      : ""}
                    {prepareError ||
                      upgrade?.error_message ||
                      trackedOperation?.error_message}
                  </p>
                )}
                <div className="flex flex-wrap items-center justify-end gap-2 pt-1">
                  {upgrade?.upgrade_branch && (
                    <Button
                      type="button"
                      data-testid="sandbox-failed-switch-branch-btn"
                      size="sm"
                      variant="secondary"
                      icon="terminal"
                      onClick={() => {
                        const targetBranch = upgrade.upgrade_branch;
                        if (!targetBranch) return;
                        branchCtx?.setBranch(targetBranch);
                        onClose();
                        navigate(
                          `/servers/${serverId}/console?branch=${encodeURIComponent(targetBranch)}`,
                        );
                      }}
                    >
                      Switch to Branch &amp; Inspect
                    </Button>
                  )}
                  {upgrade?.upgrade_branch && (
                    <Button
                      type="button"
                      data-testid="sandbox-failed-discard-btn"
                      size="sm"
                      variant="danger"
                      icon="x"
                      loading={isDiscarding}
                      onClick={() => {
                        void handleDiscardTest().then(() => {
                          setActiveOperationId(null);
                        });
                      }}
                    >
                      Discard Test
                    </Button>
                  )}
                  <Button
                    type="button"
                    data-testid="sandbox-failed-back-btn"
                    size="sm"
                    variant="primary"
                    icon="restart"
                    onClick={() => {
                      setActiveOperationId(null);
                      setPrepareError(null);
                      setStep(3);
                    }}
                  >
                    Back to Apply
                  </Button>
                </div>
              </div>

              {trackedOperation && (
                <div className="rounded-xl border border-border-subtle bg-surface-muted p-4 space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h4 className="text-xs font-bold uppercase tracking-wider text-text-primary">
                      Operation Summary
                    </h4>
                    {trackedOpId && (
                      <Button
                        type="button"
                        size="sm"
                        variant="secondary"
                        icon="activity"
                        onClick={() => {
                          useOperationStore.getState().openDetails(trackedOpId);
                          onClose();
                        }}
                      >
                        View Logs
                      </Button>
                    )}
                  </div>
                  <OperationStepper
                    steps={
                      trackedOperation.steps && trackedOperation.steps.length > 0
                        ? trackedOperation.steps
                        : DEFAULT_PREPARE_TEST_STEPS
                    }
                    currentStepId={trackedOperation.current_step_id}
                    nowMs={nowMs}
                    operationStatus={trackedOperation.status}
                  />
                  {combinedLogs.length > 0 && (
                    <div className="rounded-lg border border-border-subtle bg-surface-card overflow-hidden">
                      <button
                        type="button"
                        onClick={() => setShowActivityLogs((prev) => !prev)}
                        className="flex w-full items-center justify-between px-3 py-2 text-[11px] font-semibold text-text-secondary hover:bg-surface-hover cursor-pointer"
                      >
                        <span>Activity Log ({combinedLogs.length})</span>
                        <Icon
                          name={showActivityLogs ? "chevron-up" : "chevron-down"}
                          size={12}
                        />
                      </button>
                      {showActivityLogs && (
                        <div className="max-h-36 overflow-y-auto border-t border-border-subtle p-2.5 font-mono text-[11px] text-text-secondary space-y-0.5">
                          {combinedLogs.map((line, idx) => (
                            <div key={idx} className="break-all">
                              {line}
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          ) : applyResult?.status === "active_pinned" && !rolledBack ? (
            (() => {
              const pinnedWarnings =
                applyResult.matrix?.health_gate_warnings ??
                outcomeChecks
                  .filter((c) => c.status === "warned" && c.detail)
                  .map((c) => String(c.detail));
              const hasWarning = pinnedWarnings.length > 0;
              return (
                <div
                  data-testid="upgrade-pinned-confirmation-card"
                  className="space-y-4"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="inline-flex items-center rounded-full border border-status-success-border bg-status-success-bg px-2.5 py-0.5 text-[11px] font-semibold text-status-success">
                      Waiting for Confirmation
                    </span>
                    {hasWarning && (
                      <span
                        data-testid="wizard-network-warning-badge"
                        className="inline-flex items-center rounded-full border border-status-warning-border bg-status-warning-bg px-2.5 py-0.5 text-[11px] font-semibold text-status-warning"
                      >
                        Public Network Warning
                      </span>
                    )}
                  </div>
                  <Banner
                    variant="success"
                    title={
                      applyResult.health_gate_passed === false
                        ? "Version Updated — Rollback Backup Pinned"
                        : applyResult.health_gate_passed === null
                          ? "Version Updated (Boot Check Skipped) — Rollback Backup Pinned"
                          : "Boot Check Passed — Rollback Backup Pinned"
                    }
                    description={`Running MC ${applyResult.target_mc} (${formatLoaderName(applyResult.target_loader_id)} ${applyResult.target_loader_version}). Keep this version or roll back to ${applyResult.source_mc || currentMc || "the previous version"}.`}
                  />
                  {hasWarning && (
                    <div data-testid="wizard-health-warning-banner">
                      <Banner
                        variant="warning"
                        title="Public network unreachable"
                        description={pinnedWarnings.join(" ")}
                      />
                    </div>
                  )}
                  {outcomeChecks.length > 0 && (
                    <div className="space-y-1.5">
                      <p className="text-[11px] font-semibold uppercase tracking-wider text-text-muted">
                        Boot Check Checks
                      </p>
                      <HealthGateChecklist checks={outcomeChecks} parentTerminal />
                    </div>
                  )}
                  {notice && <Banner variant="info" title={notice} />}
                  {applyError && (
                    <Banner variant="danger" title={applyError.message} />
                  )}
                </div>
              );
            })()
          ) : applyResult?.status === "confirmed" ? (
            <div data-testid="upgrade-complete-card" className="space-y-4">
              <Banner
                variant="success"
                title="Version updated"
                description={`Updated to MC ${applyResult.target_mc} (${formatLoaderName(applyResult.target_loader_id)} ${applyResult.target_loader_version}).`}
              />
              <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2 text-sm">
                <div className="rounded-xl border border-border-subtle bg-surface-page p-3.5">
                  <dt className="text-[11px] uppercase tracking-wider text-text-muted">
                    Target Runtime
                  </dt>
                  <dd className="mt-1 flex flex-wrap items-center gap-2 font-semibold text-text-primary">
                    <span>MC {applyResult.target_mc}</span>
                    <LoaderBadge loader={applyResult.target_loader_id} />
                    <span className="font-mono text-xs text-text-secondary">
                      {formatLoaderName(applyResult.target_loader_id)}{" "}
                      {applyResult.target_loader_version}
                    </span>
                  </dd>
                </div>
                {applyResult.upgrade_branch && (
                  <div className="rounded-xl border border-border-subtle bg-surface-page p-3.5">
                    <dt className="text-[11px] uppercase tracking-wider text-text-muted">
                      Branch
                    </dt>
                    <dd className="mt-1 font-mono text-xs font-semibold text-text-primary">
                      {applyResult.upgrade_branch}
                    </dd>
                  </div>
                )}
              </dl>
              {notice && <Banner variant="info" title={notice} />}
              {applyError && (
                <Banner variant="danger" title={applyError.message} />
              )}
            </div>
          ) : (
            <div
              data-testid="upgrade-auto-rollback-alert"
              role="alert"
              className="notice-danger space-y-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-status-danger">
                  <Icon name="alert" size={18} />
                  <h4 className="text-sm font-bold">
                    {rollbackWasManual
                      ? "Version rolled back"
                      : failedOnly
                        ? "Version change failed"
                        : "Boot Check failed — server restored"}
                  </h4>
                </div>
                <span
                  data-testid="upgrade-outcome-badge"
                  className="inline-flex items-center rounded-full border border-status-danger-border bg-surface-card px-2 py-0.5 text-[10px] font-semibold text-status-danger"
                >
                  {rollbackWasManual
                    ? "Rolled Back"
                    : failedOnly
                      ? "Failed"
                      : "Rolled Back Automatically"}
                </span>
              </div>
              <p className="text-xs text-text-secondary">
                {rollbackWasManual
                  ? `Restored to ${outcomeRecord?.source_mc || currentMc || "the previous version"}.`
                  : failedOnly
                    ? "No unverified changes remain active."
                    : `Restored to ${outcomeRecord?.source_mc || currentMc || "the previous version"} safely.`}
              </p>
              {!rollbackWasManual && outcomeFailureMessage && (
                <p className="font-mono text-[11px] text-status-danger break-words">
                  {outcomeFailureCode ? `${outcomeFailureCode} — ` : ""}
                  {outcomeFailureMessage}
                </p>
              )}
              {outcomeChecks.length > 0 && !rollbackWasManual && (
                <div className="space-y-1.5 pt-1">
                  <p className="text-[11px] font-semibold uppercase tracking-wider text-text-muted">
                    Boot Check Checks
                  </p>
                  <HealthGateChecklist checks={outcomeChecks} parentTerminal />
                </div>
              )}
              <div className="flex flex-wrap items-center justify-end gap-2 pt-1">
                <Button
                  type="button"
                  data-testid="outcome-dismiss-btn"
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    const targetId = (outcomeRecord ?? upgrade)?.id;
                    if (targetId) {
                      writeDismissedUpgradeOutcomeId(targetId);
                      setDismissedOutcomeKeys((prev) => {
                        const next = new Set(prev);
                        next.add(targetId);
                        return next;
                      });
                    }
                    setApplyResult(null);
                    setApplyError(null);
                    handleStartFresh(true);
                  }}
                >
                  Dismiss
                </Button>
                <Button
                  type="button"
                  data-testid="outcome-try-again-btn"
                  size="sm"
                  variant="primary"
                  icon="restart"
                  onClick={() => {
                    const targetId = (outcomeRecord ?? upgrade)?.id;
                    if (targetId) {
                      writeDismissedUpgradeOutcomeId(targetId);
                      setDismissedOutcomeKeys((prev) => {
                        const next = new Set(prev);
                        next.add(targetId);
                        return next;
                      });
                    }
                    setApplyResult(null);
                    setApplyError(null);
                    handleStartFresh(true);
                  }}
                >
                  Try Again
                </Button>
              </div>
            </div>
          )}
        </div>
      )}
    </LifecycleWizardModal>
  );
}

export function SafeUpgradeWizardModal(props: SafeUpgradeWizardModalProps) {
  const { isWindowsDeferred } = useDeploymentProfile();
  if (!props.isOpen) return null;
  if (isWindowsDeferred) {
    return (
      <Modal open onClose={props.onClose} title="Change Version" size="md">
        <div className="space-y-4">
          <WindowsDeferredLockedNotice
            feature="Change Version"
            testId="safe-upgrade-windows-locked"
          />
          <div className="flex justify-end">
            <Button type="button" variant="secondary" onClick={props.onClose}>
              Close
            </Button>
          </div>
        </div>
      </Modal>
    );
  }
  return <SafeUpgradeWizardModalInner key={props.serverId} {...props} />;
}

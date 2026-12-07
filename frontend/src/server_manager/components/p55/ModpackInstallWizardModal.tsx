import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { QueryClientContext } from "@tanstack/react-query";
import { Banner } from "@/components/ui/Banner";
import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import { OperationStepper } from "@/operations/components/OperationStepper";
import { useOperationPoller } from "@/operations/hooks/useOperationPoller";
import { isOperationTerminalStatus } from "@/operations/hooks/useServerActiveOperation";
import { useOperationStore } from "@/operations/stores/operationStore";
import type { OperationDetail, OperationStep } from "@/operations/types";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { createAuthenticatedApi, ApiError } from "@/services/api";
import { invalidateServerMutationQueries } from "@/services/queryClient";
import type {
  ManualDownloadBlockerItem,
  ModpackInspectResponse,
  ModpackInstallResponse,
  ServerMode,
} from "@/server_manager/types";
import { AdvancedOptionsDisclosure } from "./AdvancedOptionsDisclosure";
import { LifecycleWizardModal, type WizardStepDefinition } from "./LifecycleWizardModal";
import {
  ManualBlockerUploadList,
  getManualBlockerKey,
} from "./ManualBlockerUploadList";
import { TargetContextBanner } from "./TargetContextBanner";
import {
  ModpackSourcePicker,
  type ModpackSourceSelection,
} from "./ModpackSourcePicker";

export interface InitialModrinthModpackVersion {
  projectId: string;
  versionId: string;
  title: string;
  versionNumber?: string;
}

export interface ModpackInstallWizardModalProps {
  serverId: string;
  branch?: string;
  isOpen: boolean;
  onClose: () => void;
  onInstalled?: (result: ModpackInstallResponse) => void;
  initialStagedPackId?: string | null;
  initialFormat?: "auto" | "mrpack" | "curseforge";
  initialFile?: File | null;
  initialModrinthVersion?: InitialModrinthModpackVersion | null;
  serverStatus?: string | null;
  serverMode?: ServerMode;
}

type ModpackFormat = "auto" | "mrpack" | "curseforge";
type InspectFileTab = "mods" | "overrides" | "client" | "warnings";

const MODPACK_WIZARD_STEPS: WizardStepDefinition[] = [
  { step: 1, label: "Upload" },
  { step: 2, label: "Review" },
  { step: 3, label: "Install" },
  { step: 4, label: "Done" },
];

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

const DEFAULT_MODPACK_STEPS: OperationStep[] = [
  buildDefaultStep("PREPARE_PLAN", 0),
  buildDefaultStep("DOWNLOAD_MODS", 1),
  buildDefaultStep("FILTER_AND_RESCUE", 2),
  buildDefaultStep("PREPARE_LOADER", 3),
  buildDefaultStep("APPLY_AND_COMMIT", 4),
  buildDefaultStep("FINALIZE", 5),
];

function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value >= 10 ? 1 : 2)} ${units[unit]}`;
}

function detailText(detail: ApiError["detail"]): string | null {
  if (!detail) return null;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.join("; ");
  return JSON.stringify(detail);
}

function formatLabel(source: string): string {
  if (source === "modrinth") return "Modrinth (.mrpack)";
  if (source === "curseforge") return "CurseForge (.zip)";
  return source;
}

const LOADER_DISPLAY_NAMES: Record<string, string> = {
  fabric: "Fabric",
  forge: "Forge",
  neoforge: "NeoForge",
  quilt: "Quilt",
  paper: "Paper",
  purpur: "Purpur",
  vanilla: "Vanilla",
};

function formatLoaderDisplayName(loader: string | null | undefined): string {
  const norm = (loader ?? "").trim().toLowerCase();
  return LOADER_DISPLAY_NAMES[norm] ?? (loader || "Unknown");
}

function formatRuntimeLabel(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return trimmed;
  const [loader, ...rest] = trimmed.split(/\s+/);
  const prettyLoader = LOADER_DISPLAY_NAMES[loader.toLowerCase()] ?? loader;
  return rest.length > 0 ? `${prettyLoader} ${rest.join(" ")}` : prettyLoader;
}

function parseClientHeavyWarning(
  warnings: string[] | undefined,
): { skipped: number; total: number } | null {
  for (const warning of warnings ?? []) {
    const match = /^client_heavy_modpack_detected:(\d+)\/(\d+)$/.exec(warning);
    if (match) {
      return { skipped: Number(match[1]), total: Number(match[2]) };
    }
  }
  return null;
}

interface ModpackReplaceWarningInfo {
  existingTarget: string | null;
  versionChange: { from: string; to: string } | null;
  worldBackupRecommended: boolean;
}

const STRUCTURED_WARNING_PREFIXES = [
  "client_heavy_modpack_detected:",
  "existing_modpack_will_be_replaced:",
  "mc_loader_version_change:",
  "existing_world_backup_recommended",
];

function isStructuredWarning(warning: string): boolean {
  return STRUCTURED_WARNING_PREFIXES.some(
    (prefix) => warning === prefix || warning.startsWith(prefix),
  );
}

function parseReplaceModpackWarnings(
  warnings: string[] | undefined,
): ModpackReplaceWarningInfo | null {
  let existingTarget: string | null = null;
  let versionChange: { from: string; to: string } | null = null;
  let worldBackupRecommended = false;

  for (const warning of warnings ?? []) {
    if (warning.startsWith("existing_modpack_will_be_replaced:")) {
      const value = warning.slice("existing_modpack_will_be_replaced:".length).trim();
      if (value) existingTarget = value;
    } else if (warning.startsWith("mc_loader_version_change:")) {
      const value = warning.slice("mc_loader_version_change:".length).trim();
      const parts = value.split("->");
      if (parts.length === 2) {
        versionChange = {
          from: formatRuntimeLabel(parts[0]),
          to: formatRuntimeLabel(parts[1]),
        };
      }
    } else if (warning === "existing_world_backup_recommended") {
      worldBackupRecommended = true;
    }
  }

  if (!existingTarget && !versionChange && !worldBackupRecommended) {
    return null;
  }
  return { existingTarget, versionChange, worldBackupRecommended };
}

function extractBytecodeWarnings(warnings: string[] | undefined): string[] {
  return (warnings ?? []).filter((w) =>
    /java|bytecode|class_version|unsupportedclassversion/i.test(w),
  );
}

function extractDowngradeWarnings(warnings: string[] | undefined): string[] {
  return (warnings ?? []).filter((w) => /downgrade/i.test(w));
}

function InspectErrorCallout({
  error,
  onDismiss,
}: {
  error: ApiError;
  onDismiss: () => void;
}) {
  const detail = detailText(error.detail);

  if (error.status === 409 && error.code === "CURSEFORGE_API_KEY_MISSING") {
    return (
      <div data-testid="curseforge-key-missing-alert">
        <Banner
          variant="warning"
          title="CurseForge API key required"
          description="Add a CurseForge API key in Panel Settings, then upload this pack again."
          action={
            <Link
              to="/settings?tab=integrations"
              className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover"
            >
              <Icon name="lock" size={13} />
              Configure CurseForge API Key
            </Link>
          }
          onDismiss={onDismiss}
        />
      </div>
    );
  }

  if (error.code === "UNSUPPORTED_FORGE_VERSION") {
    return (
      <Banner
        variant="danger"
        title="Forge version not supported"
        description="Forge is supported on Minecraft 1.17.1–1.20.1. Use NeoForge for 1.20.2+."
        onDismiss={onDismiss}
      />
    );
  }

  if (
    error.code === "HOSTILE_EXECUTABLE_REJECTED" ||
    error.code === "UNTRUSTED_DOWNLOAD_HOST" ||
    error.code === "MODPACK_FORMAT_INVALID"
  ) {
    return (
      <Banner
        variant="danger"
        title={error.message}
        description={
          detail ? (
            <span className="font-mono text-[11px] break-all">{detail}</span>
          ) : undefined
        }
        onDismiss={onDismiss}
      />
    );
  }

  return (
    <Banner
      variant="danger"
      title={error.message || "Modpack inspection failed"}
      description={detail ?? undefined}
      onDismiss={onDismiss}
    />
  );
}

function ModpackInstallWizardModalInner({
  serverId,
  branch,
  onClose,
  onInstalled,
  initialFormat = "auto",
  initialFile = null,
  initialModrinthVersion = null,
  serverStatus: serverStatusProp,
  serverMode: serverModeProp,
}: ModpackInstallWizardModalProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const navigate = useNavigate();
  const queryClient = useContext(QueryClientContext);
  const branchCtx = useServerBranchContext();

  const effectiveBranch =
    branch ?? (branchCtx?.gitBacked ? branchCtx.branch : undefined);
  const isGitBacked = Boolean(branchCtx?.gitBacked);

  const [fetchedServerStatus, setFetchedServerStatus] = useState<string | null>(
    null,
  );
  const [fetchedServerMode, setFetchedServerMode] = useState<ServerMode | null>(
    null,
  );
  const effectiveServerStatus = serverStatusProp ?? fetchedServerStatus;
  const effectiveMode: ServerMode =
    serverModeProp ?? fetchedServerMode ?? (isGitBacked ? "advanced" : "simple");

  useEffect(() => {
    if (
      (serverStatusProp !== undefined && serverModeProp !== undefined) ||
      typeof api.getServer !== "function" ||
      !serverId
    ) {
      return;
    }
    let cancelled = false;
    void Promise.resolve(api.getServer(serverId))
      .then((srv) => {
        if (cancelled || !srv) return;
        if (serverStatusProp === undefined) {
          setFetchedServerStatus(srv.status ?? null);
        }
        if (serverModeProp === undefined && srv.mode) {
          setFetchedServerMode(srv.mode);
        }
      })
      .catch(() => {
        // Best-effort server metadata fetch
      });
    return () => {
      cancelled = true;
    };
  }, [api, serverId, serverStatusProp, serverModeProp]);

  const [file, setFile] = useState<File | null>(initialFile);
  const autoInspectedFileRef = useRef<File | null>(null);
  const autoInspectedModrinthRef = useRef<string | null>(null);
  const [inspectingModrinthTitle, setInspectingModrinthTitle] = useState<string | null>(null);
  const [selectedModrinthVersionId, setSelectedModrinthVersionId] = useState<string | null>(
    initialModrinthVersion?.versionId ?? null,
  );
  const inspectAbortRef = useRef<AbortController | null>(null);
  const [format, setFormat] = useState<ModpackFormat>(initialFormat);
  const [includeOptional, setIncludeOptional] = useState(false);
  const optionalTouchedRef = useRef(false);
  const [isInspecting, setIsInspecting] = useState(false);
  const [uploadPercent, setUploadPercent] = useState<number | null>(null);
  const [inspectError, setInspectError] = useState<ApiError | null>(null);
  const [inspection, setInspection] = useState<ModpackInspectResponse | null>(
    null,
  );
  const [resolvedBlockers, setResolvedBlockers] = useState<
    Record<string, boolean>
  >({});

  // Step 2 UI state
  const [inspectDetailsOpen, setInspectDetailsOpen] = useState(false);
  const [inspectTab, setInspectTab] = useState<InspectFileTab>("mods");
  const [buildLec, setBuildLec] = useState(false);
  const [timeoutSeconds, setTimeoutSeconds] = useState<number | null>(null);
  const [excludedPaths, setExcludedPaths] = useState<string[]>([]);
  const [modFilter, setModFilter] = useState("");

  // Two-click Stop & Install confirmation state (Simple Mode running server)
  const [confirmStopArm, setConfirmStopArm] = useState(false);
  const [isStoppingServer, setIsStoppingServer] = useState(false);
  const stopArmTimerRef = useRef<number | null>(null);

  // Step 3 & 4 execution state
  const [isSubmittingInstall, setIsSubmittingInstall] = useState(false);
  const [isCancelling, setIsCancelling] = useState(false);
  const [installError, setInstallError] = useState<string | null>(null);
  const [installResult, setInstallResult] =
    useState<ModpackInstallResponse | null>(null);
  const [activeOperationId, setActiveOperationId] = useState<string | null>(
    null,
  );
  const [showActivityLogs, setShowActivityLogs] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const pendingAsyncBaseRef = useRef<ModpackInstallResponse | null>(null);
  const handledTerminalOpRef = useRef<string | null>(null);

  const [isStartingAfterInstall, setIsStartingAfterInstall] = useState(false);
  const [postInstallError, setPostInstallError] = useState<string | null>(null);

  const activeDrawerId = useOperationStore((s) => s.activeDrawerId);
  const setOperation = useOperationStore((s) => s.setOperation);
  const activeOperation = useOperationStore((s) =>
    activeOperationId ? s.operations[activeOperationId] : undefined,
  );
  const activeOperationLogs = useOperationStore((s) =>
    activeOperationId ? s.logs[activeOperationId] : undefined,
  );
  const prevDrawerIdRef = useRef<string | null>(activeDrawerId);
  const handedOffToDrawerRef = useRef(false);

  // Close wizard if OperationDrawer opens externally from TopBar
  useEffect(() => {
    const prev = prevDrawerIdRef.current;
    prevDrawerIdRef.current = activeDrawerId;
    if (!prev && activeDrawerId) {
      if (handedOffToDrawerRef.current) {
        handedOffToDrawerRef.current = false;
        return;
      }
      onClose();
    }
  }, [activeDrawerId, onClose]);

  // Cleanup timers and aborts on unmount
  useEffect(() => {
    return () => {
      inspectAbortRef.current?.abort();
      if (stopArmTimerRef.current !== null) {
        window.clearTimeout(stopArmTimerRef.current);
      }
    };
  }, []);

  // Auto-reset two-click "Sure?" on Escape
  useEffect(() => {
    if (!confirmStopArm) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        setConfirmStopArm(false);
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [confirmStopArm]);

  useEffect(() => {
    if (typeof api.getServerP55Settings !== "function" || !serverId) return;
    let cancelled = false;
    void Promise.resolve(api.getServerP55Settings(serverId))
      .then((settings) => {
        if (!cancelled && settings && !optionalTouchedRef.current) {
          setIncludeOptional(Boolean(settings.install_optional_server_files));
        }
      })
      .catch(() => {
        // Keep false default if settings cannot be fetched.
      });
    return () => {
      cancelled = true;
    };
  }, [api, serverId]);

  const isActiveOpTerminal = Boolean(
    activeOperation && isOperationTerminalStatus(activeOperation.status),
  );
  const isActiveOpRunning = Boolean(
    activeOperationId && !isActiveOpTerminal,
  );

  // Single reference-counted poller (Wave 4) — zero duplicate polling loops
  useOperationPoller(activeOperationId, Boolean(activeOperationId) && !isActiveOpTerminal);

  // Live 1s elapsed timer while operation is running
  useEffect(() => {
    if (!isActiveOpRunning) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [isActiveOpRunning]);

  const plan = inspection?.plan ?? null;
  const blockers = plan?.manual_blockers ?? [];
  const clientHeavyInfo = parseClientHeavyWarning(plan?.warnings);
  const replaceWarningInfo = parseReplaceModpackWarnings(plan?.warnings);
  const bytecodeWarnings = useMemo(
    () => extractBytecodeWarnings(plan?.warnings),
    [plan?.warnings],
  );
  const downgradeWarnings = useMemo(
    () => extractDowngradeWarnings(plan?.warnings),
    [plan?.warnings],
  );
  const displayWarnings = useMemo(
    () => (plan?.warnings ?? []).filter((w) => !isStructuredWarning(w)),
    [plan?.warnings],
  );

  // React to terminal operation state from useOperationStore
  useEffect(() => {
    if (!activeOperationId || !activeOperation) return;
    if (!isOperationTerminalStatus(activeOperation.status)) return;
    if (handledTerminalOpRef.current === activeOperationId) return;
    handledTerminalOpRef.current = activeOperationId;
    let cancelled = false;

    queueMicrotask(() => {
      if (cancelled) return;
      if (activeOperation.status === "COMPLETED") {
        const base = pendingAsyncBaseRef.current;
        const downloadStep = activeOperation.steps?.find(
          (s) => s.step_id === "DOWNLOAD_MODS" || s.step_id === "INSTALL_MODPACK",
        );
        const stepTotal =
          downloadStep?.context?.total_files ?? downloadStep?.context?.total;
        const metaCommit =
          typeof activeOperation.metadata?.commit_sha === "string"
            ? activeOperation.metadata.commit_sha
            : null;
        const completedResult: ModpackInstallResponse = {
          server_id: base?.server_id ?? serverId,
          upgrade_id: base?.upgrade_id ?? inspection?.staged_pack_id ?? "",
          status: "confirmed",
          mc_version: base?.mc_version ?? inspection?.mc_version ?? "",
          loader_id: base?.loader_id ?? inspection?.loader_id ?? "",
          loader_version:
            base?.loader_version ?? inspection?.loader_version ?? "",
          lec_key: base?.lec_key ?? null,
          files_installed:
            typeof stepTotal === "number"
              ? stepTotal
              : Math.max(0, (plan?.files.length ?? 0) - excludedPaths.length),
          base_overrides_count: plan?.overrides.length ?? 0,
          commit_sha: metaCommit ?? base?.commit_sha ?? null,
          operation_id: activeOperationId,
        };
        pendingAsyncBaseRef.current = null;
        setIsSubmittingInstall(false);
        setIsCancelling(false);
        setInstallResult(completedResult);
        if (queryClient) {
          void invalidateServerMutationQueries(
            queryClient,
            serverId,
            effectiveBranch,
          );
        }
        onInstalled?.(completedResult);
      } else {
        // Failure / Cancelled / Timed Out: DO NOT clear activeOperationId or wipe logs!
        pendingAsyncBaseRef.current = null;
        setIsSubmittingInstall(false);
        setIsCancelling(false);
        setShowActivityLogs(true);
        setInstallError(
          activeOperation.error_message ||
            (activeOperation.status === "CANCELLED"
              ? "Modpack installation was cancelled."
              : activeOperation.status === "TIMED_OUT"
                ? "Modpack installation timed out."
                : "Modpack installation failed."),
        );
        if (queryClient) {
          void invalidateServerMutationQueries(
            queryClient,
            serverId,
            effectiveBranch,
          );
        }
      }
    });

    return () => {
      cancelled = true;
    };
  }, [
    activeOperation,
    activeOperationId,
    effectiveBranch,
    excludedPaths.length,
    inspection,
    onInstalled,
    plan?.files.length,
    plan?.overrides.length,
    queryClient,
    serverId,
  ]);

  const unresolvedBlockers = blockers.filter(
    (b) => !b.resolved && !resolvedBlockers[getManualBlockerKey(b)],
  );
  const hasUnresolvedBlockers =
    inspection?.has_unresolved_blockers === true &&
    unresolvedBlockers.length > 0;

  const isMainProtectedBlocker =
    effectiveMode === "advanced" &&
    isGitBacked &&
    (!effectiveBranch || effectiveBranch === "main");

  const isSimpleServerRunning =
    effectiveMode === "simple" &&
    (effectiveServerStatus === "running" ||
      effectiveServerStatus === "starting");

  async function handleInspect(overrideFile?: File) {
    const targetFile = overrideFile ?? file;
    if (!targetFile || typeof api.inspectModpack !== "function") return;
    inspectAbortRef.current?.abort();
    const controller = new AbortController();
    inspectAbortRef.current = controller;

    setIsInspecting(true);
    setUploadPercent(0);
    setInspectError(null);
    try {
      const response = await api.inspectModpack(serverId, targetFile, {
        format,
        install_optional_server_files: includeOptional,
        ...(effectiveBranch ? { branch: effectiveBranch } : {}),
        onUploadProgress: (pct) => setUploadPercent(pct),
        signal: controller.signal,
      });
      setInspection(response);
      setResolvedBlockers({});
      setExcludedPaths([]);
      setModFilter("");
      setInspectDetailsOpen(false);
      setInstallResult(null);
      setInstallError(null);
      pendingAsyncBaseRef.current = null;
      handledTerminalOpRef.current = null;
      setActiveOperationId(null);
    } catch (error) {
      if (error instanceof ApiError && error.code === "ABORTED") {
        // User cancelled upload cleanly
      } else if (error instanceof ApiError) {
        setInspectError(error);
      } else {
        setInspectError(
          new ApiError(
            0,
            "UNKNOWN",
            error instanceof Error ? error.message : "Inspection failed",
          ),
        );
      }
    } finally {
      if (inspectAbortRef.current === controller) {
        inspectAbortRef.current = null;
      }
      setIsInspecting(false);
      setUploadPercent(null);
    }
  }

  async function handleInspectModrinth(target: {
    projectId: string;
    versionId: string;
    title: string;
  }) {
    if (typeof api.inspectModpack !== "function") return;
    inspectAbortRef.current?.abort();
    const controller = new AbortController();
    inspectAbortRef.current = controller;

    setSelectedModrinthVersionId(target.versionId);
    setInspectingModrinthTitle(target.title);
    setIsInspecting(true);
    setUploadPercent(null);
    setInspectError(null);
    try {
      const response = await api.inspectModpack(
        serverId,
        {
          modrinthVersionId: target.versionId,
          modrinthProjectId: target.projectId,
        },
        {
          install_optional_server_files: includeOptional,
          ...(effectiveBranch ? { branch: effectiveBranch } : {}),
          signal: controller.signal,
        },
      );
      setInspection(response);
      setResolvedBlockers({});
      setExcludedPaths([]);
      setModFilter("");
      setInspectDetailsOpen(false);
      setInstallResult(null);
      setInstallError(null);
      pendingAsyncBaseRef.current = null;
      handledTerminalOpRef.current = null;
      setActiveOperationId(null);
    } catch (error) {
      if (error instanceof ApiError && error.code === "ABORTED") {
        // User cancelled cleanly
      } else if (error instanceof ApiError) {
        setInspectError(error);
      } else {
        setInspectError(
          new ApiError(
            0,
            "UNKNOWN",
            error instanceof Error ? error.message : "Inspection failed",
          ),
        );
      }
    } finally {
      if (inspectAbortRef.current === controller) {
        inspectAbortRef.current = null;
      }
      setIsInspecting(false);
      setInspectingModrinthTitle(null);
    }
  }

  useEffect(() => {
    if (!initialFile || autoInspectedFileRef.current === initialFile) return;
    autoInspectedFileRef.current = initialFile;
    setFile(initialFile);
    void handleInspect(initialFile);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialFile]);

  useEffect(() => {
    if (
      !initialModrinthVersion ||
      autoInspectedModrinthRef.current === initialModrinthVersion.versionId
    ) {
      return;
    }
    autoInspectedModrinthRef.current = initialModrinthVersion.versionId;
    void handleInspectModrinth(initialModrinthVersion);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialModrinthVersion]);

  function handleSourceSelected(selection: ModpackSourceSelection) {
    if (selection.source === "modrinth") {
      void handleInspectModrinth({
        projectId: selection.projectId,
        versionId: selection.versionId,
        title: selection.title,
      });
      return;
    }
    setFile(selection.file);
    if (selection.trigger === "drop") {
      void handleInspect(selection.file);
    }
  }

  async function handleManualUpload(
    blocker: ManualDownloadBlockerItem,
    uploadedFile: File,
  ) {
    if (!inspection || typeof api.resolveUpgradeManualUpload !== "function") {
      return;
    }
    const key = getManualBlockerKey(blocker);
    const upgraded = await api.resolveUpgradeManualUpload(
      serverId,
      inspection.staged_pack_id,
      uploadedFile,
      { file_id: blocker.file_id, path: blocker.path },
    );

    // Functional state updates prevent stale-closure bugs during multi-file drops
    setResolvedBlockers((prev) => {
      const nextResolved = { ...prev, [key]: true };
      if (upgraded.manual_blockers) {
        setInspection((prevInsp) => {
          if (!prevInsp) return prevInsp;
          return {
            ...prevInsp,
            plan: {
              ...prevInsp.plan,
              manual_blockers: upgraded.manual_blockers ?? prevInsp.plan.manual_blockers,
            },
            has_unresolved_blockers: upgraded.manual_blockers!.some(
              (item) =>
                !item.resolved && !nextResolved[getManualBlockerKey(item)],
            ),
          };
        });
      }
      return nextResolved;
    });
  }

  async function launchInstall() {
    if (!inspection || typeof api.installModpack !== "function") return;
    setIsSubmittingInstall(true);
    setInstallError(null);
    handledTerminalOpRef.current = null;
    try {
      const result = await api.installModpack(serverId, {
        staged_pack_id: inspection.staged_pack_id,
        ...(effectiveBranch ? { branch: effectiveBranch } : {}),
        build_lec: buildLec,
        async_mode: true,
        ...(excludedPaths.length > 0 ? { excluded_paths: excludedPaths } : {}),
        ...(timeoutSeconds != null ? { timeout_seconds: timeoutSeconds } : {}),
      });

      const isBackgroundStarted =
        Boolean(result.operation_id) &&
        (result.status === "installing" ||
          result.status === "queued" ||
          result.status === "running" ||
          result.status === "applying");

      if (isBackgroundStarted && result.operation_id) {
        pendingAsyncBaseRef.current = result;
        const seededOp: OperationDetail = {
          id: result.operation_id,
          type: "MODPACK_INSTALL",
          status: "QUEUED",
          target_type: "server",
          target_id: serverId,
          actor_id: null,
          idempotency_key: null,
          current_step_id: "PREPARE_PLAN",
          last_event_seq: 0,
          failure_code: null,
          error_message: null,
          cancellation_requested: false,
          timeout_seconds: timeoutSeconds ?? 900,
          steps: DEFAULT_MODPACK_STEPS,
          created_at: new Date().toISOString(),
          started_at: null,
          finished_at: null,
          elapsed_ms: 0,
          metadata: {
            ...(effectiveBranch ? { branch: effectiveBranch } : {}),
            staged_pack_id: inspection.staged_pack_id,
          },
        };
        setOperation(seededOp);
        setActiveOperationId(result.operation_id);
        return;
      }

      // Immediate completion (e.g., synchronous response or test mock)
      setInstallResult(result);
      if (queryClient) {
        void invalidateServerMutationQueries(
          queryClient,
          serverId,
          effectiveBranch,
        );
      }
      onInstalled?.(result);
    } catch (error) {
      if (
        error instanceof ApiError &&
        error.code === "MANUAL_DOWNLOAD_REQUIRED" &&
        typeof api.getServerUpgrade === "function"
      ) {
        try {
          const refreshed = await api.getServerUpgrade(
            serverId,
            inspection.staged_pack_id,
          );
          if (refreshed.manual_blockers) {
            setInspection((prev) =>
              prev
                ? {
                    ...prev,
                    plan: {
                      ...prev.plan,
                      manual_blockers: refreshed.manual_blockers!,
                    },
                    has_unresolved_blockers: refreshed.manual_blockers!.some(
                      (item) =>
                        !item.resolved &&
                        !resolvedBlockers[getManualBlockerKey(item)],
                    ),
                  }
                : prev,
            );
          }
          setInstallError(
            "CurseForge requires a manual download. Upload the blocked file above to continue.",
          );
        } catch {
          setInstallError(error.message);
        }
      } else {
        setInstallError(
          error instanceof ApiError
            ? error.message
            : "Modpack installation failed",
        );
      }
    } finally {
      setIsSubmittingInstall(false);
    }
  }

  async function handlePrimaryInstallClick() {
    if (isSimpleServerRunning) {
      if (!confirmStopArm) {
        setConfirmStopArm(true);
        if (stopArmTimerRef.current !== null) {
          window.clearTimeout(stopArmTimerRef.current);
        }
        stopArmTimerRef.current = window.setTimeout(() => {
          setConfirmStopArm(false);
          stopArmTimerRef.current = null;
        }, 5000);
        return;
      }

      // Second click ("Sure?"): stop server first, then start install
      setConfirmStopArm(false);
      if (stopArmTimerRef.current !== null) {
        window.clearTimeout(stopArmTimerRef.current);
        stopArmTimerRef.current = null;
      }
      setIsStoppingServer(true);
      setInstallError(null);
      try {
        if (typeof api.stopServer === "function") {
          await api.stopServer(serverId);
        }
        setFetchedServerStatus("stopped");
      } catch (error) {
        setInstallError(
          error instanceof ApiError
            ? `Could not stop server: ${error.message}`
            : "Could not stop server before installing.",
        );
        setIsStoppingServer(false);
        return;
      } finally {
        setIsStoppingServer(false);
      }
    }

    await launchInstall();
  }

  async function handleCancelInstall() {
    if (!activeOperationId || typeof api.cancelOperation !== "function") return;
    setIsCancelling(true);
    try {
      const updated = await api.cancelOperation(activeOperationId);
      setOperation(updated);
    } catch (error) {
      setInstallError(
        error instanceof ApiError ? error.message : "Cancel request failed",
      );
      setIsCancelling(false);
    }
  }

  async function handleStartAfterInstall() {
    setIsStartingAfterInstall(true);
    setPostInstallError(null);
    try {
      if (
        effectiveMode === "advanced" &&
        effectiveBranch &&
        effectiveBranch !== "main" &&
        typeof api.startBranchRun === "function"
      ) {
        await api.startBranchRun(serverId, effectiveBranch, {});
        onClose();
        navigate(
          `/servers/${serverId}/console?branch=${encodeURIComponent(effectiveBranch)}`,
        );
      } else if (typeof api.startServer === "function") {
        await api.startServer(serverId);
        onClose();
        navigate(`/servers/${serverId}/console`);
      }
    } catch (error) {
      setPostInstallError(
        error instanceof ApiError ? error.message : "Failed to start server",
      );
    } finally {
      setIsStartingAfterInstall(false);
    }
  }

  // Determine current 1..4 wizard step
  const currentStep = installResult
    ? 4
    : activeOperationId
      ? 3
      : inspection
        ? 2
        : 1;

  const blockDismiss =
    isInspecting || isStoppingServer || (isSubmittingInstall && !activeOperationId);

  const serverModsTotalBytes = useMemo(
    () => (plan?.files ?? []).reduce((acc, f) => acc + (f.size || 0), 0),
    [plan?.files],
  );
  const filteredClientCount =
    (plan?.skipped_client_files?.length ?? 0) +
    (plan?.skipped_client_override_jars?.length ?? 0);

  const filteredModsForExclusion = useMemo(() => {
    const q = modFilter.trim().toLowerCase();
    const list = plan?.files ?? [];
    if (!q) return list;
    return list.filter((item) => item.path.toLowerCase().includes(q));
  }, [plan?.files, modFilter]);

  const advancedBadge = useMemo(() => {
    const parts: string[] = [];
    if (excludedPaths.length > 0) parts.push(`${excludedPaths.length} excluded`);
    if (timeoutSeconds != null && timeoutSeconds !== 900) {
      parts.push(`${Math.round(timeoutSeconds / 60)}m timeout`);
    }
    if (buildLec) parts.push("Strict cache");
    return parts.length > 0 ? parts.join(" · ") : null;
  }, [excludedPaths.length, timeoutSeconds, buildLec]);

  const combinedActivityLogs = useMemo(() => {
    const live = (activeOperationLogs ?? []).map((e) => e.line);
    if (live.length > 0) return live;
    const raw = activeOperation?.metadata?.logs;
    if (!Array.isArray(raw)) return [];
    return raw.map((entry) =>
      typeof entry === "string"
        ? entry
        : typeof entry === "object" && entry !== null && "line" in entry
          ? String((entry as { line: unknown }).line)
          : String(entry),
    );
  }, [activeOperationLogs, activeOperation?.metadata?.logs]);

  const targetBanner =
    currentStep < 4 ? (
      <TargetContextBanner
        serverMode={effectiveMode}
        branch={effectiveBranch}
        isGitBacked={isGitBacked}
        serverStatus={effectiveServerStatus}
        isMainProtected={isMainProtectedBlocker}
        workflow="modpack"
        onSwitchBranch={() => {
          onClose();
          navigate(`/servers/${serverId}/settings?tab=versioning`);
        }}
      />
    ) : null;

  // Sticky footer per step
  const footer =
    currentStep === 1 ? (
      <div className="flex flex-wrap items-center justify-between gap-3">
        <Button type="button" variant="ghost" onClick={onClose} disabled={isInspecting}>
          Cancel
        </Button>
        <div className="flex items-center gap-2">
          {isInspecting && (
            <Button
              type="button"
              variant="secondary"
              data-testid="cancel-modpack-upload-btn"
              onClick={() => inspectAbortRef.current?.abort()}
            >
              Cancel Upload
            </Button>
          )}
          <Button
            type="button"
            data-testid="inspect-modpack-btn"
            variant="primary"
            icon="search"
            loading={isInspecting}
            disabled={!file || isInspecting}
            onClick={() => void handleInspect()}
          >
            Inspect Modpack
          </Button>
        </div>
      </div>
    ) : currentStep === 2 ? (
      <div className="flex flex-wrap items-center justify-between gap-3">
        <Button
          type="button"
          variant="ghost"
          disabled={isSubmittingInstall || isStoppingServer}
          onClick={() => {
            setInspection(null);
            setInspectError(null);
            setInstallError(null);
            setConfirmStopArm(false);
          }}
        >
          Back to Upload
        </Button>
        <div className="flex flex-wrap items-center gap-2">
          {hasUnresolvedBlockers && (
            <span className="text-xs text-text-muted">
              Upload required files above to continue
            </span>
          )}
          <Button
            type="button"
            data-testid="confirm-install-modpack-btn"
            variant={isSimpleServerRunning ? "danger" : "primary"}
            icon={isSimpleServerRunning ? "stop" : "download"}
            loading={isSubmittingInstall || isStoppingServer}
            disabled={
              hasUnresolvedBlockers ||
              isSubmittingInstall ||
              isStoppingServer ||
              isMainProtectedBlocker
            }
            onBlur={() => {
              if (confirmStopArm) setConfirmStopArm(false);
            }}
            onClick={() => void handlePrimaryInstallClick()}
          >
            {isStoppingServer
              ? "Stopping server…"
              : isSimpleServerRunning
                ? confirmStopArm
                  ? "Sure?"
                  : "Stop & Install"
                : "Install Modpack"}
          </Button>
        </div>
      </div>
    ) : currentStep === 3 ? (
      <div className="flex flex-wrap items-center justify-between gap-3">
        {isActiveOpRunning ? (
          <>
            <Button
              type="button"
              variant="danger"
              data-testid="cancel-modpack-install-btn"
              loading={isCancelling}
              disabled={isCancelling}
              onClick={() => void handleCancelInstall()}
            >
              Cancel Install
            </Button>
            <Button
              type="button"
              variant="secondary"
              data-testid="minimize-modpack-install-btn"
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
              data-testid="back-to-review-btn"
              onClick={() => {
                setActiveOperationId(null);
                setInstallError(null);
              }}
            >
              Back to Review
            </Button>
            <div className="flex items-center gap-2">
              <Button type="button" variant="secondary" onClick={onClose}>
                Close
              </Button>
              <Button
                type="button"
                variant="primary"
                icon="restart"
                data-testid="retry-modpack-install-btn"
                loading={isSubmittingInstall}
                onClick={() => void launchInstall()}
              >
                Retry Install
              </Button>
            </div>
          </>
        )}
      </div>
    ) : (
      <div className="flex flex-wrap items-center justify-end gap-2">
        {effectiveMode === "advanced" &&
        effectiveBranch &&
        effectiveBranch !== "main" ? (
          <>
            <Button
              type="button"
              variant="primary"
              icon="play"
              data-testid="modpack-done-start-btn"
              loading={isStartingAfterInstall}
              onClick={() => void handleStartAfterInstall()}
            >
              Start Branch Test
            </Button>
            <Button
              type="button"
              variant="secondary"
              data-testid="modpack-done-view-mods-btn"
              onClick={() => {
                onClose();
                navigate(
                  `/servers/${serverId}/mods?branch=${encodeURIComponent(effectiveBranch)}`,
                );
              }}
            >
              View Branch Mods
            </Button>
            <Button
              type="button"
              variant="secondary"
              data-testid="modpack-done-git-btn"
              onClick={() => {
                onClose();
                navigate(
                  `/servers/${serverId}/settings?tab=versioning&branch=${encodeURIComponent(effectiveBranch)}`,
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
              icon="play"
              data-testid="modpack-done-start-btn"
              loading={isStartingAfterInstall}
              onClick={() => void handleStartAfterInstall()}
            >
              Start Server
            </Button>
            <Button
              type="button"
              variant="secondary"
              data-testid="modpack-done-view-mods-btn"
              onClick={() => {
                onClose();
                navigate(`/servers/${serverId}/mods`);
              }}
            >
              View Mods
            </Button>
          </>
        )}
        <Button type="button" variant="ghost" onClick={onClose}>
          Close
        </Button>
      </div>
    );

  return (
    <LifecycleWizardModal
      open
      onClose={onClose}
      icon="download"
      title="Install Modpack"
      subtitle="Import a Modrinth .mrpack or CurseForge .zip pack onto this server."
      steps={MODPACK_WIZARD_STEPS}
      currentStep={currentStep}
      blockDismiss={blockDismiss}
      footer={footer}
      modalTestId="modpack-install-modal"
    >
      {targetBanner}

      {/* STEP 1: Select Source & Inspect */}
      {currentStep === 1 && (
        <div className="space-y-4">
          <ModpackSourcePicker
            defaultTab={initialModrinthVersion ? "modrinth" : "file"}
            disabled={isInspecting}
            selectedFile={file}
            selectedModrinthVersionId={selectedModrinthVersionId}
            onSelect={handleSourceSelected}
          />

          {isInspecting && (
            <div
              data-testid="modpack-upload-progress"
              className="rounded-xl border border-border-subtle bg-surface-muted p-4 space-y-2"
            >
              <div className="flex items-center justify-between gap-2 text-xs">
                <span className="font-semibold text-text-primary">
                  {inspectingModrinthTitle
                    ? `Downloading & inspecting ${inspectingModrinthTitle}…`
                    : uploadPercent != null && uploadPercent < 100
                      ? `Uploading ${uploadPercent}%`
                      : "Inspecting modpack…"}
                </span>
                {uploadPercent != null && !inspectingModrinthTitle && (
                  <span className="font-mono text-text-muted">
                    {uploadPercent}%
                  </span>
                )}
              </div>
              <div className="h-2 w-full overflow-hidden rounded-full bg-surface-elevated">
                <div
                  className="h-full rounded-full bg-accent-primary transition-all duration-200"
                  style={{
                    width: `${uploadPercent != null ? Math.max(5, uploadPercent) : 100}%`,
                  }}
                />
              </div>
            </div>
          )}

          <AdvancedOptionsDisclosure
            title="Inspect options"
            showTimeoutControl={false}
            testId="modpack-inspect-options"
          >
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label
                  htmlFor="modpack-format"
                  className="mb-1 block text-[11px] font-medium text-text-muted"
                >
                  Archive Format
                </label>
                <select
                  id="modpack-format"
                  value={format}
                  onChange={(event) =>
                    setFormat(event.target.value as ModpackFormat)
                  }
                  className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-1.5 text-sm text-text-primary focus:border-accent-primary focus:outline-none focus:ring-1 focus:ring-accent-primary"
                >
                  <option value="auto">Auto-detect</option>
                  <option value="mrpack">Modrinth (.mrpack)</option>
                  <option value="curseforge">CurseForge (.zip)</option>
                </select>
              </div>
              <label className="flex items-end gap-2 pb-1.5 text-xs text-text-secondary cursor-pointer">
                <input
                  type="checkbox"
                  checked={includeOptional}
                  onChange={(event) => {
                    optionalTouchedRef.current = true;
                    setIncludeOptional(event.target.checked);
                  }}
                  className="h-4 w-4 rounded border-border-default accent-accent-primary"
                />
                Include optional server mods
              </label>
            </div>
          </AdvancedOptionsDisclosure>

          {inspectError && (
            <InspectErrorCallout
              error={inspectError}
              onDismiss={() => setInspectError(null)}
            />
          )}
        </div>
      )}

      {/* STEP 2: Clean Review & Collapsed Advanced Options */}
      {currentStep === 2 && inspection && plan && (
        <div className="space-y-4">
          {/* Compact Pack Header + 3-Stat Strip */}
          <div
            data-testid="modpack-summary-header"
            className="rounded-xl border border-border-subtle bg-surface-card p-4 space-y-3"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h3 className="text-sm font-bold text-text-primary truncate">
                    {plan.version_label || file?.name || `MC ${inspection.mc_version}`}
                  </h3>
                  <span className="rounded-full border border-border-subtle bg-surface-muted px-2 py-0.5 text-[10px] font-semibold text-text-secondary">
                    {formatLabel(inspection.source)}
                  </span>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <span className="rounded-md border border-border-subtle bg-surface-page px-2 py-0.5 font-mono text-xs font-semibold text-text-primary">
                  MC {inspection.mc_version}
                </span>
                <LoaderBadge loader={inspection.loader_id} />
                <span className="font-mono text-xs text-text-secondary">
                  {inspection.loader_version}
                </span>
              </div>
            </div>

            <div
              data-testid="modpack-stat-strip"
              className="grid grid-cols-1 gap-2 sm:grid-cols-3 pt-1 border-t border-border-subtle"
            >
              <div className="rounded-lg bg-surface-muted/70 px-3 py-2">
                <p className="text-[11px] text-text-muted">Server mods</p>
                <p className="text-sm font-semibold text-text-primary">
                  {plan.files.length}{" "}
                  <span className="text-xs font-normal text-text-muted">
                    (~{formatBytes(serverModsTotalBytes)})
                  </span>
                </p>
              </div>
              <div className="rounded-lg bg-surface-muted/70 px-3 py-2">
                <p className="text-[11px] text-text-muted">Configs &amp; files</p>
                <p className="text-sm font-semibold text-text-primary">
                  {plan.overrides.length}
                </p>
              </div>
              <div className="rounded-lg bg-surface-muted/70 px-3 py-2">
                <p className="text-[11px] text-text-muted">
                  Filtered client-only
                </p>
                <p className="text-sm font-semibold text-text-primary">
                  {filteredClientCount}
                </p>
              </div>
            </div>
          </div>

          {/* Calm Contextual Warnings */}
          {clientHeavyInfo && (
            <div data-testid="client-heavy-modpack-banner">
              <Banner
                variant="warning"
                title="Client-side modpack detected"
                description={`${clientHeavyInfo.skipped} of ${clientHeavyInfo.total} mods are client-only and will be skipped automatically.`}
              />
            </div>
          )}

          {replaceWarningInfo && (
            <div data-testid="modpack-replace-warning">
              <Banner
                variant="warning"
                title={
                  replaceWarningInfo.existingTarget
                    ? "Existing mods and configs will be replaced"
                    : "Server version or loader will change"
                }
                description={
                  <div className="space-y-1">
                    {replaceWarningInfo.existingTarget && (
                      <p>
                        Current mods ({replaceWarningInfo.existingTarget}) and
                        previous modpack configs will be replaced.
                      </p>
                    )}
                    {replaceWarningInfo.versionChange && (
                      <p>
                        Runtime changes from{" "}
                        <strong>{replaceWarningInfo.versionChange.from}</strong>{" "}
                        → <strong>{replaceWarningInfo.versionChange.to}</strong>.
                      </p>
                    )}
                    {replaceWarningInfo.worldBackupRecommended && (
                      <p>
                        Your <code>world/</code> folder is kept, but switching
                        modpacks on an existing world can cause issues — take a
                        backup first.
                      </p>
                    )}
                  </div>
                }
              />
            </div>
          )}

          {bytecodeWarnings.length > 0 && (
            <Banner
              variant="warning"
              title="Java compatibility notice"
              description={bytecodeWarnings.join(" ")}
            />
          )}

          {downgradeWarnings.length > 0 && (
            <Banner
              variant="warning"
              title="Minecraft downgrade notice"
              description="Downgrading Minecraft can break existing worlds — keep a backup first."
            />
          )}

          {/* Shared Manual Blocker Upload List (hoisted when CurseForge downloads needed) */}
          {blockers.length > 0 && (
            <ManualBlockerUploadList
              blockers={blockers}
              resolvedKeys={resolvedBlockers}
              onUploadFile={handleManualUpload}
              title="CurseForge Manual Downloads Required"
              description="Download the files below from CurseForge, then drop them anywhere on this list or pick each file."
              testId="modpack-manual-blockers"
              inputTestIdPrefix="manual-upload-input-"
            />
          )}

          {/* Single Collapsed Tabbed "Inspect pack files" Disclosure */}
          <div
            data-testid="modpack-inspect-files-disclosure"
            className="rounded-xl border border-border-subtle bg-surface-card overflow-hidden"
          >
            <button
              type="button"
              data-testid="modpack-inspect-files-toggle"
              aria-expanded={inspectDetailsOpen}
              onClick={() => setInspectDetailsOpen((prev) => !prev)}
              className="flex w-full items-center justify-between gap-2 px-4 py-2.5 text-left text-xs font-semibold text-text-secondary hover:bg-surface-hover transition-colors cursor-pointer"
            >
              <span className="inline-flex items-center gap-2">
                <Icon name="file" size={13} className="text-text-muted" />
                <span>Inspect pack files</span>
              </span>
              <Icon
                name={inspectDetailsOpen ? "chevron-up" : "chevron-down"}
                size={14}
                className="text-text-muted"
              />
            </button>

            {inspectDetailsOpen && (
              <div className="border-t border-border-subtle">
                <div
                  role="tablist"
                  className="flex flex-wrap gap-1 border-b border-border-subtle bg-surface-muted/50 px-3 py-2"
                >
                  {(
                    [
                      ["mods", `Server Mods (${plan.files.length})`],
                      ["overrides", `Configs & Overrides (${plan.overrides.length})`],
                      ["client", `Filtered Client-Only (${filteredClientCount})`],
                      ["warnings", `Warnings (${displayWarnings.length})`],
                    ] as Array<[InspectFileTab, string]>
                  ).map(([tabId, label]) => (
                    <button
                      key={tabId}
                      type="button"
                      role="tab"
                      aria-selected={inspectTab === tabId}
                      onClick={() => setInspectTab(tabId)}
                      className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer ${
                        inspectTab === tabId
                          ? "bg-surface-card text-text-primary shadow-2xs"
                          : "text-text-muted hover:text-text-primary"
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                <ul className="max-h-48 overflow-y-auto divide-y divide-border-subtle/60">
                  {inspectTab === "mods" &&
                    (plan.files.length === 0 ? (
                      <li className="px-4 py-3 text-xs text-text-muted">
                        No server mods listed.
                      </li>
                    ) : (
                      plan.files.map((item) => (
                        <li
                          key={item.path}
                          className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-xs"
                        >
                          <span className="font-mono text-[11px] text-text-primary break-all">
                            {item.path}
                          </span>
                          <span className="text-text-muted">
                            {formatBytes(item.size)}
                          </span>
                        </li>
                      ))
                    ))}

                  {inspectTab === "overrides" &&
                    (plan.overrides.length === 0 ? (
                      <li className="px-4 py-3 text-xs text-text-muted">
                        No config or override files.
                      </li>
                    ) : (
                      plan.overrides.map((item) => (
                        <li
                          key={item.path}
                          className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-xs"
                        >
                          <span className="font-mono text-[11px] text-text-primary break-all">
                            {item.path}
                          </span>
                          <span className="text-text-muted">
                            {formatBytes(item.size)}
                          </span>
                        </li>
                      ))
                    ))}

                  {inspectTab === "client" &&
                    (filteredClientCount === 0 ? (
                      <li className="px-4 py-3 text-xs text-text-muted">
                        No client-only files filtered.
                      </li>
                    ) : (
                      [
                        ...plan.skipped_client_files,
                        ...plan.skipped_client_override_jars,
                      ].map((path) => (
                        <li
                          key={path}
                          className="px-4 py-1.5 font-mono text-[11px] text-text-muted break-all"
                        >
                          {path}
                        </li>
                      ))
                    ))}

                  {inspectTab === "warnings" &&
                    (displayWarnings.length === 0 ? (
                      <li className="px-4 py-3 text-xs text-text-muted">
                        No warnings.
                      </li>
                    ) : (
                      displayWarnings.map((warning, idx) => (
                        <li
                          key={`${idx}-${warning}`}
                          className="px-4 py-1.5 font-mono text-[11px] text-text-muted break-all"
                        >
                          {warning}
                        </li>
                      ))
                    ))}
                </ul>
              </div>
            )}
          </div>

          {/* Collapsed Advanced Options (Timeout + Strict LEC + Per-Mod Exclusions) */}
          <AdvancedOptionsDisclosure
            title="Advanced Options"
            summaryBadge={advancedBadge}
            timeoutSeconds={timeoutSeconds}
            onTimeoutSecondsChange={setTimeoutSeconds}
            disabled={isSubmittingInstall || isStoppingServer}
            testId="modpack-advanced-options"
          >
            <label className="flex items-start gap-2.5 text-xs text-text-secondary cursor-pointer">
              <input
                type="checkbox"
                data-testid="modpack-build-lec-checkbox"
                checked={buildLec}
                disabled={isSubmittingInstall || isStoppingServer}
                onChange={(event) => setBuildLec(event.target.checked)}
                className="mt-0.5 h-4 w-4 rounded border-border-default accent-accent-primary"
              />
              <span>
                <span className="block font-semibold text-text-primary">
                  Require loader cache pre-build
                </span>
                <span className="block text-[11px] text-text-muted">
                  Loader caching runs automatically on best-effort. Enable this
                  to fail the install if caching cannot complete.
                </span>
              </span>
            </label>

            {plan.files.length > 0 && (
              <div className="space-y-2 border-t border-border-subtle pt-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-text-primary">
                    Server Mods to Install ({plan.files.length - excludedPaths.length} /{" "}
                    {plan.files.length})
                  </span>
                  {excludedPaths.length > 0 && (
                    <button
                      type="button"
                      onClick={() => setExcludedPaths([])}
                      className="text-[11px] font-medium text-accent-primary hover:underline cursor-pointer"
                    >
                      Include all
                    </button>
                  )}
                </div>
                <input
                  type="text"
                  value={modFilter}
                  onChange={(e) => setModFilter(e.target.value)}
                  placeholder="Filter mods by filename…"
                  data-testid="modpack-exclude-filter-input"
                  className="w-full rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary placeholder:text-text-muted focus:border-accent-primary focus:outline-none"
                />
                <div className="max-h-40 overflow-y-auto rounded-lg border border-border-subtle divide-y divide-border-subtle/60">
                  {filteredModsForExclusion.map((item) => {
                    const isIncluded = !excludedPaths.includes(item.path);
                    return (
                      <label
                        key={item.path}
                        className="flex items-center justify-between gap-2 px-3 py-1.5 text-xs hover:bg-surface-hover cursor-pointer"
                      >
                        <span className="flex items-center gap-2 min-w-0">
                          <input
                            type="checkbox"
                            data-testid={`modpack-include-mod-${item.path}`}
                            checked={isIncluded}
                            onChange={(event) => {
                              const checked = event.target.checked;
                              setExcludedPaths((prev) =>
                                checked
                                  ? prev.filter((p) => p !== item.path)
                                  : [...new Set([...prev, item.path])],
                              );
                            }}
                            className="h-3.5 w-3.5 rounded border-border-default accent-accent-primary"
                          />
                          <span
                            className={`font-mono text-[11px] truncate ${
                              isIncluded
                                ? "text-text-primary"
                                : "text-text-muted line-through"
                            }`}
                          >
                            {item.path}
                          </span>
                        </span>
                        <span className="shrink-0 text-[10px] text-text-muted">
                          {formatBytes(item.size)}
                        </span>
                      </label>
                    );
                  })}
                </div>
              </div>
            )}
          </AdvancedOptionsDisclosure>

          {installError && <Banner variant="danger" title={installError} />}
        </div>
      )}

      {/* STEP 3: Live Multi-Stage Progress */}
      {currentStep === 3 && activeOperationId && (
        <div data-testid="modpack-live-progress" className="space-y-4">
          <div className="rounded-xl border border-border-subtle bg-surface-card p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                {isActiveOpRunning && (
                  <span className="h-2.5 w-2.5 shrink-0 rounded-full bg-accent-primary animate-pulse" />
                )}
                <h3 className="text-sm font-semibold text-text-primary">
                  {isActiveOpRunning
                    ? "Installing modpack…"
                    : activeOperation?.status === "CANCELLED"
                      ? "Modpack installation cancelled"
                      : activeOperation?.status === "TIMED_OUT"
                        ? "Modpack installation timed out"
                        : "Modpack installation failed"}
                </h3>
              </div>
              <span className="rounded-full border border-border-subtle bg-surface-muted px-2.5 py-0.5 font-mono text-[11px] font-semibold text-text-secondary">
                {activeOperation?.status ?? "QUEUED"}
              </span>
            </div>

            <OperationStepper
              steps={
                activeOperation?.steps && activeOperation.steps.length > 0
                  ? activeOperation.steps
                  : DEFAULT_MODPACK_STEPS
              }
              currentStepId={activeOperation?.current_step_id}
              nowMs={nowMs}
              operationStatus={activeOperation?.status ?? "QUEUED"}
            />
          </div>

          {installError && (
            <Banner
              variant="danger"
              title={installError}
              description="You can retry immediately — already-downloaded files are cached."
            />
          )}

          {/* Collapsible Activity Log (always retained on failure) */}
          <div className="rounded-xl border border-border-subtle bg-surface-card overflow-hidden">
            <button
              type="button"
              data-testid="modpack-activity-log-toggle"
              aria-expanded={showActivityLogs}
              onClick={() => setShowActivityLogs((prev) => !prev)}
              className="flex w-full items-center justify-between gap-2 px-4 py-2.5 text-xs font-semibold text-text-secondary hover:bg-surface-hover cursor-pointer"
            >
              <span>Activity Log ({combinedActivityLogs.length})</span>
              <Icon
                name={showActivityLogs ? "chevron-up" : "chevron-down"}
                size={14}
                className="text-text-muted"
              />
            </button>
            {showActivityLogs && (
              <div
                data-testid="modpack-live-logs"
                className="max-h-44 overflow-y-auto border-t border-border-subtle bg-surface-page p-3 font-mono text-[11px] text-text-secondary space-y-1"
              >
                {combinedActivityLogs.length === 0 ? (
                  <p className="text-text-muted">Waiting for log output…</p>
                ) : (
                  combinedActivityLogs.map((line, idx) => (
                    <div key={idx} className="break-all">
                      {line}
                    </div>
                  ))
                )}
              </div>
            )}
          </div>
        </div>
      )}

      {/* STEP 4: Completion Handoff */}
      {currentStep === 4 && installResult && (
        <div data-testid="modpack-install-complete" className="space-y-4">
          <Banner
            variant="success"
            title="Modpack installed"
            description={`${installResult.files_installed} server mods and ${installResult.base_overrides_count} config/override files installed.`}
          />

          <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2 text-sm">
            <div className="rounded-xl border border-border-subtle bg-surface-page p-3.5">
              <dt className="text-[11px] uppercase tracking-wider text-text-muted">
                Server Runtime
              </dt>
              <dd className="mt-1 flex flex-wrap items-center gap-2 font-semibold text-text-primary">
                <span>MC {installResult.mc_version}</span>
                <LoaderBadge loader={installResult.loader_id} />
                <span className="font-mono text-xs text-text-secondary">
                  {formatLoaderDisplayName(installResult.loader_id)}{" "}
                  {installResult.loader_version}
                </span>
              </dd>
            </div>
            <div className="rounded-xl border border-border-subtle bg-surface-page p-3.5">
              <dt className="text-[11px] uppercase tracking-wider text-text-muted">
                Files Installed
              </dt>
              <dd className="mt-1 font-semibold text-text-primary">
                {installResult.files_installed} mods ·{" "}
                {installResult.base_overrides_count} configs
              </dd>
            </div>
            {installResult.commit_sha && (
              <div className="rounded-xl border border-border-subtle bg-surface-page p-3.5 sm:col-span-2">
                <dt className="text-[11px] uppercase tracking-wider text-text-muted">
                  Commit
                </dt>
                <dd className="mt-1 font-mono text-xs text-text-primary break-all">
                  {installResult.commit_sha}
                </dd>
              </div>
            )}
          </dl>

          {postInstallError && (
            <Banner variant="danger" title={postInstallError} />
          )}
        </div>
      )}
    </LifecycleWizardModal>
  );
}

export function ModpackInstallWizardModal(
  props: ModpackInstallWizardModalProps,
) {
  if (!props.isOpen) return null;
  return <ModpackInstallWizardModalInner {...props} />;
}

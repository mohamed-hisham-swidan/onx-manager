import { useState, useEffect, useMemo, useRef, useCallback } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { invalidateServerMutationQueries } from "@/services/queryClient";
import { createAuthenticatedApi, ApiError } from "@/services/api";
import { isOperationTerminalStatus } from "@/operations/types";
import { useCreateServer } from "@/server_manager/hooks/useServers";
import { SoftwareStep } from "@/server_manager/components/wizard/SoftwareStep";
import { ModpackStep } from "@/server_manager/components/wizard/ModpackStep";
import { VersionStep } from "@/server_manager/components/wizard/VersionStep";
import { ConfigStep } from "@/server_manager/components/wizard/ConfigStep";
import { PropertiesStep } from "@/server_manager/components/wizard/PropertiesStep";
import { AddonsStep } from "@/server_manager/components/wizard/AddonsStep";
import { ReviewStep } from "@/server_manager/components/wizard/ReviewStep";
import {
  INITIAL_DATA,
  generateNextServerName,
  getWizardSteps,
  type SelectedWizardModpack,
  type Step,
  type WizardData,
} from "@/server_manager/components/wizard/types";
import type { PreselectedModpackRouterState } from "@/server_manager/components/ModpackVersionModal";
import { SoftwareInfo, type ProvisioningSnapshot } from "@/server_manager/types";
import { Icon } from "@/components/ui/Icon";
import { WindowsDeferredLockedNotice } from "@/components/ui/WindowsDeferredHint";
import { ModpackInstallWizardModal } from "@/server_manager/components/p55";
import { ProvisioningProgress } from "@/server_manager/components/ProvisioningProgress";
import { useProvisionProgressStore } from "@/stores/provisionProgressStore";
import { useHostResources } from "@/server_manager/hooks/useHostResources";

const MIN_RAM_MB = 512;
const MODPACK_MIN_RAM_MB = 4096;
const MODPACK_MAX_RAM_MB = 6144;

type FinalizeStage = "commit" | "merge" | "delete" | "done";

interface FinalizeJob {
  serverId: string;
  branchName: string;
  stage: FinalizeStage;
  commitMessage: string;
  mergeMessage: string;
  forceReason: string;
  statusLabel: string;
  titles: string[];
  liveSync?: string;
  syncOperationId?: string;
  liveSyncReason?: string;
}

export function CreateServerPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const queryClient = useQueryClient();
  const createServer = useCreateServer();
  const api = useMemo(() => createAuthenticatedApi(), []);
  const { data: hostBudget } = useHostResources();

  const preselectedModpack =
    (location.state as { preselectedModpack?: PreselectedModpackRouterState } | null)
      ?.preselectedModpack ?? null;

  const [step, setStep] = useState<Step>(() => (preselectedModpack ? "config" : "software"));
  const [softwareList, setSoftwareList] = useState<SoftwareInfo[]>([]);
  const [draft, setData] = useState<WizardData>(() =>
    preselectedModpack
      ? {
          ...INITIAL_DATA,
          serverType: preselectedModpack.loader,
          minecraftVersion: preselectedModpack.minecraftVersion,
          motd: preselectedModpack.title || INITIAL_DATA.motd,
        }
      : INITIAL_DATA,
  );
  const [versionsRetryKey, setVersionsRetryKey] = useState(0);
  const [versionsState, setVersionsState] = useState<{
    key: string;
    versions: string[];
    error: boolean;
  }>({
    key: ":0",
    versions: [],
    error: false,
  });
  const expectedVersionsKey = `${draft.serverType}:${versionsRetryKey}`;
  const versionsLoading = Boolean(draft.serverType) && versionsState.key !== expectedVersionsKey;
  const [error, setError] = useState("");
  const [createdId, setCreatedId] = useState("");
  const [createdSnapshot, setCreatedSnapshot] = useState<ProvisioningSnapshot | null>(null);
  const [dockerAvailable, setDockerAvailable] = useState<boolean | null>(null);
  const [advancedEnabled, setAdvancedEnabled] = useState(false);
  const [isWindowsDeferred, setIsWindowsDeferred] = useState(false);
  const [creationMode, setCreationMode] = useState<"standard" | "modpack">(() =>
    preselectedModpack ? "modpack" : "standard",
  );
  const [selectedModpack, setSelectedModpack] = useState<SelectedWizardModpack | null>(
    () => preselectedModpack,
  );
  const [ramCustomized, setRamCustomized] = useState(false);
  const modpackRamCeiling = hostBudget
    ? Math.max(MIN_RAM_MB, Math.min(hostBudget.allocatable_ram_mb, hostBudget.available_ram_mb))
    : MODPACK_MAX_RAM_MB;
  const data = creationMode === "modpack" && !ramCustomized
    ? {
        ...draft,
        minMemoryMb: Math.min(MODPACK_MIN_RAM_MB, modpackRamCeiling),
        maxMemoryMb: Math.min(MODPACK_MAX_RAM_MB, modpackRamCeiling),
      }
    : draft;
  const [modpackBranch, setModpackBranch] = useState<string | null>(null);
  const [isModpackWizardOpen, setIsModpackWizardOpen] = useState(false);
  const [modpackInstalled, setModpackInstalled] = useState(false);
  const [modpackFinalizing, setModpackFinalizing] = useState(false);
  const [modpackFinalizeError, setModpackFinalizeError] = useState<string | null>(null);
  const [provisioningStatus, setProvisioningStatus] = useState<
    "provisioning" | "completed" | "failed"
  >("provisioning");
  const hasAutoOpenedModpackRef = useRef<string | null>(null);
  const hasInstalledAddonsRef = useRef<string | null>(null);
  const modpackBranchRef = useRef<string | null>(null);
  const [installingAddons, setInstallingAddons] = useState(false);
  const [addonFinalizing, setAddonFinalizing] = useState(false);
  const [addonFinalizeError, setAddonFinalizeError] = useState<string | null>(null);
  const [addonFinalizePending, setAddonFinalizePending] = useState(false);
  const [addonFinalized, setAddonFinalized] = useState(false);
  const [addonInstallSettled, setAddonInstallSettled] = useState(false);
  const addonFinalizeRef = useRef<FinalizeJob | null>(null);
  const modpackFinalizeRef = useRef<FinalizeJob | null>(null);
  const [addonInstallStatus, setAddonInstallStatus] = useState<string | null>(null);
  const [installedAddonTitles, setInstalledAddonTitles] = useState<string[]>([]);
  const [failedAddonTitles, setFailedAddonTitles] = useState<{ title: string; error: string }[]>([]);
  const nameTouchedRef = useRef(false);

  const wizardSteps = useMemo(
    () => getWizardSteps(data.serverType, creationMode),
    [data.serverType, creationMode],
  );
  const hasAddonsStep = wizardSteps.some((s) => s.key === "addons");

  const handleSelectModpack = (pack: SelectedWizardModpack | null) => {
    setSelectedModpack(pack);
    if (!pack) {
      setData((prev) => prev.motd === selectedModpack?.title ? { ...prev, motd: INITIAL_DATA.motd } : prev);
      return;
    }
    setData((prev) => ({
      ...prev,
      serverType: pack.loader,
      minecraftVersion: pack.minecraftVersion,
      motd: pack.title && pack.title !== selectedModpack?.title ? pack.title : prev.motd,
      selectedAddons: [],
    }));
  };

  useEffect(() => {
    if (!api.listServers) return;
    let cancelled = false;
    api
      .listServers()
      .then((list) => {
        if (cancelled || nameTouchedRef.current) return;
        const names = (Array.isArray(list) ? list : []).map((s) => s.name).filter(Boolean);
        const suggested = generateNextServerName(names);
        setData((d) => (nameTouchedRef.current ? d : { ...d, name: suggested }));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [api]);

  useEffect(() => {
    if (api.getSetupStatus) {
      api
        .getSetupStatus()
        .then((s) => {
          setAdvancedEnabled(s?.advanced_mode_enabled === true);
          setIsWindowsDeferred(s?.advanced_mode_enabled === false);
        })
        .catch(() => {
          setAdvancedEnabled(false);
          setIsWindowsDeferred(false);
        });
    }
  }, [api]);

  useEffect(() => {
    api
      .health?.()
      .then((h) => {
        setDockerAvailable(h.docker ?? false);
      })
      .catch(() => {
        setDockerAvailable(false);
      });
  }, [api]);

  useEffect(() => {
    api.listSoftware().then(setSoftwareList).catch(() => {});
  }, [api]);

  useEffect(() => {
    const serverType = data.serverType;
    if (!serverType) return;
    const key = `${serverType}:${versionsRetryKey}`;
    let cancelled = false;
    api
      .listSoftwareVersions(serverType)
      .then((v) => {
        if (cancelled) return;
        setVersionsState({ key, versions: v, error: false });
        if (v.length > 0) {
          setData((d) => (d.minecraftVersion ? d : { ...d, minecraftVersion: v[0] }));
        }
      })
      .catch(() => {
        if (cancelled) return;
        setVersionsState({ key, versions: [], error: true });
      });
    return () => {
      cancelled = true;
    };
  }, [api, data.serverType, versionsRetryKey]);

  const portFetchedRef = useRef(false);
  const portTouchedRef = useRef(false);
  useEffect(() => {
    if (step === "config" && !portFetchedRef.current) {
      portFetchedRef.current = true;
      api
        .getAvailablePort()
        .then((r) =>
          setData((d) =>
            !portTouchedRef.current && d.port === 25565 ? { ...d, port: r.port } : d,
          ),
        )
        .catch(() => {});
    }
  }, [api, step]);

  const update = (partial: Partial<WizardData>) => {
    if ("name" in partial) {
      nameTouchedRef.current = true;
    }
    if ("port" in partial) {
      portTouchedRef.current = true;
    }
    if (!ramCustomized && ("minMemoryMb" in partial || "maxMemoryMb" in partial)) {
      setRamCustomized(true);
      setData((d) => ({
        ...d,
        minMemoryMb: data.minMemoryMb,
        maxMemoryMb: data.maxMemoryMb,
        ...partial,
      }));
      return;
    }
    setData((d) => ({ ...d, ...partial }));
  };

  // Advance one staged finalize job: commit the setup branch, merge it into
  // main, then delete the setup branch. The job keeps its stage on failure so
  // "Retry finalize" resumes where it stopped instead of starting over (a
  // re-commit of an already-clean branch would be rejected, and a second
  // merge of an already-merged branch must never happen). Delete failures
  // are never swallowed: they keep the job at the delete stage for retry.
  const advanceFinalizeJob = useCallback(
    async (job: FinalizeJob) => {
      if (job.stage === "commit") {
        if (typeof api.createServerCommit === "function") {
          try {
            await api.createServerCommit(job.serverId, {
              branch_name: job.branchName,
              message: job.commitMessage,
            });
          } catch (commitErr) {
            const msg = commitErr instanceof Error ? commitErr.message : "";
            if (!/no changes to commit/i.test(msg)) throw commitErr;
          }
        }
        job.stage = "merge";
      }
      if (job.stage === "merge" && !job.syncOperationId) {
        if (typeof api.mergeServerCommits !== "function") {
          throw new Error(
            "Merging into main is unavailable right now. Use Retry finalize to try again.",
          );
        }
        const mergeRes = await api.mergeServerCommits(job.serverId, {
          target_branch_name: "main",
          source_branch_name: job.branchName,
          message: job.mergeMessage,
          environment_choice: "source",
          force: true,
          force_bypass_protection: true,
          force_reason: job.forceReason,
        });
        job.liveSync = mergeRes?.live_sync;
        job.liveSyncReason = mergeRes?.live_sync_reason;
        if (job.liveSync === "pending") {
          // Merged but not live yet: keep the job at the merge stage and do
          // not delete the setup branch, so Retry finalize can re-run the
          // merge and live deploy instead of stranding a half-applied setup.
          throw new Error(
            job.liveSyncReason
              ? `Merged into main, but the changes are not live yet: ${job.liveSyncReason}`
              : "Merged into main, but the changes are not live yet. Use Retry finalize to apply them before opening the server.",
          );
        }
        if (job.liveSync === "syncing") {
          if (!mergeRes.operation_id) throw new Error("Cannot track setup. Check the Operation Inbox.");
          job.syncOperationId = mergeRes.operation_id;
        } else {
          job.stage = "delete";
        }
      }
      if (job.stage === "merge" && job.syncOperationId) {
        const deadline = Date.now() + 120_000;
        while (job.syncOperationId) {
          const operation = await api.getOperation(job.syncOperationId);
          if (isOperationTerminalStatus(operation.status)) {
            job.syncOperationId = undefined;
            if (operation.status !== "COMPLETED") {
              throw new Error("Setup did not finish. Your branch was kept. Use Retry finalize to try again.");
            }
            job.stage = "delete";
            break;
          }
          if (Date.now() >= deadline) throw new Error("Still applying changes. Use Retry finalize to check progress.");
          await new Promise((resolve) => setTimeout(resolve, 1000));
        }
      }
      if (job.stage === "delete") {
        if (typeof api.deleteServerBranch === "function") {
          await api.deleteServerBranch(job.serverId, job.branchName);
        }
        job.stage = "done";
      }
    },
    [api],
  );

  const finalizeInitialAddons = useCallback(async (): Promise<boolean> => {
    const job = addonFinalizeRef.current;
    if (!job) return false;
    setAddonFinalizing(true);
    setAddonFinalizeError(null);
    setAddonInstallStatus(job.statusLabel);
    try {
      await advanceFinalizeJob(job);
      addonFinalizeRef.current = null;
      setAddonFinalizePending(false);
      setAddonFinalized(true);
      if (job.titles.length > 0) {
        setInstalledAddonTitles([...job.titles]);
      }
      void invalidateServerMutationQueries(queryClient, job.serverId);
      return true;
    } catch (finalizeErr) {
      setAddonFinalizeError(
        finalizeErr instanceof Error
          ? finalizeErr.message
          : "Failed to save your initial add-ons to main. Use Retry finalize to try again.",
      );
      return false;
    } finally {
      setAddonFinalizing(false);
      setAddonInstallStatus(null);
    }
  }, [advanceFinalizeJob, queryClient]);

  const installSelectedAddons = useCallback(
    async (targetServerId: string, isCancelled?: () => boolean) => {
      if (data.selectedAddons.length === 0 || !api.installFromMarketplace) return;
      hasInstalledAddonsRef.current = targetServerId;
      setInstallingAddons(true);
      const installed: string[] = [];
      const failed: { title: string; error: string }[] = [];

      const useBranchWorkflow = data.mode === "advanced";
      const setupBranch = "setup-initial-addons";
      let branchReady = !useBranchWorkflow;

      if (useBranchWorkflow) {
        setAddonInstallStatus("Preparing add-ons workspace...");
        try {
          await api.createServerBranch(targetServerId, { name: setupBranch });
          branchReady = true;
        } catch (branchErr) {
          const msg =
            branchErr instanceof Error ? branchErr.message : "Failed to prepare add-ons workspace";
          for (const addon of data.selectedAddons) {
            failed.push({ title: addon.title, error: msg });
          }
        }
      }

      if (branchReady) {
        for (let i = 0; i < data.selectedAddons.length; i += 1) {
          if (isCancelled?.()) return;
          const addon = data.selectedAddons[i];
          setAddonInstallStatus(
            `Installing ${addon.project_type === "mod" ? "mods" : "plugins"} (${i + 1}/${data.selectedAddons.length}): ${addon.title}...`,
          );
          try {
            if (useBranchWorkflow) {
              await api.installFromMarketplace(
                targetServerId,
                {
                  project_id: addon.project_id,
                  minecraft_version: data.minecraftVersion || undefined,
                },
                setupBranch,
              );
            } else {
              await api.installFromMarketplace(targetServerId, {
                project_id: addon.project_id,
                minecraft_version: data.minecraftVersion || undefined,
              });
            }
            installed.push(addon.title);
          } catch (addonErr) {
            failed.push({
              title: addon.title,
              error: addonErr instanceof Error ? addonErr.message : "Install failed",
            });
          }
        }

        if (useBranchWorkflow && installed.length > 0) {
          const hasMods = data.selectedAddons.some((a) => a.project_type === "mod");
          addonFinalizeRef.current = {
            serverId: targetServerId,
            branchName: setupBranch,
            stage: "commit",
            commitMessage: `chore(addons): install initial add-ons (${installed.join(", ")})`,
            mergeMessage: `chore(addons): merge initial add-ons into main (${installed.join(", ")})`,
            forceReason: "Initial server creation add-on setup",
            statusLabel: hasMods
              ? "Saving & applying initial add-ons to main…"
              : "Saving & applying initial plugins to main…",
            titles: [...installed],
          };
          setAddonFinalizePending(true);
          setFailedAddonTitles(failed);
          await finalizeInitialAddons();
        } else if (useBranchWorkflow) {
          // Nothing installed: clean up the empty setup branch. If cleanup
          // itself fails, keep a delete-stage job so retry can finish it.
          addonFinalizeRef.current = {
            serverId: targetServerId,
            branchName: setupBranch,
            stage: "delete",
            commitMessage: "",
            mergeMessage: "",
            forceReason: "Initial server creation add-on setup",
            statusLabel: "Saving & applying initial plugins to main…",
            titles: [],
          };
          setAddonFinalizePending(true);
          setFailedAddonTitles(failed);
          await finalizeInitialAddons();
        } else {
          setInstalledAddonTitles(installed);
          setFailedAddonTitles(failed);
          if (installed.length > 0) {
            void invalidateServerMutationQueries(queryClient, targetServerId);
          }
        }
      } else {
        setFailedAddonTitles(failed);
      }

      if (!isCancelled?.()) {
        setAddonInstallSettled(true);
        setInstallingAddons(false);
        setAddonInstallStatus(null);
      }
    },
    [api, data.minecraftVersion, data.mode, data.selectedAddons, finalizeInitialAddons, queryClient],
  );

  const submitting = useRef(false);
  const handleCreate = async () => {
    if (submitting.current) return;
    submitting.current = true;
    setError("");
    setInstalledAddonTitles([]);
    setFailedAddonTitles([]);
    setAddonInstallStatus(null);
    setAddonFinalizeError(null);
    setAddonFinalizePending(false);
    setAddonFinalized(false);
    setAddonInstallSettled(false);
    addonFinalizeRef.current = null;
    modpackFinalizeRef.current = null;
    try {
      const minMem = Math.max(MIN_RAM_MB, Number(data.minMemoryMb) || 1024);
      const maxMem = Math.max(minMem, Number(data.maxMemoryMb) || 2048);
      const result = await createServer.mutateAsync({
        name: data.name,
        server_type: data.serverType,
        minecraft_version: data.minecraftVersion,
        port: Math.max(1, Math.min(65535, Number(data.port) || 25565)),
        max_players: Number(data.maxPlayers) || 20,
        min_memory_mb: minMem,
        max_memory_mb: maxMem,
        motd: data.motd,
        gamemode: data.gamemode,
        difficulty: data.difficulty,
        spawn_protection:
          data.spawnProtection === ""
            ? 16
            : Number.isFinite(Number(data.spawnProtection))
              ? Number(data.spawnProtection)
              : 16,
        pvp: data.pvp,
        enable_command_block: data.enableCommandBlock,
        online_mode: data.onlineMode,
        whitelist: data.whitelist,
        view_distance: Number(data.viewDistance) || 10,
        simulation_distance: Number(data.simulationDistance) || 10,
        provider: "docker",
        mode: data.mode,
      });
      const newServerId = result.server_id as string;
      setCreatedId(newServerId);
      const rawSnap = result.provisioning_progress as ProvisioningSnapshot | undefined;
      if (rawSnap && typeof rawSnap === "object") {
        setCreatedSnapshot(rawSnap);
        useProvisionProgressStore.getState().setSnapshot(newServerId, rawSnap);
      } else {
        setCreatedSnapshot(null);
        useProvisionProgressStore.getState().setProgress(newServerId, {
          stage: "success",
          percent: 100,
          message: "Server created and ready to start",
          timestamp: Date.now(),
        });
      }

      const initialProvStatus: "provisioning" | "completed" | "failed" =
        !rawSnap || typeof rawSnap !== "object"
          ? "completed"
          : rawSnap.status === "completed"
            ? "completed"
            : rawSnap.status === "failed"
              ? "failed"
              : "provisioning";

      hasInstalledAddonsRef.current = null;
      if (
        initialProvStatus === "completed" &&
        data.selectedAddons.length > 0 &&
        typeof api.installFromMarketplace === "function"
      ) {
        await installSelectedAddons(newServerId);
      }

      let preparedModpackBranch: string | null = null;
      if (
        creationMode === "modpack" &&
        initialProvStatus === "completed" &&
        data.mode === "advanced" &&
        typeof api.createServerBranch === "function"
      ) {
        try {
          await api.createServerBranch(newServerId, { name: "modpack-setup" });
          preparedModpackBranch = "modpack-setup";
        } catch {
          preparedModpackBranch = null;
        }
      }
      modpackBranchRef.current = preparedModpackBranch;
      setModpackBranch(preparedModpackBranch);
      setModpackInstalled(false);
      hasAutoOpenedModpackRef.current = null;
      setProvisioningStatus(initialProvStatus);
      setStep("done");
    } catch (e) {
      if (e instanceof ApiError) {
        if (e.code === "INFRASTRUCTURE_ERROR") {
          const timeoutSeconds =
            e.detail && typeof e.detail === "object" && "timeout_seconds" in e.detail
              ? (e.detail as { timeout_seconds?: number }).timeout_seconds
              : null;
          const msgLower = (e.message || "").toLowerCase();
          if (timeoutSeconds || msgLower.includes("timed out")) {
            setError(
              `Failed to download server software (${data.serverType} ` +
                `${data.minecraftVersion}): the download timed out. ` +
                "Please check your network connection or try again."
            );
          } else if (msgLower.includes("download failed")) {
            setError(
              `Failed to download server software (${data.serverType} ` +
                `${data.minecraftVersion}). The remote download server ` +
                "returned an error. Please try again later or select another version."
            );
          } else {
            setError(
              `Server creation failed due to a system error ` +
                `(${data.serverType} ${data.minecraftVersion}). Please check logs and try again.`
            );
          }
        } else {
          setError(e.message || "Failed to create server");
        }
      } else {
        setError(e instanceof Error ? e.message : "Failed to create server");
      }
    } finally {
      submitting.current = false;
    }
  };

  // Install optional selected add-ons once async provisioning completes.
  useEffect(() => {
    if (
      step !== "done" ||
      !createdId ||
      provisioningStatus !== "completed" ||
      data.selectedAddons.length === 0 ||
      typeof api.installFromMarketplace !== "function" ||
      hasInstalledAddonsRef.current === createdId
    ) {
      return;
    }
    let cancelled = false;
    void installSelectedAddons(createdId, () => cancelled);
    return () => {
      cancelled = true;
    };
  }, [step, createdId, provisioningStatus, data.selectedAddons, api, installSelectedAddons]);

  // Auto-open the modpack installer once async provisioning finishes.
  useEffect(() => {
    if (
      step !== "done" ||
      !createdId ||
      creationMode !== "modpack" ||
      modpackInstalled ||
      provisioningStatus !== "completed" ||
      hasAutoOpenedModpackRef.current === createdId
    ) {
      return;
    }
    hasAutoOpenedModpackRef.current = createdId;
    let cancelled = false;
    const ensureBranchAndOpen = async () => {
      if (
        data.mode === "advanced" &&
        !modpackBranchRef.current &&
        typeof api.createServerBranch === "function"
      ) {
        try {
          await api.createServerBranch(createdId, { name: "modpack-setup" });
          if (!cancelled) {
            modpackBranchRef.current = "modpack-setup";
            setModpackBranch("modpack-setup");
          }
        } catch {
          // Proceed even if branch already exists or creation is unavailable.
        }
      }
      if (!cancelled) {
        setIsModpackWizardOpen(true);
      }
    };
    void ensureBranchAndOpen();
    return () => {
      cancelled = true;
    };
  }, [step, createdId, creationMode, modpackInstalled, provisioningStatus, data.mode, api]);

  const finalizeModpackBranch = async () => {
    const branchName = modpackBranchRef.current;
    if (!createdId || !branchName || data.mode !== "advanced") {
      setModpackInstalled(true);
      return;
    }
    if (!modpackFinalizeRef.current) {
      modpackFinalizeRef.current = {
        serverId: createdId,
        branchName,
        stage: "commit",
        commitMessage: "Install initial modpack",
        mergeMessage: "chore(modpack): merge initial modpack into main",
        forceReason: "Initial server creation modpack setup",
        statusLabel: "Saving & applying initial modpack to main…",
        titles: [],
      };
    }
    setModpackFinalizing(true);
    setModpackFinalizeError(null);
    try {
      await advanceFinalizeJob(modpackFinalizeRef.current);
      modpackFinalizeRef.current = null;
      modpackBranchRef.current = null;
      setModpackBranch(null);
      setModpackInstalled(true);
      void invalidateServerMutationQueries(queryClient, createdId);
    } catch (finalizeErr) {
      setModpackFinalizeError(
        finalizeErr instanceof Error
          ? finalizeErr.message
          : "Failed to finalize your modpack onto main. Use Retry finalize to try again.",
      );
    } finally {
      setModpackFinalizing(false);
    }
  };

  const handleModpackInstalled = () => {
    if (
      data.mode === "advanced" &&
      modpackBranchRef.current &&
      typeof api.mergeServerCommits === "function"
    ) {
      void finalizeModpackBranch();
      return;
    }
    setModpackInstalled(true);
    if (createdId) {
      void invalidateServerMutationQueries(queryClient, createdId);
    }
  };

  const isModpackAwaitingInstall = creationMode === "modpack" && !modpackInstalled;
  const isModpackWaitingProvisioning =
    isModpackAwaitingInstall && provisioningStatus === "provisioning";

  // Navigation to the console stays blocked until the initial add-ons (or
  // modpack) have been committed, merged into main, deployed live, and the
  // temporary setup branch deleted. A failed finalize keeps the block (and
  // its Retry) in place instead of letting the user into a half-set-up server.
  const needsAdvancedAddons =
    data.mode === "advanced" &&
    data.selectedAddons.length > 0 &&
    typeof api.installFromMarketplace === "function";
  const addonCreationBlocked =
    needsAdvancedAddons &&
    !addonFinalized &&
    (addonFinalizePending || !addonInstallSettled);
  const modpackCreationBlocked =
    creationMode === "modpack" && data.mode === "advanced" && !modpackInstalled;
  const creationBlocked = addonCreationBlocked || modpackCreationBlocked;
  const showCreationChecklist = needsAdvancedAddons || creationMode === "modpack";

  type CreationStageStatus = "done" | "active" | "pending" | "failed";
  const creationStages: Array<{ label: string; status: CreationStageStatus }> = [
    {
      label: "Creating server",
      status:
        provisioningStatus === "failed"
          ? "failed"
          : provisioningStatus === "completed"
            ? "done"
            : "active",
    },
    {
      label: "Installing selected plugins / mods",
      status:
        creationMode === "modpack"
          ? modpackInstalled || modpackFinalizing || modpackFinalizeError
            ? "done"
            : provisioningStatus === "completed"
              ? "active"
              : "pending"
          : addonFinalized || addonInstallSettled || installedAddonTitles.length > 0
            ? "done"
            : installingAddons && !addonFinalizing
              ? "active"
              : "pending",
    },
    {
      label: "Applying changes to main",
      status:
        addonFinalizeError || modpackFinalizeError
          ? "failed"
          : addonFinalizing ||
              modpackFinalizing ||
              addonFinalizePending ||
              (creationMode === "modpack" &&
                data.mode === "advanced" &&
                modpackFinalizeError)
            ? "active"
            : (needsAdvancedAddons && addonFinalized) ||
                (creationMode === "modpack" && modpackInstalled)
              ? "done"
              : "pending",
    },
    {
      label: "Ready",
      status:
        provisioningStatus === "completed" &&
        !addonCreationBlocked &&
        !(creationMode === "modpack" && !modpackInstalled)
          ? "done"
          : "pending",
    },
  ];

  return (
    <div className="w-full min-w-0 max-w-[64rem] mx-auto">
      <div className="flex items-center justify-between mb-6">
        <h2 className="text-xl font-semibold text-text-primary">Create Server</h2>
        <button
          type="button"
          onClick={() => navigate("/servers")}
          className="text-sm text-text-muted hover:text-text-primary cursor-pointer transition-colors"
        >
          &larr; Back to Servers
        </button>
      </div>

      {step !== "done" && (
        <nav aria-label="Server creation steps" className="mb-5 rounded-xl border border-border-subtle bg-surface-card p-4 shadow-2xs">
            <p className="text-sm font-semibold sm:hidden">Step {wizardSteps.findIndex((item) => item.key === step) + 1} of {wizardSteps.length} · {wizardSteps.find((item) => item.key === step)?.label}</p>
            <ol className="hidden sm:flex items-start justify-between">
            {wizardSteps.map((s, i) => {
              const activeIdx = wizardSteps.findIndex((x) => x.key === step);
              const isActive = s.key === step;
              const isCompleted = activeIdx > i;
              const isLast = i === wizardSteps.length - 1;
              return (
                <li key={s.key} className={`flex items-start ${isLast ? "" : "flex-1"}`}>
                  <button
                    type="button"
                    disabled={!isCompleted}
                    aria-current={isActive ? "step" : undefined}
                    onClick={() => {
                      if (isCompleted) setStep(s.key);
                    }}
                    className={`flex flex-col items-center gap-1.5 text-center group shrink-0 ${
                      isCompleted ? "cursor-pointer" : "cursor-default"
                    }`}
                  >
                    <span
                      className={`flex h-7 w-7 items-center justify-center rounded-full border text-xs font-semibold transition-all ${
                        isActive
                          ? "border-accent-primary bg-accent-primary text-accent-contrast-text ring-4 ring-accent-primary/20"
                          : isCompleted
                            ? "border-accent-primary bg-accent-primary/15 text-text-accent group-hover:bg-accent-primary/25"
                            : "border-border-default bg-surface-page text-text-muted"
                      }`}
                    >
                      {isCompleted ? <Icon name="check" size={14} /> : i + 1}
                    </span>
                    <span
                      className={`text-[11px] font-medium whitespace-nowrap transition-colors ${
                        isActive
                          ? "text-text-primary font-semibold"
                          : isCompleted
                            ? "text-text-secondary group-hover:text-text-primary"
                            : "text-text-muted"
                      }`}
                    >
                      {s.label}
                    </span>
                  </button>
                  {!isLast && (
                    <div
                      aria-hidden="true"
                      className={`mt-3.5 h-0.5 flex-1 mx-2 rounded-full transition-colors ${
                        activeIdx > i ? "bg-accent-primary" : "bg-border-subtle"
                      }`}
                    />
                  )}
                </li>
              );
            })}
          </ol>
        </nav>
      )}

      {error && (
        <div role="alert" className="mb-4 p-3 rounded-xl bg-status-danger-bg border border-status-danger/30 text-sm text-status-danger">
          {error}
        </div>
      )}

      {step === "software" && (
        <SoftwareStep
          softwareList={softwareList}
          selected={data.serverType}
          modpackSelected={creationMode === "modpack"}
          modpackDisabled={isWindowsDeferred}
          onSelectModpack={() => {
            if (isWindowsDeferred) return;
            setCreationMode("modpack");
            setStep("modpack");
          }}
          onSelect={(t) => {
            setCreationMode("standard");
            handleSelectModpack(null);
            const shouldRefetchSame =
              data.serverType === t &&
              (versionsState.error || versionsState.versions.length === 0);
            if (shouldRefetchSame) {
              setVersionsRetryKey((k) => k + 1);
            }
            update({
              serverType: t,
                  minecraftVersion: data.serverType === t && creationMode === "standard" ? data.minecraftVersion : "",
              ...(data.serverType !== t ? { selectedAddons: [] } : {}),
            });
            setStep("version");
          }}
        />
      )}

      {step === "modpack" && (
        isWindowsDeferred ? (
          <div className="space-y-4">
            <WindowsDeferredLockedNotice
              feature="Modpack creation"
              testId="create-modpack-step-windows-locked"
            />
            <button
              type="button"
              onClick={() => {
                setCreationMode("standard");
                handleSelectModpack(null);
                setStep("software");
              }}
              className="px-4 py-2 rounded-lg border border-border-default text-text-secondary text-xs font-medium hover:bg-surface-hover transition-colors cursor-pointer"
            >
              Back to Software
            </button>
          </div>
        ) : (
          <ModpackStep
            selectedModpack={selectedModpack}
            onSelectModpack={handleSelectModpack}
            onNext={() => setStep("config")}
            onBack={() => setStep("software")}
          />
        )
      )}

      {step === "version" && (
        <VersionStep
          serverType={data.serverType}
          versions={versionsState.versions}
          loading={versionsLoading}
          error={versionsState.error}
          selected={data.minecraftVersion}
          onSelect={(v) => {
                update({ minecraftVersion: v, ...(data.minecraftVersion !== v ? { selectedAddons: [] } : {}) });
            setStep("config");
          }}
          onBack={() => setStep("software")}
          onRetry={() => setVersionsRetryKey((k) => k + 1)}
        />
      )}

      {step === "config" && (
        <ConfigStep
          data={data}
          hostBudget={hostBudget}
          dockerAvailable={dockerAvailable}
          advancedEnabled={advancedEnabled}
          onChange={update}
          onNext={() => setStep("properties")}
          onBack={() => setStep(creationMode === "modpack" ? "modpack" : "version")}
        />
      )}

      {step === "properties" && (
        <PropertiesStep
          data={data}
          onChange={update}
          onNext={() => setStep(hasAddonsStep ? "addons" : "review")}
          onBack={() => setStep("config")}
        />
      )}

      {step === "addons" && (
        <AddonsStep
          serverType={data.serverType}
          minecraftVersion={data.minecraftVersion}
          selectedAddons={data.selectedAddons}
          onChangeAddons={(selectedAddons) => update({ selectedAddons })}
          onNext={() => setStep("review")}
          onSkip={() => {
            update({ selectedAddons: [] });
            setStep("review");
          }}
          onBack={() => setStep("properties")}
        />
      )}

      {step === "review" && (
        <ReviewStep
          data={data}
              hasAddonsStep={hasAddonsStep}
          creating={createServer.isPending || installingAddons}
          installModpack={creationMode === "modpack"}
          selectedModpack={creationMode === "modpack" ? selectedModpack : null}
          statusMessage={addonInstallStatus}
          onCreate={handleCreate}
          onBack={() => setStep(hasAddonsStep ? "addons" : "properties")}
        />
      )}

      {step === "done" && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border-default bg-surface-card px-5 py-4 shadow-xs">
            <div className="flex items-center gap-3">
              <span
                className={`flex h-8 w-8 items-center justify-center rounded-full ${
                  isModpackWaitingProvisioning
                    ? "bg-status-info-bg text-status-info"
                    : "bg-status-success-bg text-status-success"
                }`}
              >
                {isModpackWaitingProvisioning ? (
                  <span className="h-4 w-4 animate-spin rounded-full border-2 border-status-info/30 border-t-status-info" />
                ) : (
                  <Icon name="check" size={18} />
                )}
              </span>
              <div>
                <h3 className="text-base font-semibold text-text-primary">
                  {modpackInstalled
                    ? "Server & Modpack Ready"
                    : isModpackWaitingProvisioning
                      ? "Setting Up Server…"
                      : "Server Created"}
                </h3>
                <p className="text-xs text-text-muted">
                  {creationMode === "modpack"
                    ? modpackInstalled
                      ? `${data.name} is set up and your modpack has been installed.`
                      : isModpackWaitingProvisioning
                        ? `Finishing ${data.serverType} setup before installing your modpack.`
                        : `${data.name} is ready. Install your selected modpack before starting the server.`
                    : installedAddonTitles.length > 0
                      ? `${data.name} is ready with ${installedAddonTitles.length} installed (${installedAddonTitles.join(", ")}).`
                      : `${data.name} setup summary and live progress.`}
                </p>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {creationMode === "modpack" && !modpackInstalled && provisioningStatus === "completed" && (
                <>
                  <button
                    type="button"
                    data-testid="open-modpack-installer-btn"
                    onClick={() => setIsModpackWizardOpen(true)}
                    className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-semibold transition-colors shadow-xs cursor-pointer"
                  >
                    <Icon name="download" size={14} />
                    {selectedModpack ? "Install Selected Modpack" : "Install Modpack"}
                  </button>
                  {createdId && !modpackCreationBlocked && (
                    <button
                      type="button"
                      data-testid="skip-modpack-open-console-btn"
                      onClick={() => navigate(`/servers/${createdId}/console`)}
                      className="px-3 py-2 rounded-lg text-xs font-medium text-text-muted hover:text-text-primary hover:bg-surface-hover transition-colors cursor-pointer"
                    >
                      Skip modpack &amp; open console
                    </button>
                  )}
                </>
              )}
              {creationMode === "modpack" && modpackInstalled && (
                <>
                  {createdId && (
                    <button
                      type="button"
                      data-testid="done-open-console-btn"
                      onClick={() => navigate(`/servers/${createdId}/console`)}
                      className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-semibold transition-colors shadow-xs cursor-pointer"
                    >
                      <Icon name="terminal" size={14} />
                      Open Console
                    </button>
                  )}
                  <button
                    type="button"
                    data-testid="open-modpack-installer-btn"
                    onClick={() => setIsModpackWizardOpen(true)}
                    className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg border border-accent-primary/40 bg-accent-primary/10 hover:bg-accent-primary/20 text-text-accent text-xs font-semibold transition-colors cursor-pointer"
                  >
                    <Icon name="download" size={14} />
                    Re-run Modpack Installer
                  </button>
                </>
              )}
              <button
                type="button"
                onClick={() => navigate("/servers")}
                className="px-4 py-2 rounded-lg border border-border-default text-text-secondary text-xs font-medium hover:bg-surface-hover transition-colors cursor-pointer"
              >
                Back to List
              </button>
            </div>
          </div>

          {showCreationChecklist && (
            <div
              data-testid="creation-progress-checklist"
              className="rounded-xl border border-border-default bg-surface-card px-4 py-3"
            >
              <ol className="space-y-1.5">
                {creationStages.map((stage) => (
                  <li
                    key={stage.label}
                    data-testid={`creation-stage-${stage.label}`}
                    data-status={stage.status}
                    className="flex items-center gap-2.5 text-sm"
                  >
                    <span className="flex h-5 w-5 shrink-0 items-center justify-center">
                      {stage.status === "done" ? (
                        <span className="flex h-5 w-5 items-center justify-center rounded-full bg-status-success-bg text-status-success">
                          <Icon name="check" size={12} />
                        </span>
                      ) : stage.status === "active" ? (
                        <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-status-info/30 border-t-status-info" />
                      ) : stage.status === "failed" ? (
                        <span className="flex h-5 w-5 items-center justify-center rounded-full bg-status-danger-bg text-status-danger">
                          <Icon name="x" size={12} />
                        </span>
                      ) : (
                        <span className="h-1.5 w-1.5 rounded-full bg-text-muted/50" />
                      )}
                    </span>
                    <span
                      className={
                        stage.status === "active" || stage.status === "failed"
                          ? "font-medium text-text-primary"
                          : stage.status === "done"
                            ? "text-text-secondary"
                            : "text-text-muted"
                      }
                    >
                      {stage.label}
                    </span>
                  </li>
                ))}
              </ol>
            </div>
          )}

          {isModpackWaitingProvisioning && (
            <div
              role="status"
              data-testid="modpack-waiting-provisioning-banner"
              className="flex items-center gap-2.5 rounded-xl border border-status-info-border bg-status-info-bg px-4 py-3 text-xs text-status-info"
            >
              <span className="h-3.5 w-3.5 shrink-0 animate-spin rounded-full border-2 border-status-info/30 border-t-status-info" />
              <span>
                Setting up {data.serverType}… Modpack installer will open automatically once setup
                finishes.
              </span>
            </div>
          )}

          {modpackFinalizing && (
            <div
              role="status"
              data-testid="modpack-finalizing-banner"
              className="flex items-center gap-2.5 rounded-xl border border-status-info-border bg-status-info-bg px-4 py-3 text-xs text-status-info"
            >
              <span className="h-3.5 w-3.5 shrink-0 animate-spin rounded-full border-2 border-status-info/30 border-t-status-info" />
              <span>Finalizing modpack onto main branch…</span>
            </div>
          )}

          {modpackFinalizeError && (
            <div
              role="alert"
              data-testid="modpack-finalize-error"
              className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-status-warning/30 bg-status-warning-bg px-4 py-3 text-left text-xs text-status-warning"
            >
              <span>
                Your modpack is installed on a temporary branch, but it has not been merged into
                main yet. {modpackFinalizeError}
              </span>
              <button
                type="button"
                data-testid="retry-modpack-finalize-btn"
                onClick={() => void finalizeModpackBranch()}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-semibold transition-colors cursor-pointer"
              >
                Retry finalize
              </button>
            </div>
          )}

          {addonFinalizing && (
            <div
              role="status"
              data-testid="addons-finalizing-banner"
              className="flex items-center gap-2.5 rounded-xl border border-status-info-border bg-status-info-bg px-4 py-3 text-xs text-status-info"
            >
              <span className="h-3.5 w-3.5 shrink-0 animate-spin rounded-full border-2 border-status-info/30 border-t-status-info" />
              <span>{addonInstallStatus ?? "Saving & applying initial plugins to main…"}</span>
            </div>
          )}

          {addonFinalizeError && (
            <div
              role="alert"
              data-testid="addons-finalize-error"
              className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-status-warning/30 bg-status-warning-bg px-4 py-3 text-left text-xs text-status-warning"
            >
              <span>
                Your initial add-ons need one more step to finish setting up.{" "}
                {addonFinalizeError}
              </span>
              {addonFinalizePending && (
                <button
                  type="button"
                  data-testid="retry-addons-finalize-btn"
                  onClick={() => void finalizeInitialAddons()}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-semibold transition-colors cursor-pointer"
                >
                  Retry finalize
                </button>
              )}
            </div>
          )}

          {failedAddonTitles.length > 0 && (
            <div
              role="alert"
              className="rounded-xl border border-status-warning/30 bg-status-warning-bg px-4 py-3 text-left text-xs text-status-warning"
            >
              <div className="font-semibold mb-1">
                Some optional add-ons could not be installed automatically:
              </div>
              <ul className="list-disc list-inside space-y-0.5">
                {failedAddonTitles.map((f) => (
                  <li key={f.title}>
                    {f.title}: {f.error}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {createdId && (
            <ProvisioningProgress
              serverId={createdId}
              serverName={data.name}
              serverType={data.serverType}
              minecraftVersion={data.minecraftVersion}
              mode={data.mode}
              port={Number(data.port) || 25565}
              initialSnapshot={createdSnapshot}
              enablePollingFallback
              hideCompletionActions={
                creationBlocked || installingAddons || isModpackAwaitingInstall
              }
              onStatusChange={setProvisioningStatus}
              onOpenConsole={() => navigate(`/servers/${createdId}/console`)}
            />
          )}

          {createdId && creationMode === "modpack" && (
            <ModpackInstallWizardModal
              serverId={createdId}
          serverName={data.name}
              branch={modpackBranch ?? undefined}
              serverMode={data.mode}
              serverStatus="stopped"
              initialFile={selectedModpack?.source === "file" ? selectedModpack.file : null}
              initialModrinthVersion={
                selectedModpack?.source === "modrinth"
                  ? selectedModpack
                  : null
              }
              isOpen={isModpackWizardOpen}
              onClose={() => setIsModpackWizardOpen(false)}
              onInstalled={() => handleModpackInstalled()}
            />
          )}
        </div>
      )}
    </div>
  );
}

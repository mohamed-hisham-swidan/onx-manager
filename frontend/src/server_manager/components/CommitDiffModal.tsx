import { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { Modal } from "@/components/ui/Modal";
import { isPluginLoader } from "@/server_manager/utils/loaderCapabilities";
import { createAuthenticatedApi } from "@/services/api";
import { Icon } from "@/components/ui/Icon";
import { formatServerTypeLabel } from "@/server_manager/utils/versioningFormat";
import type { DiffResponse } from "@/server_manager/types";

function getModName(m: string | { filename: string }): string {
  return typeof m === "string" ? m : m.filename;
}

interface CommitDiffModalProps {
  isOpen: boolean;
  onClose: () => void;
  serverId: string;
  fromCommitId: string;
  toCommitId: string;
  parentCommitIds?: string[];
  headCommitId?: string | null;
  inline?: boolean;
  serverType?: string;
  minecraftVersion?: string;
}

export function CommitDiffModal({
  isOpen,
  onClose,
  serverId,
  fromCommitId,
  toCommitId,
  parentCommitIds,
  headCommitId,
  inline = false,
  serverType,
  minecraftVersion,
}: CommitDiffModalProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const [activeFrom, setActiveFrom] = useState(fromCommitId);
  const [activeTo, setActiveTo] = useState(toCommitId);
  const [diff, setDiff] = useState<DiffResponse | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<"summary" | "configs" | "mods" | "env">("summary");
  const requestSeqRef = useRef(0);
  const resetKey = `${isOpen}:${fromCommitId}:${toCommitId}`;
  const [prevResetKey, setPrevResetKey] = useState(resetKey);
  if (isOpen && resetKey !== prevResetKey) {
    setPrevResetKey(resetKey);
    setActiveFrom(fromCommitId);
    setActiveTo(toCommitId);
    setActiveTab("summary");
  }

  const loadDiff = useCallback(async () => {
    const seq = ++requestSeqRef.current;
    setIsLoading(true);
    setError(null);
    try {
      const data = await api.diffCommits(serverId, activeFrom, activeTo);
      if (seq !== requestSeqRef.current) return;
      setDiff(data);
    } catch (err: unknown) {
      if (seq !== requestSeqRef.current) return;
      const msg = err instanceof Error ? err.message : "Failed to load commit diff.";
      setError(msg);
      setDiff(null);
    } finally {
      if (seq === requestSeqRef.current) {
        setIsLoading(false);
      }
    }
  }, [serverId, activeFrom, activeTo, api]);

  useEffect(() => {
    let alive = true;
    if (isOpen && activeFrom && activeTo) {
      void Promise.resolve().then(() => {
        if (alive) {
          void loadDiff();
        }
      });
    }
    return () => {
      alive = false;
      requestSeqRef.current += 1;
    };
  }, [isOpen, activeFrom, activeTo, loadDiff]);

  if (!isOpen) return null;

  const loader = diff?.server_type?.to || diff?.server_type?.new || serverType || diff?.target_version?.split(" ")[0];
  const addonLabel = isPluginLoader(formatServerTypeLabel(loader)) ? "Plugins" : "Mods";
  const runtimeLabel = diff?.target_version || [formatServerTypeLabel(loader), minecraftVersion].filter(Boolean).join(" ");
  // Counts for tabs
  const modsAdded = diff?.mods?.added || [];
  const modsRemoved = diff?.mods?.removed || [];
  const modsModified = diff?.mods?.modified || [];
  const totalModChanges = modsAdded.length + modsRemoved.length + modsModified.length;

  const toStringList = (val: unknown): string[] => {
    if (!val) return [];
    if (Array.isArray(val)) return val.map(String);
    if (typeof val === "object") return Object.keys(val as Record<string, unknown>);
    return [];
  };

  const configsAdded: string[] = toStringList(diff?.configs?.added);
  const configsModified: string[] = toStringList(diff?.configs?.modified);
  const configsDeleted: string[] = toStringList(diff?.configs?.removed);
  const totalConfigChanges = configsAdded.length + configsModified.length + configsDeleted.length;

  const envAdded: string[] = diff?.env_vars?.added ? Object.keys(diff.env_vars.added) : [];
  const envModified: string[] = diff?.env_vars?.modified ? Object.keys(diff.env_vars.modified) : [];
  const envDeleted: string[] = diff?.env_vars?.removed ? Object.keys(diff.env_vars.removed) : [];
  const totalEnvChanges = envAdded.length + envModified.length + envDeleted.length;

  const isComparingToHead = Boolean(headCommitId && activeTo === headCommitId && activeFrom === toCommitId);
  const hasMultipleParents = Boolean(parentCommitIds && parentCommitIds.length > 1);

  const comparison = (
    <span className="font-mono">
      <span className="text-accent-primary font-bold">{activeFrom.slice(0, 8)}</span>
      {" → "}
      <span className="text-status-success font-bold">{activeTo.slice(0, 8)}</span>
    </span>
  );
  const content = (
      <div className="space-y-4 flex flex-1 flex-col min-h-0">
        {(hasMultipleParents || (headCommitId && headCommitId !== toCommitId)) && (
          <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border-subtle bg-surface-page p-2 text-xs">
            {hasMultipleParents && parentCommitIds && (
              <div className="flex items-center gap-1.5">
                <span className="text-text-muted">Base parent:</span>
                {parentCommitIds.map((pid, idx) => (
                  <button
                    key={pid}
                    type="button"
                    onClick={() => {
                      setActiveFrom(pid);
                      setActiveTo(toCommitId);
                    }}
                    className={`rounded px-2 py-0.5 font-mono cursor-pointer ${
                      activeFrom === pid && activeTo === toCommitId
                        ? "bg-accent-primary text-accent-contrast-text"
                        : "border border-border-default bg-surface-card text-text-secondary hover:bg-surface-hover"
                    }`}
                  >
                    Parent {idx + 1} ({pid.slice(0, 7)})
                  </button>
                ))}
              </div>
            )}
            {headCommitId && headCommitId !== toCommitId && (
              <button
                type="button"
                onClick={() => {
                  if (isComparingToHead) {
                    setActiveFrom(fromCommitId);
                    setActiveTo(toCommitId);
                  } else {
                    setActiveFrom(toCommitId);
                    setActiveTo(headCommitId);
                  }
                }}
                className={`ml-auto rounded px-2.5 py-0.5 font-medium cursor-pointer ${
                  isComparingToHead
                    ? "bg-accent-primary text-accent-contrast-text"
                    : "border border-border-default bg-surface-card text-text-secondary hover:bg-surface-hover"
                }`}
              >
                {isComparingToHead ? "Showing: vs HEAD" : "Compare vs HEAD"}
              </button>
            )}
          </div>
        )}

        {/* Error Alert */}
        {error && (
          <div role="alert" className="notice-danger flex items-center gap-2">
            <Icon name="alert" size={16} className="shrink-0" />
            <span className="flex-1">{error}</span>
          </div>
        )}

        {/* Tabs */}
        <div role="tablist" className="flex flex-wrap items-center gap-1 border-b border-border-default pb-2 text-xs">
          <button
            type="button"
            aria-selected={activeTab === "summary"}
            onClick={() => setActiveTab("summary")}
            className={`px-3 py-1.5 rounded font-medium transition-colors ${
              activeTab === "summary"
                ? "bg-accent-primary text-accent-contrast-text"
                : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
            }`}
          >
            Summary
          </button>
          <button
            type="button"
            aria-selected={activeTab === "configs"}
            onClick={() => setActiveTab("configs")}
            className={`px-3 py-1.5 rounded font-medium transition-colors ${
              activeTab === "configs"
                ? "bg-accent-primary text-accent-contrast-text"
                : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
            }`}
          >
            Config Files ({totalConfigChanges})
          </button>
          <button
            type="button"
            aria-selected={activeTab === "mods"}
            onClick={() => setActiveTab("mods")}
            className={`px-3 py-1.5 rounded font-medium transition-colors ${
              activeTab === "mods"
                ? "bg-accent-primary text-accent-contrast-text"
                : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
            }`}
          >
            {addonLabel} ({totalModChanges})
          </button>
          <button
            type="button"
            aria-selected={activeTab === "env"}
            onClick={() => setActiveTab("env")}
            className={`px-3 py-1.5 rounded font-medium transition-colors ${
              activeTab === "env"
                ? "bg-accent-primary text-accent-contrast-text"
                : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
            }`}
          >
            Env Vars ({totalEnvChanges})
          </button>
        </div>

        {/* Diff Content */}
        <div className={`flex-1 overflow-y-auto space-y-4 ${inline ? "min-h-0" : "min-h-[280px]"}`}>
          {isLoading ? (
            <div className="flex items-center justify-center p-12 text-xs text-text-muted italic">
              Calculating commit diff...
            </div>
          ) : !diff ? (
            <div className="flex items-center justify-center p-12 text-xs text-text-muted italic">
              No diff data available.
            </div>
          ) : (
            <>
              {activeTab === "summary" && (
                <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-text-secondary">
                  {diff.server_type && <span>Server type: {formatServerTypeLabel(diff.server_type.from ?? diff.server_type.old)} → {formatServerTypeLabel(diff.server_type.to ?? diff.server_type.new)}</span>}
                  {diff.minecraft_version && <span>Minecraft: {diff.minecraft_version.from ?? diff.minecraft_version.old} → {diff.minecraft_version.to ?? diff.minecraft_version.new}</span>}
                  {diff.loader_version && <span>Loader: {diff.loader_version.from} → {diff.loader_version.to}</span>}
                  {diff.core_jar_changed && <span>Server JAR changed</span>}
                  {!diff.server_type && !diff.minecraft_version && !diff.loader_version && !diff.core_jar_changed && (
                    <span>{diff.version_changed ? "Runtime changed" : "Runtime unchanged"}{runtimeLabel && " · " + runtimeLabel}</span>
                  )}
                </div>
              )}
              {(activeTab === "summary" || activeTab === "configs") && (
                <div className="divide-y divide-border-subtle text-xs">
                  {totalConfigChanges === 0 && (activeTab === "configs" || !diff.has_changes) && (
                    <p className="py-2 text-text-muted">No configuration file modifications between these commits.</p>
                  )}
                  {([
                    ["Added", "+", configsAdded, "text-status-success bg-status-success-bg"],
                    ["Modified", "~", configsModified, "text-status-warning bg-status-warning-bg"],
                    ["Removed", "-", configsDeleted, "text-status-danger bg-status-danger-bg"],
                  ] as const).map(([label, mark, paths, tone]) => paths.map((path) => {
                    const stats = diff.configs.line_changes?.[path];
                    return (
                      <div key={path} className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 py-2">
                        <span className={"w-16 shrink-0 rounded py-0.5 text-center font-medium " + tone}>{label}</span>
                        <code className="min-w-0 flex-1 break-all">{mark} {path}</code>
                        {stats && <span className="flex gap-2 font-mono tabular-nums">
                          <span className="text-status-success">+{stats.added}</span>
                          <span className="text-status-danger">−{stats.removed}</span>
                        </span>}
                        {path === "server.properties" && diff.configs.property_changes?.map((line, index) => (
                          <code key={index} className={"w-full rounded px-2 py-0.5 " + (line.startsWith("+")
                            ? "bg-status-success-bg text-status-success" : "bg-status-danger-bg text-status-danger")}>
                            {line}
                          </code>
                        ))}
                      </div>
                    );
                  }))}
                </div>
              )}
              {activeTab === "summary" && totalModChanges > 0 && <button type="button" onClick={() => setActiveTab("mods")} className="text-left text-xs text-accent-primary">{addonLabel}: {modsAdded.length} added, {modsModified.length} updated, {modsRemoved.length} removed</button>}
              {activeTab === "summary" && totalEnvChanges > 0 && <button type="button" onClick={() => setActiveTab("env")} className="text-left text-xs text-accent-primary">Environment: {envAdded.length} added, {envModified.length} updated, {envDeleted.length} removed</button>}

              {/* MODS TAB */}
              {activeTab === "mods" && (
                <div className="space-y-3 text-xs">
                  {totalModChanges === 0 ? (
                    <div className="p-8 text-center text-text-muted italic">
                      No {addonLabel === "Plugins" ? "plugin" : "mod"} changes between these commits.
                    </div>
                  ) : (
                    <>
                      {modsAdded.length > 0 && (
                        <div>
                          <span className="text-[11px] font-semibold text-status-success block mb-1">
                            Added {addonLabel} ({modsAdded.length})
                          </span>
                          <div className="flex flex-wrap gap-1.5">
                            {modsAdded.map((mod, idx) => {
                              const name = getModName(mod);
                              return (
                                <span key={`${name}-${idx}`} className="px-2 py-1 rounded bg-status-success-bg text-status-success border border-status-success-border font-mono text-[11px]">
                                  + {name}
                                </span>
                              );
                            })}
                          </div>
                        </div>
                      )}

                      {modsRemoved.length > 0 && (
                        <div>
                          <span className="text-[11px] font-semibold text-status-danger block mb-1">
                            Removed {addonLabel} ({modsRemoved.length})
                          </span>
                          <div className="flex flex-wrap gap-1.5">
                            {modsRemoved.map((mod, idx) => {
                              const name = getModName(mod);
                              return (
                                <span key={`${name}-${idx}`} className="px-2 py-1 rounded bg-status-danger-bg text-status-danger border border-status-danger-border font-mono text-[11px]">
                                  - {name}
                                </span>
                              );
                            })}
                          </div>
                        </div>
                      )}

                      {modsModified.length > 0 && (
                        <div>
                          <span className="text-[11px] font-semibold text-status-warning block mb-1">
                            Updated {addonLabel} ({modsModified.length})
                          </span>
                          <div className="flex flex-wrap gap-1.5">
                            {modsModified.map((mod, idx) => {
                              const name = getModName(mod);
                              return (
                                <span key={`${name}-${idx}`} className="px-2 py-1 rounded bg-status-warning-bg text-status-warning border border-status-warning-border font-mono text-[11px]">
                                  ~ {name}
                                </span>
                              );
                            })}
                          </div>
                        </div>
                      )}
                    </>
                  )}
                </div>
              )}

              {/* ENV VARS TAB */}
              {activeTab === "env" && (
                <div className="space-y-3 text-xs">
                  {totalEnvChanges === 0 ? (
                    <div className="p-8 text-center text-text-muted italic">
                      No environment variable differences between these commits.
                    </div>
                  ) : (
                    <>
                      {envAdded.length > 0 && (
                        <div>
                          <span className="text-[11px] font-semibold text-status-success block mb-1">
                            Added Variables ({envAdded.length})
                          </span>
                          <div className="space-y-1 font-mono">
                            {envAdded.map((key) => (
                              <div key={key} className="p-2 rounded bg-status-success-bg border border-status-success-border text-status-success">
                                + {key} = {diff.env_vars?.added?.[key]}
                              </div>
                            ))}
                          </div>
                        </div>
                      )}

                      {envModified.length > 0 && (
                        <div>
                          <span className="text-[11px] font-semibold text-status-warning block mb-1">
                            Modified Variables ({envModified.length})
                          </span>
                          <div className="space-y-1 font-mono">
                            {envModified.map((key) => {
                              const change = diff.env_vars?.modified?.[key] as
                                | { from?: string; to?: string }
                                | Record<string, string>
                                | undefined;
                              const fromVal = change && "from" in change ? change.from : "";
                              const toVal = change && "to" in change ? change.to : "";
                              return (
                                <div key={key} className="p-2 rounded bg-status-warning-bg border border-status-warning-border text-status-warning">
                                  ~ {key}: <span className="line-through text-status-danger mr-1">{fromVal}</span> → <span className="font-bold text-status-success">{toVal}</span>
                                </div>
                              );
                            })}
                          </div>
                        </div>
                      )}

                      {envDeleted.length > 0 && (
                        <div>
                          <span className="text-[11px] font-semibold text-status-danger block mb-1">
                            Deleted Variables ({envDeleted.length})
                          </span>
                          <div className="space-y-1 font-mono">
                            {envDeleted.map((key) => (
                              <div key={key} className="p-2 rounded bg-status-danger-bg border border-status-danger-border text-status-danger">
                                - {key}
                              </div>
                            ))}
                          </div>
                        </div>
                      )}
                    </>
                  )}
                </div>
              )}
            </>
          )}
        </div>

      </div>
  );

  return inline ? (
    <div className="min-w-0 space-y-3 rounded-lg border border-border-subtle bg-surface-page p-3">
      <p className="text-xs text-text-muted">Changes: {comparison}</p>
      {content}
    </div>
  ) : (
    <Modal
      open={isOpen}
      onClose={onClose}
      title="Commit Diff Inspector"
      description={comparison}
      size="2xl"
      bodyClassName="flex flex-col overflow-hidden"
      closeButtonAriaLabel="Close modal"
      footer={
        <div className="flex justify-end">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-border-default bg-surface-muted px-4 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover hover:text-text-primary cursor-pointer"
          >
            Close
          </button>
        </div>
      }
    >
      {content}
    </Modal>
  );
}

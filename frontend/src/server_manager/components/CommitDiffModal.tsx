import { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { Modal } from "@/components/ui/Modal";
import { DiffPanel } from "./versioning/DiffPanel";
import { createAuthenticatedApi } from "@/services/api";
import { Icon } from "@/components/ui/Icon";
import type { DiffResponse } from "@/server_manager/types";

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
  const requestSeqRef = useRef(0);
  const resetKey = `${isOpen}:${fromCommitId}:${toCommitId}`;
  const [prevResetKey, setPrevResetKey] = useState(resetKey);
  if (isOpen && resetKey !== prevResetKey) {
    setPrevResetKey(resetKey);
    setActiveFrom(fromCommitId);
    setActiveTo(toCommitId);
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

        <DiffPanel key={resetKey} diff={diff} inline={inline} isLoading={isLoading}
          serverType={serverType} minecraftVersion={minecraftVersion} />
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

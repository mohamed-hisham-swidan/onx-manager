import { createContext, useContext, useLayoutEffect } from "react";
import type { ServerMode } from "@/server_manager/types";

export interface ServerBranchContextValue {
  /** Selected branch name. */
  branch: string;
  /** Select a branch; updates the header selector and branch-scoped pages. */
  setBranch: (branch: string) => void;
  selectedDataTemplateId: string;
  setSelectedDataTemplateId: (id: string) => void;
  /** True when the server has a native Git repository with branch worktrees. */
  gitBacked: boolean;
  /** Resolved server mode ('simple' | 'advanced'), if provided by ServerShell. */
  serverMode?: ServerMode;
  /** Real protection flag of the `main` branch, when known. */
  isMainProtected?: boolean;
  setBranchDraft?: (label: string | null) => void;
}

export const ServerBranchContext =
  createContext<ServerBranchContextValue | null>(null);

export function useServerBranchContext(): ServerBranchContextValue | null {
  return useContext(ServerBranchContext);
}

export function useBranchDraft(label: string | null) {
  const setDraft = useServerBranchContext()?.setBranchDraft;
  useLayoutEffect(() => {
    if (!setDraft || !label) return;
    setDraft(label);
    return () => setDraft(null);
  }, [label, setDraft]);
}

export type MainSyncState = "current" | "sync" | "conflict" | "dirty_main" | "diverged";

export function resolveMainSyncState(
  authoritative: MainSyncState | null | undefined,
  mainHeadSha: string | null | undefined,
  liveCommitSha: string | null | undefined,
): MainSyncState | null {
  if (authoritative) return authoritative;
  if (mainHeadSha && liveCommitSha) {
    return mainHeadSha === liveCommitSha ? "current" : "sync";
  }
  return null;
}

export function isLiveSyncConflictError(err: unknown): boolean {
  if (!err || typeof err !== "object") return false;
  const rec = err as {
    code?: unknown;
    error_code?: unknown;
    message?: unknown;
    detail?: unknown;
  };
  if (rec.code === "LIVE_SYNC_CONFLICT" || rec.error_code === "LIVE_SYNC_CONFLICT") {
    return true;
  }
  if (rec.detail && typeof rec.detail === "object") {
    const detail = rec.detail as Record<string, unknown>;
    if (detail.code === "LIVE_SYNC_CONFLICT" || detail.error_code === "LIVE_SYNC_CONFLICT") {
      return true;
    }
    if (detail.details && typeof detail.details === "object") {
      const nested = detail.details as Record<string, unknown>;
      if (nested.code === "LIVE_SYNC_CONFLICT") return true;
    }
  }
  return typeof rec.message === "string" && rec.message.includes("LIVE_SYNC_CONFLICT");
}

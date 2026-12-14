export type ModpackArchiveProgressStatus = "downloading" | "stalled" | "retrying";

export interface ModpackArchiveProgress {
  bytesDone: number;
  bytesTotal: number | null;
  speedBps: number;
  status?: ModpackArchiveProgressStatus;
  retryAttempt?: number;
  maxRetries?: number;
}

const listeners = new Map<string, (progress: ModpackArchiveProgress) => void>();

export function listenForModpackArchiveProgress(
  serverId: string,
  inspectionId: string,
  listener: (progress: ModpackArchiveProgress) => void,
): () => void {
  const key = `${serverId}:${inspectionId}`;
  listeners.set(key, listener);
  return () => { listeners.delete(key); };
}

export function dispatchModpackArchiveProgress(event: Record<string, unknown>): void {
  const { server_id, inspection_id, bytes_done, bytes_total, speed_bps } = event;
  if (
    typeof server_id !== "string" || typeof inspection_id !== "string" ||
    typeof bytes_done !== "number" || typeof speed_bps !== "number" ||
    (bytes_total !== null && typeof bytes_total !== "number")
  ) return;
  const rawStatus = event.status;
  const status: ModpackArchiveProgressStatus =
    rawStatus === "stalled" || rawStatus === "retrying" ? rawStatus : "downloading";
  listeners.get(`${server_id}:${inspection_id}`)?.({
    bytesDone: bytes_done,
    bytesTotal: bytes_total,
    speedBps: speed_bps,
    status,
    retryAttempt: typeof event.retry_attempt === "number" ? event.retry_attempt : 0,
    maxRetries: typeof event.max_retries === "number" ? event.max_retries : 3,
  });
}

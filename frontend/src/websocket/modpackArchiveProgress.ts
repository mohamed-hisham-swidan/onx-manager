export interface ModpackArchiveProgress {
  bytesDone: number;
  bytesTotal: number | null;
  speedBps: number;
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
  listeners.get(`${server_id}:${inspection_id}`)?.({
    bytesDone: bytes_done,
    bytesTotal: bytes_total,
    speedBps: speed_bps,
  });
}

import { useState } from "react";

/**
 * Applies a server-provided value to local draft state once per distinct
 * source object, using React's render-phase state adjustment pattern.
 * Application is skipped while the local form is dirty so background
 * refetches never overwrite in-progress edits.
 */
export function useSyncedDraft<T>(
  source: T | null | undefined,
  isDirty: boolean,
  apply: (source: T) => void,
): void {
  const [syncedSource, setSyncedSource] = useState<T | null | undefined>(undefined);
  if (source && !isDirty && syncedSource !== source) {
    setSyncedSource(source);
    apply(source);
  }
}

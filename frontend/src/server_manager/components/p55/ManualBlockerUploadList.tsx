import { useState } from "react";
import { FullAreaDropOverlay } from "@/components/ui/FullAreaDropOverlay";
import { Icon } from "@/components/ui/Icon";
import type { ManualDownloadBlockerItem } from "@/server_manager/types";

export interface ManualBlockerUploadListProps {
  blockers: ManualDownloadBlockerItem[];
  resolvedKeys?: Record<string, boolean>;
  onUploadFile: (blocker: ManualDownloadBlockerItem, file: File) => Promise<void>;
  title?: string;
  description?: string;
  testId?: string;
  inputTestIdPrefix?: string;
}

export function getManualBlockerKey(blocker: ManualDownloadBlockerItem): string {
  return `${blocker.path}|${blocker.file_id ?? "none"}`;
}

function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes <= 0) return "—";
  const units = ["B", "KB", "MB", "GB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value >= 10 ? 1 : 2)} ${units[unit]}`;
}

function baseFilename(value: string): string {
  const parts = value.split("/");
  return (parts[parts.length - 1] ?? value).trim().toLowerCase();
}

function matchDroppedFilesToBlockers(
  droppedFiles: File[],
  unresolved: ManualDownloadBlockerItem[],
): {
  matches: Array<{ blocker: ManualDownloadBlockerItem; file: File }>;
  unmatched: File[];
} {
  const remaining = [...unresolved];
  const matches: Array<{ blocker: ManualDownloadBlockerItem; file: File }> = [];
  const unmatched: File[] = [];

  for (const file of droppedFiles) {
    const fileName = file.name.trim().toLowerCase();
    const fileStem = fileName.replace(/\.(jar|zip)$/i, "");

    // 1. Exact filename or path basename match
    let idx = remaining.findIndex(
      (b) =>
        baseFilename(b.filename || "") === fileName ||
        baseFilename(b.path || "") === fileName,
    );

    // 2. Partial stem match (e.g., CurseForge download renamed slightly)
    if (idx === -1 && fileStem.length >= 4) {
      idx = remaining.findIndex((b) => {
        const expected = baseFilename(b.filename || b.path || "").replace(
          /\.(jar|zip)$/i,
          "",
        );
        return (
          expected.length >= 4 &&
          (expected.includes(fileStem) || fileStem.includes(expected))
        );
      });
    }

    // 3. Exact byte size match when unambiguous
    if (idx === -1 && file.size > 0) {
      const sizeMatches = remaining.filter((b) => b.expected_size === file.size);
      if (sizeMatches.length === 1) {
        idx = remaining.indexOf(sizeMatches[0]);
      }
    }

    // 4. Single remaining blocker + single dropped file fallback
    if (idx === -1 && remaining.length === 1 && droppedFiles.length === 1) {
      idx = 0;
    }

    if (idx !== -1) {
      const [blocker] = remaining.splice(idx, 1);
      matches.push({ blocker, file });
    } else {
      unmatched.push(file);
    }
  }

  return { matches, unmatched };
}

/**
 * Shared manual-download blocker list used by both ModpackInstallWizardModal
 * and SafeUpgradeWizardModal.
 *
 * Wraps the entire list in `<FullAreaDropOverlay>` so dropping one or more
 * `.jar`/`.zip` files auto-matches and uploads them with independent per-row
 * spinners and error messages.
 */
export function ManualBlockerUploadList({
  blockers,
  resolvedKeys = {},
  onUploadFile,
  title = "Manual Downloads Required",
  description = "Download the files below from their project page, then drop them anywhere on this list or pick them per row.",
  testId = "manual-blocker-upload-list",
  inputTestIdPrefix = "manual-upload-input-",
}: ManualBlockerUploadListProps) {
  const [uploadingKeys, setUploadingKeys] = useState<Record<string, boolean>>({});
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const [dropNotice, setDropNotice] = useState<string | null>(null);

  if (blockers.length === 0) return null;

  const isBlockerResolved = (blocker: ManualDownloadBlockerItem) =>
    blocker.resolved || Boolean(resolvedKeys[getManualBlockerKey(blocker)]);

  const unresolvedBlockers = blockers.filter((b) => !isBlockerResolved(b));

  async function runSingleUpload(blocker: ManualDownloadBlockerItem, file: File) {
    const key = getManualBlockerKey(blocker);
    setUploadingKeys((prev) => ({ ...prev, [key]: true }));
    setRowErrors((prev) => {
      if (!(key in prev)) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
    try {
      await onUploadFile(blocker, file);
    } catch (error) {
      const message =
        error instanceof Error ? error.message : "Manual upload failed";
      setRowErrors((prev) => ({ ...prev, [key]: message }));
    } finally {
      setUploadingKeys((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    }
  }

  function handleDropFiles(files: File[]) {
    setDropNotice(null);
    const eligible = files.filter((f) => /\.(jar|zip)$/i.test(f.name));
    if (eligible.length === 0) {
      setDropNotice("Drop .jar or .zip files matching the required downloads below.");
      return;
    }
    const { matches, unmatched } = matchDroppedFilesToBlockers(
      eligible,
      unresolvedBlockers,
    );
    if (matches.length === 0) {
      setDropNotice(
        `Couldn't match ${eligible.map((f) => f.name).join(", ")} to an unresolved file. Use the row file picker instead.`,
      );
      return;
    }
    if (unmatched.length > 0) {
      setDropNotice(
        `Uploaded ${matches.length} matched file(s). Unmatched: ${unmatched.map((f) => f.name).join(", ")}.`,
      );
    }
    for (const { blocker, file } of matches) {
      void runSingleUpload(blocker, file);
    }
  }

  return (
    <FullAreaDropOverlay
      onDropFiles={handleDropFiles}
      disabled={unresolvedBlockers.length === 0}
      title="Drop .jar or .zip files to verify"
      description="Files are matched automatically to the required downloads below."
      containerTestId={testId}
      overlayTestId={`${testId}-drop-overlay`}
      className="rounded-xl border border-status-warning-border bg-status-warning-bg/40 p-4 space-y-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Icon name="alert" size={16} className="text-status-warning" />
          <h4 className="text-sm font-bold text-text-primary">{title}</h4>
        </div>
        <span className="rounded-full border border-status-warning-border bg-surface-card px-2 py-0.5 text-[11px] font-semibold text-text-secondary">
          {unresolvedBlockers.length} remaining
        </span>
      </div>

      <p className="text-xs text-text-secondary">{description}</p>

      {dropNotice && (
        <div
          data-testid="manual-blocker-drop-notice"
          className="flex items-center justify-between gap-2 rounded-lg border border-status-warning-border bg-surface-card px-3 py-1.5 text-xs text-status-warning"
        >
          <span>{dropNotice}</span>
          <button
            type="button"
            aria-label="Dismiss drop notice"
            onClick={() => setDropNotice(null)}
            className="text-text-muted hover:text-text-primary cursor-pointer"
          >
            <Icon name="x" size={12} />
          </button>
        </div>
      )}

      <div className="space-y-2">
        {blockers.map((blocker, index) => {
          const key = getManualBlockerKey(blocker);
          const resolved = isBlockerResolved(blocker);
          const isUploading = Boolean(uploadingKeys[key]);
          const rowError = rowErrors[key];
          const hashHint = blocker.expected_sha1
            ? `sha1 ${blocker.expected_sha1.slice(0, 12)}`
            : blocker.expected_sha512
              ? `sha512 ${blocker.expected_sha512.slice(0, 12)}`
              : null;

          return (
            <div
              key={key}
              data-testid={`manual-blocker-row-${blocker.file_id ?? index}`}
              className="rounded-lg border border-border-subtle bg-surface-card p-3 space-y-2"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0">
                  <p className="text-xs font-semibold text-text-primary break-all">
                    {blocker.filename || blocker.path}
                  </p>
                  <p className="font-mono text-[10px] text-text-muted break-all">
                    {blocker.path}
                  </p>
                </div>
                {resolved ? (
                  <span className="inline-flex items-center gap-1 rounded-full border border-status-success-border bg-status-success-bg px-2 py-0.5 text-[10px] font-semibold text-status-success">
                    <Icon name="check" size={10} />
                    Verified
                  </span>
                ) : (
                  <span className="inline-flex items-center gap-1 rounded-full border border-status-warning-border bg-status-warning-bg px-2 py-0.5 text-[10px] font-semibold text-status-warning">
                    Download required
                  </span>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-3 text-[10px] text-text-muted">
                {blocker.expected_size != null && (
                  <span>Size: {formatBytes(blocker.expected_size)}</span>
                )}
                {hashHint && <span className="font-mono">{hashHint}</span>}
                {blocker.webpage_url && (
                  <a
                    href={blocker.webpage_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-accent-primary hover:underline"
                  >
                    Open download page
                  </a>
                )}
              </div>

              {!resolved && (
                <div className="flex flex-wrap items-center gap-2">
                  <input
                    data-testid={`${inputTestIdPrefix}${blocker.file_id ?? index}`}
                    type="file"
                    accept=".jar,.zip"
                    disabled={isUploading}
                    onChange={(event) => {
                      const picked = event.target.files?.[0];
                      event.target.value = "";
                      if (picked) {
                        void runSingleUpload(blocker, picked);
                      }
                    }}
                    className="block w-full flex-1 text-[11px] text-text-secondary file:mr-2 file:rounded-md file:border-0 file:bg-surface-elevated file:px-2.5 file:py-1 file:text-[11px] file:font-medium file:text-text-primary cursor-pointer"
                  />
                  {isUploading && (
                    <span
                      data-testid={`manual-blocker-uploading-${blocker.file_id ?? index}`}
                      className="inline-flex items-center gap-1 text-[11px] text-text-muted"
                    >
                      <span className="h-2 w-2 rounded-full bg-accent-primary animate-pulse" />
                      Verifying…
                    </span>
                  )}
                </div>
              )}

              {rowError && (
                <div
                  data-testid={`manual-blocker-error-${blocker.file_id ?? index}`}
                  className="flex items-center justify-between gap-2 rounded-md border border-status-danger-border bg-status-danger-bg px-2.5 py-1 text-[11px] text-status-danger"
                >
                  <span className="break-words">{rowError}</span>
                  <button
                    type="button"
                    aria-label="Dismiss upload error"
                    onClick={() =>
                      setRowErrors((prev) => {
                        const next = { ...prev };
                        delete next[key];
                        return next;
                      })
                    }
                    className="shrink-0 text-status-danger hover:opacity-80 cursor-pointer"
                  >
                    <Icon name="x" size={11} />
                  </button>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </FullAreaDropOverlay>
  );
}

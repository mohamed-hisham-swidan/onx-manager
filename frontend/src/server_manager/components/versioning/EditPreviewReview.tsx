import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import type { EditChoice, EditOperation, EditPreview, EditSelection } from "@/server_manager/types/editPreview";

interface EditReview {
  preview?: EditPreview;
  choices: Record<string, EditChoice>;
  selection: EditSelection | null;
  error?: string;
  reload: () => void;
  reset: () => void;
  choose: (path: string, choice: EditChoice | "") => void;
}

export function useEditPreview(serverId: string, operation: EditOperation, open: boolean, target?: string): EditReview {
  const api = createAuthenticatedApi();
  const query = useQuery({
    queryKey: ["edit-preview", serverId, operation, target],
    queryFn: () => operation === "deploy"
      ? api.previewVersioningRefresh(serverId, target)
      : api.previewConversion(serverId, operation),
    enabled: open,
    gcTime: 0,
  });
  const [draft, setDraft] = useState<EditSelection | null>(null);
  const preview = open && !query.isFetching && !query.isError ? query.data : undefined;
  const choices = draft?.preview_id === preview?.preview_id ? draft?.choices ?? {} : {};
  const complete = preview?.entries.every((entry) => entry.action !== "conflict" || choices[entry.path]);
  const reload = () => { setDraft(null); void query.refetch(); };
  return {
    preview, choices,
    selection: preview && complete ? { preview_id: preview.preview_id, choices } : null,
    error: query.error?.message,
    reload,
    reset: () => setDraft(null),
    choose: (path: string, choice: EditChoice | "") => {
      if (!preview) return;
      const next = { ...choices };
      if (choice) next[path] = choice;
      else delete next[path];
      setDraft({ preview_id: preview.preview_id, choices: next });
    },
  };
}

const TECHNICAL_ACTIONS = new Set(["carry", "regenerate", "retain"]);

function changeLabel(change: string): string {
  if (change === "add") return "added";
  if (change === "modify") return "updated";
  if (change === "delete") return "removed";
  return change;
}

export function EditPreviewReview({ review, disabled, isRestore = false }: {
  review: EditReview;
  disabled: boolean;
  isRestore?: boolean;
}) {
  const { preview } = review;
  if (review.error) {
    return (
      <section aria-label="Saved, deployed, and live source review" className="space-y-2 text-xs">
        <p role="alert">{review.error}</p>
      </section>
    );
  }
  if (!preview) {
    return (
      <section aria-label="Saved, deployed, and live source review" className="space-y-2 text-xs">
        <p role="status">Reading sources…</p>
      </section>
    );
  }

  const conflicts = preview.entries.filter((entry) => entry.action === "conflict");
  const changes = preview.entries.filter(
    (entry) =>
      entry.action === "saved" || entry.action === "adopt" || entry.action === "apply",
  );
  const technical = preview.entries.filter(
    (entry) =>
      TECHNICAL_ACTIONS.has(entry.action) ||
      entry.action === "unchanged" ||
      (entry.saved_change === "unchanged" &&
        entry.live_change === "unchanged" &&
        entry.action !== "saved" &&
        entry.action !== "conflict"),
  );
  const unresolved = conflicts.filter((entry) => !review.choices[entry.path]);
  const useMergedForAll = () => {
    for (const entry of conflicts) {
      review.choose(entry.path, "saved");
    }
  };

  return (
    <section aria-label="Saved, deployed, and live source review" className="space-y-3 text-xs">
      {conflicts.length > 0 && (
        <div
          data-testid="edit-preview-conflicts"
          className="space-y-2 rounded-lg border border-status-warning-border bg-status-warning-bg p-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="font-semibold text-status-warning">
              {conflicts.length} file conflict{conflicts.length === 1 ? "" : "s"} to resolve
            </p>
            <button
              type="button"
              onClick={useMergedForAll}
              disabled={disabled}
              className="rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
            >
              Use merged files for all
            </button>
          </div>
          <p className="text-text-secondary">
            Pick which version to keep for each file, or use the merged files for all of them.
          </p>
          <ul className="space-y-2">
            {conflicts.map((entry) => (
              <li
                key={entry.path}
                className="flex flex-wrap items-center justify-between gap-2 rounded border border-status-warning-border/60 bg-surface-card px-2.5 py-2"
              >
                <code className="break-all font-medium text-text-primary">{entry.path}</code>
                <span className="flex items-center gap-1.5">
                  <button
                    type="button"
                    aria-pressed={review.choices[entry.path] === "saved"}
                    disabled={disabled}
                    onClick={() => review.choose(entry.path, "saved")}
                    className={`rounded-md px-2.5 py-1 text-[11px] font-semibold cursor-pointer disabled:opacity-50 ${
                      review.choices[entry.path] === "saved"
                        ? "bg-accent-primary text-accent-contrast-text"
                        : "border border-border-default bg-surface-page text-text-primary hover:bg-surface-hover"
                    }`}
                  >
                    Use merged
                  </button>
                  <button
                    type="button"
                    aria-pressed={review.choices[entry.path] === "live"}
                    disabled={disabled}
                    onClick={() => review.choose(entry.path, "live")}
                    className={`rounded-md px-2.5 py-1 text-[11px] font-semibold cursor-pointer disabled:opacity-50 ${
                      review.choices[entry.path] === "live"
                        ? "bg-accent-primary text-accent-contrast-text"
                        : "border border-border-default bg-surface-page text-text-primary hover:bg-surface-hover"
                    }`}
                  >
                    Keep live
                  </button>
                </span>
              </li>
            ))}
          </ul>
          {unresolved.length > 0 && (
            <p role="status" className="text-text-secondary">
              {unresolved.length} conflict{unresolved.length === 1 ? "" : "s"} still to resolve.
            </p>
          )}
        </div>
      )}

      {conflicts.length === 0 && changes.length === 0 ? (
        <p className="rounded-lg border border-border-subtle bg-surface-page p-3 text-text-secondary">
          {isRestore ? "Ready to restore — no conflicts." : "Ready to apply — no conflicts."}
        </p>
      ) : changes.length > 0 ? (
        <div className="space-y-1.5">
          <p className="font-semibold text-text-primary">Changes to apply</p>
          <ul className="divide-y divide-border-subtle rounded-lg border border-border-subtle bg-surface-page">
            {changes.map((entry) => (
              <li key={entry.path} className="flex items-center justify-between gap-2 px-3 py-1.5">
                <code className="break-all text-text-primary">{entry.path}</code>
                <span className="shrink-0 text-text-muted">{changeLabel(entry.saved_change)}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <details className="rounded-lg border border-border-subtle bg-surface-page">
        <summary className="cursor-pointer px-3 py-2 font-medium text-text-secondary">
          Technical details &amp; unchanged files
        </summary>
        <div className="space-y-2 px-3 pb-3">
          <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 break-all text-text-secondary">
            <dt>Saved Git SHA</dt><dd>{preview.saved_sha ?? "None"}</dd>
            <dt>Deployed Git SHA</dt><dd>{preview.deployed_sha ?? "Unknown or not yet deployed"}</dd>
            <dt>Deployed lock SHA-256</dt><dd>{preview.deployed_lock_sha256 ?? "None recorded"}</dd>
            <dt>Live files / SFTP SHA-256</dt><dd>{preview.live_sha256}</dd>
          </dl>
          <button
            type="button"
            onClick={review.reload}
            disabled={disabled}
            className="underline text-text-secondary cursor-pointer disabled:opacity-50"
          >
            Reload preview
          </button>
          {technical.length > 0 && (
            <ul className="divide-y divide-border-subtle">
              {technical.map((entry) => (
                <li key={entry.path} className="flex items-center justify-between gap-2 py-1">
                  <code className="break-all text-text-secondary">{entry.path}</code>
                  <span className="shrink-0 text-text-muted">
                    {entry.action === "carry"
                      ? "kept as-is"
                      : entry.action === "regenerate"
                        ? "regenerated on next start"
                        : entry.action}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </details>
    </section>
  );
}

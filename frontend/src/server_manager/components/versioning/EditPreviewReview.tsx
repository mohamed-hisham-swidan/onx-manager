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
  choose: (path: string, choice: EditChoice) => void;
  chooseAll: (choice: EditChoice) => void;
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
    choose: (path, choice) => {
      if (preview) setDraft({ preview_id: preview.preview_id, choices: { ...choices, [path]: choice } });
    },
    chooseAll: (choice) => {
      if (!preview) return;
      const next: Record<string, EditChoice> = {};
      for (const entry of preview.entries) {
        if (entry.action === "conflict") next[entry.path] = choice;
      }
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
        <p role="alert" className="notice-danger">{review.error}</p>
        <button type="button" onClick={review.reload} disabled={disabled} className="text-text-accent underline">Reload preview</button>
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
  const resolved = conflicts.filter((entry) => review.choices[entry.path]).length;
  const branch = preview.operation === "deploy";
  const bulkClass = "rounded-md border border-border-subtle px-2.5 py-1.5 font-medium text-text-secondary hover:bg-surface-hover disabled:opacity-50 cursor-pointer";

  return (
    <section aria-label="Saved, deployed, and live source review" className="space-y-3 text-xs">
      {conflicts.length > 0 && (
        <div data-testid="edit-preview-conflicts" className="space-y-3">
            {branch && (
              <p className="text-text-secondary">Choosing settings below only resolves conflicting config files — it does not change your selected Minecraft version.</p>
            )}
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p role="status" className="font-semibold tabular-nums text-text-primary">
              {resolved} of {conflicts.length} resolved
            </p>
            <div className="flex gap-1.5">
              <button type="button" className={bulkClass} disabled={disabled} onClick={() => review.chooseAll("live")}>Keep all current server settings</button>
              <button type="button" className={bulkClass} disabled={disabled} onClick={() => review.chooseAll("saved")}>{branch ? "Use all saved settings from main" : "Use All Saved"}</button>
            </div>
          </div>
          <ul className="space-y-3">
            {conflicts.map((entry) => (
              <li key={entry.path} className="space-y-2">
                <code className="block break-all font-medium text-text-primary">{entry.path === "server.properties" ? "Server settings (server.properties)" : entry.path}</code>
                <div role="group" aria-label={entry.path} className="grid gap-2 sm:grid-cols-2">
                  {(["saved", "live"] as const).map((choice) => {
                    const saved = choice === "saved";
                    const change = saved ? entry.saved_change : entry.live_change;
                    const source = saved ? (branch ? "main" : "the saved snapshot") : "the live server";
                    const selected = review.choices[entry.path] === choice;
                    return (
                      <button key={choice} type="button" aria-pressed={selected} disabled={disabled}
                        onClick={() => review.choose(entry.path, choice)}
                        className={`flex items-start gap-2 rounded-lg border p-3 text-left cursor-pointer disabled:opacity-60 ${selected
                          ? "border-accent-primary bg-accent-primary/10"
                          : "border-border-subtle bg-surface-page hover:border-border-hover"}`}>
                        <span aria-hidden="true" className={`mt-0.5 size-3 shrink-0 rounded-full ${selected ? "border-4 border-accent-primary" : "border border-border-default"}`} />
                        <span>
                          <span className="block font-semibold text-text-primary">
                            {saved ? (branch ? "Use main's file" : "Use Saved Version") : "Keep current server file"}
                          </span>
                          <span className="mt-1 block leading-relaxed text-text-secondary">
                            {change === "delete" ? `Removed on ${source}. Delete this file.`
                              : `Use the file ${changeLabel(change)} on ${source}.`}
                          </span>
                        </span>
                      </button>
                    );
                  })}
                </div>
              </li>
            ))}
          </ul>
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

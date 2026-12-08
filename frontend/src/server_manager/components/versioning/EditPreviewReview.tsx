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

export function EditPreviewReview({ review, disabled }: {
  review: EditReview;
  disabled: boolean;
}) {
  const { preview } = review;
  return (
    <section aria-label="Saved, deployed, and live source review" className="space-y-2 text-xs">
      <div className="flex justify-between gap-2">
        <p>Stop the source server and pause SFTP edits before confirming.</p>
        <button type="button" onClick={review.reload} disabled={disabled} className="underline">Reload preview</button>
      </div>
      {review.error ? <p role="alert">{review.error}</p> : !preview ? <p role="status">Reading sources…</p> : (
        <>
          <dl className="break-all">
            <dt>Saved Git SHA</dt><dd>{preview.saved_sha ?? "None"}</dd>
            <dt>Deployed Git SHA</dt><dd>{preview.deployed_sha ?? "Unknown or not yet deployed"}</dd>
            <dt>Deployed lock SHA-256</dt><dd>{preview.deployed_lock_sha256 ?? "None recorded"}</dd>
            <dt>Live files / SFTP SHA-256</dt><dd>{preview.live_sha256}</dd>
          </dl>
          {preview.entries.length === 0 ? <p>No file differences.</p> : (
            <ul className="max-h-56 overflow-y-auto divide-y divide-border-subtle">
              {preview.entries.map((entry) => (
                <li key={entry.path} className="py-1 break-all">
                  <code>{entry.path}</code> · {entry.classification === "C" ? "Runtime state" : entry.classification === "E" ? "Local / ignored" : entry.classification}
                  <p>Saved: {entry.saved_change}; live: {entry.live_change}; result: {entry.action}</p>
                  {entry.action === "conflict" && (
                    <select aria-label={`Resolve ${entry.path}`} value={review.choices[entry.path] ?? ""}
                      disabled={disabled} onChange={(event) => review.choose(entry.path, event.target.value as EditChoice | "")}>
                      <option value="">Choose a source</option>
                      <option value="saved">Use saved ({entry.saved_change})</option>
                      <option value="live">Use live ({entry.live_change})</option>
                    </select>
                  )}
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </section>
  );
}

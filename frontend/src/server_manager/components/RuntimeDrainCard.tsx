import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Modal } from "@/components/ui/Modal";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";

const outcomeLabels = {
  saved_and_exited: "Saved and exited",
  already_exited: "Already exited (save not verified)",
  unknown: "Save or exit unconfirmed",
  changed: "Changed; not stopped",
  busy: "Busy; not stopped",
} as const;

export function RuntimeDrainCard() {
  const api = createAuthenticatedApi();
  const queryClient = useQueryClient();
  const { data: currentUser } = useQuery({ queryKey: ["currentUser"], queryFn: () => api.getMe() });
  const [showPreview, setShowPreview] = useState(false);
  const [confirmationInput, setConfirmationInput] = useState("");
  const preview = useMutation({ mutationFn: () => api.previewRuntimeDrain() });
  const drain = useMutation({
    mutationFn: (confirmation: string) => api.executeRuntimeDrain(confirmation),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.servers.all }),
  });
  if (!currentUser?.roles?.includes("owner")) return null;

  const openPreview = () => {
    setConfirmationInput("");
    drain.reset();
    preview.reset();
    setShowPreview(true);
    preview.mutate();
  };
  const targets = preview.data?.targets;
  const results = drain.data?.results;
  const error = preview.error ?? drain.error;

  return (
    <section className="space-y-3 rounded-xl border border-border-subtle bg-surface-card p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold text-text-primary">Safe Drain / Stop All</h2>
          <p className="text-sm text-text-muted">
            Save and stop selected main Minecraft runtimes without forcing termination.
            Branch test runtimes and the panel are not included.
          </p>
        </div>
        <button
          type="button"
          className="rounded-md border border-border-subtle px-3 py-2 text-sm text-text-primary"
          onClick={openPreview}
        >
          Preview Safe Drain
        </button>
      </div>
      <Modal
        open={showPreview}
        onClose={() => setShowPreview(false)}
        title="Safe Drain / Stop All"
        disableClose={drain.isPending}
        footer={
          targets && targets.length > 0 && !results && !error ? (
            <button
              type="button"
              className="rounded-md border border-status-danger-border px-3 py-2 text-sm text-status-danger disabled:opacity-50"
              disabled={confirmationInput !== "STOP ALL" || drain.isPending}
              onClick={() => {
                if (preview.data && confirmationInput === "STOP ALL" && !drain.isPending) {
                  drain.mutate(preview.data.confirmation);
                }
              }}
            >
              {drain.isPending ? "Draining…" : "Stop confirmed targets"}
            </button>
          ) : undefined
        }
      >
        {preview.isPending && <p role="status">Finding eligible main runtimes…</p>}
        {drain.isPending && <p role="status">Waiting for each runtime's save and exit evidence…</p>}
        {error && <p role="alert">{error.message}. Preview again before retrying.</p>}
        {results ? (
          <div aria-live="polite" className="space-y-3">
            <ul className="space-y-2">
              {results.map((result) => (
                <li key={result.server_id} className="break-words text-sm">
                  <strong>{result.server_name}</strong>: {outcomeLabels[result.outcome]}
                  {result.detail && <p className="text-text-muted">{result.detail}</p>}
                </li>
              ))}
            </ul>
            {results.some((result) => result.outcome !== "saved_and_exited" && result.outcome !== "already_exited") && (
              <button type="button" className="text-sm underline" onClick={openPreview}>
                Preview remaining targets
              </button>
            )}
          </div>
        ) : targets?.length ? (
          <div className="space-y-3">
            <p className="text-sm">Only these runtimes are approved by this confirmation:</p>
            <ul className="list-inside list-disc text-sm">
              {targets.map((target) => (
                <li key={target.server_id} className="break-words">{target.server_name} ({target.status})</li>
              ))}
            </ul>
            <label className="block text-sm">
              Type STOP ALL to confirm
              <input
                className="mt-1 block w-full rounded-md border border-border-subtle bg-surface-muted px-3 py-2"
                value={confirmationInput}
                disabled={drain.isPending || !!error}
                onChange={(event) => setConfirmationInput(event.target.value)}
              />
            </label>
          </div>
        ) : targets ? <p>No eligible main runtimes.</p> : null}
      </Modal>
    </section>
  );
}

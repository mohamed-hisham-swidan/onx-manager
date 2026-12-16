import { useMemo, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Icon } from "@/components/ui/Icon";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { toast } from "@/stores/toastStore";
import { formatBytes, formatDateTime } from "@/server_manager/utils/format";
import type { ServerBranch } from "@/server_manager/types";

interface VaultProps {
  serverId: string;
  selectedBranch: string;
  branches: ServerBranch[];
  canEdit: boolean;
}

interface Confirmation {
  title: string;
  description: string;
  confirmLabel: string;
  variant: "danger" | "warning";
  run: () => Promise<void>;
}

const views = ["Secrets", "Live Data Snapshots", "Live-only Files"] as const;
const primary = "inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50";
const secondary = "rounded-lg border border-border-default px-2.5 py-1.5 hover:bg-surface-hover disabled:opacity-50";
const field = "min-w-0 rounded-lg border border-border-default bg-surface-page px-2.5 py-2 text-text-primary placeholder:text-text-muted focus:border-accent-primary";
const row = "flex flex-wrap items-center justify-between gap-3 border-t border-border-subtle py-3 last:pb-0";
const empty = "border-t border-border-subtle pt-4 text-text-muted";

export function SyncAndVaultTab({ serverId, selectedBranch, branches, canEdit }: VaultProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const [view, setView] = useState<(typeof views)[number]>("Secrets");
  const [extracting, setExtracting] = useState(false);
  const [pinned, setPinned] = useState(false);
  const [busy, setBusy] = useState(false);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);

  const dynamic = useQuery({
    queryKey: queryKeys.versioning.dynamicClassC(serverId),
    queryFn: () => api.listDynamicClassC(serverId),
  });
  const dynamicEntries = dynamic.data ?? [];
  const active = view === "Live-only Files" && !dynamicEntries.length ? "Secrets" : view;
  const secrets = useQuery({
    queryKey: queryKeys.versioning.secrets(serverId),
    queryFn: () => api.listSecrets(serverId),
    enabled: active === "Secrets",
  });
  const snapshots = useQuery({
    queryKey: queryKeys.versioning.classCSnapshots(serverId),
    queryFn: () => api.listClassCSnapshots(serverId),
    enabled: active === "Live Data Snapshots",
  });
  const current = active === "Secrets" ? secrets : active === "Live Data Snapshots" ? snapshots : dynamic;
  const targets = extracting ? branches.filter((b) => !b.is_protected && b.status !== "archived") : [];

  async function perform(action: () => Promise<void>) {
    setBusy(true);
    try {
      await action();
      await current.refetch();
    } catch (error) {
      toast("error", "Vault action failed", error instanceof Error ? error.message : "Try again.");
    } finally {
      setBusy(false);
      setConfirmation(null);
    }
  }

  function extract(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const path = String(data.get("path")).trim();
    const keyName = String(data.get("key")).trim();
    if (!path || !keyName) {
      toast("warning", "Enter a file path and secret key name.");
      return;
    }
    const value = form.elements.namedItem("value") as HTMLInputElement;
    value.value = "";
    void perform(async () => {
      const result = await api.extractSecret(serverId, {
        branch: String(data.get("branch")), path, key_name: keyName, secret_value: String(data.get("value")),
      });
      if (result.replaced_occurrences === 0 ||
          ("replacements_count" in result && result.replacements_count === 0) ||
          ("replaced_count" in result && result.replaced_count === 0)) {
        toast("warning", "No occurrences replaced", "The value was not found in the file. Check the path and value.");
      } else {
        toast("success", "Secret extracted.");
        setExtracting(false);
      }
    });
  }

  return (
    <section aria-label="Vault" className="space-y-4 rounded-xl border border-border-default bg-surface-card p-4 text-xs text-text-primary">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div role="group" aria-label="Vault views" className="flex flex-wrap gap-1 rounded-lg bg-surface-page p-1">
          {views.map((name) => name === "Live-only Files" && !dynamicEntries.length ? null : (
            <button
              key={name}
              type="button"
              aria-pressed={active === name}
              disabled={busy}
              onClick={() => {
                if (active !== name) {
                  setView(name);
                  setExtracting(false);
                }
              }}
              className={`rounded-md px-3 py-1.5 font-medium ${active === name
                ? "bg-surface-card text-text-primary shadow-xs"
                : "text-text-secondary hover:bg-surface-hover"}`}
            >
              {name}
            </button>
          ))}
        </div>
        {canEdit && active === "Secrets" && (
          <button type="button" aria-expanded={extracting} disabled={busy} className={extracting ? secondary : primary} onClick={() => setExtracting(!extracting)}>
            {!extracting && <Icon name="plus" size={13} />}
            {extracting ? "Cancel" : "Extract Secret"}
          </button>
        )}
        {canEdit && active === "Live Data Snapshots" && (
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-2 text-text-secondary">
              <input type="checkbox" checked={pinned} disabled={busy} onChange={(e) => setPinned(e.target.checked)} />
              Pin snapshot
            </label>
            <button type="button" className={primary} disabled={busy} onClick={() => perform(async () => {
              await api.createClassCSnapshot(serverId, { pinned });
              toast("success", "Live data snapshot created.");
            })}>
              Create Snapshot
            </button>
          </div>
        )}
      </div>

      {canEdit && extracting && active === "Secrets" && (
        <form onSubmit={extract}>
          <fieldset disabled={busy} className="grid gap-2 sm:grid-cols-2 lg:grid-cols-[1fr_1fr_1fr_1fr_auto]">
            <select name="branch" aria-label="Secret target branch" required className={field} defaultValue={selectedBranch}>
              {!targets.length && <option value="">No writable branches</option>}
              {targets.map((b) => <option key={b.name} value={b.name}>{b.name}</option>)}
            </select>
            <input name="path" required className={field} aria-label="Config file path" placeholder="Config file path" />
            <input name="key" required className={field} aria-label="Secret key name" placeholder="Secret key name" />
            <input name="value" required className={field} aria-label="Secret value" placeholder="Secret value" type="password" autoComplete="off" />
            <button type="submit" disabled={!targets.length} className={primary}>Extract</button>
          </fieldset>
        </form>
      )}

      {[secrets, snapshots, dynamic].map((query) => query.isError && (query === current || query === dynamic) && (
        <div role="alert" key={query === dynamic ? "dynamic" : active} className="notice-danger flex items-center gap-2">
          Could not load {query === dynamic ? "live-only files" : active.toLowerCase()}.
          <button type="button" className="underline" onClick={() => void query.refetch()}>Try again</button>
        </div>
      ))}
      {current.isPending && <p role="status" className={empty}>Loading {active.toLowerCase()}…</p>}
      {active === "Secrets" && secrets.data && (
        <div>
          {!secrets.data.length && <p className={empty}>No encrypted secrets extracted yet.</p>}
          {secrets.data.map((secret) => (
            <div key={secret.key_name} className={row}>
              <div className="min-w-0 space-y-1 break-all">
                <div className="flex flex-wrap items-center gap-2">
                  <strong>{secret.key_name}</strong>
                  <code className="rounded bg-surface-elevated px-1.5 py-0.5 text-text-secondary">{secret.placeholder}</code>
                </div>
                <p className="text-text-muted">Key v{secret.kek_version} · Updated {formatDateTime(secret.updated_at)}</p>
              </div>
              {canEdit && (
                <button type="button" disabled={busy} className={`${secondary} text-status-danger`} onClick={() => setConfirmation({
                  title: "Delete Secret?",
                  description: `Permanently delete “${secret.key_name}”? The placeholder ${secret.placeholder} will no longer resolve in files that use it.`,
                  confirmLabel: "Delete Secret",
                  variant: "danger",
                  run: async () => {
                    await api.deleteSecret(serverId, secret.key_name);
                    toast("success", "Secret deleted.");
                  },
                })}>Delete</button>
              )}
            </div>
          ))}
        </div>
      )}
      {active === "Live Data Snapshots" && snapshots.data && (
        <div>
          {!snapshots.data.length && <p className={empty}>No live data snapshots recorded yet.</p>}
          {snapshots.data.map((snapshot) => (
            <div key={snapshot.snapshot_id} className={row}>
              <div className="space-y-1">
                <strong>{formatDateTime(snapshot.created_at)}</strong>
                {snapshot.pinned && <span className="ml-2 rounded bg-accent-primary/15 px-1.5 py-0.5 text-text-accent">Pinned</span>}
                <p className="text-text-muted">
                  <code title={snapshot.snapshot_id}>{snapshot.snapshot_id.slice(0, 8)}</code> · {snapshot.entry_count} entries · {formatBytes(snapshot.archive_size_bytes)}
                  {snapshot.manifest_sha256 && <span title={snapshot.manifest_sha256}> · Manifest {snapshot.manifest_sha256.slice(0, 8)}</span>}
                </p>
              </div>
              {canEdit && (
                <div className="flex flex-wrap gap-2">
                  <button type="button" className={secondary} disabled={busy} onClick={() => setConfirmation({
                    title: "Restore Live Data Snapshot?",
                    description: `Restoring snapshot “${snapshot.snapshot_id.slice(0, 12)}” will replace current live data, including unsaved changes.`,
                    confirmLabel: "Restore Snapshot",
                    variant: "warning",
                    run: async () => {
                      await api.restoreClassCSnapshot(serverId, snapshot.snapshot_id);
                      toast("success", "Live data snapshot restored.");
                    },
                  })}>Restore</button>
                  {snapshot.pinned && (
                    <button type="button" className={secondary} disabled={busy} onClick={() => perform(async () => {
                      await api.deleteClassCSnapshot(serverId, snapshot.snapshot_id, { unpinOnly: true });
                      toast("success", "Snapshot unpinned.");
                    })}>Unpin</button>
                  )}
                  <button type="button" className={`${secondary} text-status-danger`} disabled={busy || snapshot.pinned}
                    title={snapshot.pinned ? "Unpin before deleting" : undefined}
                    onClick={() => setConfirmation({
                      title: "Delete Live Data Snapshot?",
                      description: `Permanently delete snapshot “${snapshot.snapshot_id.slice(0, 12)}”? This cannot be undone.`,
                      confirmLabel: "Delete Snapshot",
                      variant: "danger",
                      run: async () => {
                        await api.deleteClassCSnapshot(serverId, snapshot.snapshot_id);
                        toast("success", "Snapshot deleted.");
                      },
                    })}>Delete</button>
                </div>
              )}
            </div>
          ))}
        </div>
      )}
      {active === "Live-only Files" && (
        <div>
          {dynamicEntries.map((entry) => (
            <div key={entry.relpath} className={row}>
              <div className="min-w-0 space-y-1">
                <code className="break-all">{entry.relpath}</code>
                <p className="text-text-muted">Excluded from Git {formatDateTime(entry.promoted_at)}</p>
              </div>
              {canEdit && (
                <button type="button" className={secondary} disabled={busy} onClick={() => setConfirmation({
                  title: "Resume Git tracking",
                  description: `Remove the live-only override for “${entry.relpath}” so future deploys track this file in Git. This does not change the live file now.`,
                  confirmLabel: "Resume Git tracking",
                  variant: "warning",
                  run: async () => {
                    const { reset } = await api.resetDynamicClassC(serverId, entry.relpath);
                    if (reset) toast("success", "Git tracking resumed.");
                    else toast("warning", "No live-only override was removed.");
                  },
                })}>Resume Git tracking</button>
              )}
            </div>
          ))}
        </div>
      )}
      <ConfirmDialog
        open={confirmation !== null}
        title={confirmation?.title ?? "Confirm"}
        description={confirmation?.description}
        confirmLabel={confirmation?.confirmLabel}
        variant={confirmation?.variant}
        isPending={busy}
        onCancel={() => setConfirmation(null)}
        onConfirm={() => confirmation && perform(confirmation.run)}
      />
    </section>
  );
}

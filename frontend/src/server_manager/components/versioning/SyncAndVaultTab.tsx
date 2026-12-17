import { useMemo, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/Button";
import { RETENTION_POLICY_OPTIONS } from "@/server_manager/utils/versioningFormat";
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
  savedRetention: string;
  saving: boolean;
  onSaveRetention: (policy: string) => Promise<void>;
}

interface Confirmation {
  title: string;
  description: string;
  confirmLabel: string;
  variant: "danger" | "warning";
  run: () => Promise<void>;
}

const descriptions = {
  Secrets: "Store passwords and sensitive values outside Git using encrypted placeholders.",
  "Live Data Snapshots": "Restore live player and server data that is not stored in Git commits.",
  "Live-only Files": "Files automatically or manually excluded from Git tracking.",
  "Deployment Retention": "Choose how long previous server files stay on disk for instant undo after a deploy.",
};
const views = Object.keys(descriptions) as (keyof typeof descriptions)[];
const primary = "inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50";
const secondary = "rounded-lg border border-border-default px-2.5 py-1.5 hover:bg-surface-hover disabled:opacity-50";
const field = "min-w-0 rounded-lg border border-border-default bg-surface-page px-2.5 py-2 text-text-primary placeholder:text-text-muted focus:border-accent-primary";
const row = "flex flex-wrap items-center justify-between gap-3 border-t border-border-subtle py-3 last:pb-0";
const empty = "border-t border-border-subtle pt-4 text-text-muted";

export function SyncAndVaultTab({
  serverId, selectedBranch, branches, canEdit, savedRetention, saving, onSaveRetention,
}: VaultProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const [active, setView] = useState<(typeof views)[number]>("Secrets");
  const [draftRetention, setDraftRetention] = useState<string | null>(null);
  const retention = draftRetention ?? savedRetention;
  const [extracting, setExtracting] = useState(false);
  const [pinned, setPinned] = useState(false);
  const [busy, setBusy] = useState(false);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);

  const dynamic = useQuery({
    queryKey: queryKeys.versioning.dynamicClassC(serverId),
    queryFn: () => api.listDynamicClassC(serverId),
    enabled: active === "Live-only Files",
  });
  const dynamicEntries = dynamic.data ?? [];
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
          {views.map((name) => (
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
      <p className="text-text-secondary">{descriptions[active]}</p>
      {active === "Deployment Retention" && (
        <fieldset disabled={!canEdit || saving} className="space-y-3 border-t border-border-subtle pt-3">
          <legend className="sr-only">Deployment retention</legend>
          {RETENTION_POLICY_OPTIONS.map(({ value, label }) => (
            <label key={value} className="flex items-center gap-2">
              <input type="radio" name="previous-tree-retention" value={value} checked={retention === value}
                onChange={() => setDraftRetention(value)} />
              {label}
            </label>
          ))}
          <p className="text-text-muted">{RETENTION_POLICY_OPTIONS.find(option => option.value === retention)?.description}</p>
          {canEdit && <Button size="xs" disabled={retention === savedRetention} loading={saving} onClick={async () => {
            try {
              await onSaveRetention(retention);
              setDraftRetention(null);
              toast("success", "Retention policy updated.");
            } catch {
              toast("error", "Could not save the retention policy.", "Try saving again.");
            }
          }}>Save Policy</Button>}
        </fieldset>
      )}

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

      {active !== "Deployment Retention" && current.isError && (
        <div role="alert" className="notice-danger flex items-center gap-2">
          Could not load {active.toLowerCase()}.
          <Button size="xs" variant="ghost" onClick={() => void current.refetch()}>Try again</Button>
        </div>
      )}
      {active !== "Deployment Retention" && current.isPending && <p role="status" className={empty}>Loading {active.toLowerCase()}…</p>}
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
              <div className="min-w-0 space-y-1">
                <strong>{snapshot.trigger === "pre_deploy" ? "Before deploy" : snapshot.trigger === "manual" ? "Manual snapshot" : "Live data snapshot"}</strong>
                {snapshot.created_at && <time dateTime={snapshot.created_at}> · {formatDateTime(snapshot.created_at)}</time>}
                <p className="text-text-muted">
                  {snapshot.entry_count} {snapshot.entry_count === 1 ? "file" : "files"} · {formatBytes(snapshot.archive_size_bytes)}
                  {snapshot.pinned && <span className="ml-2 rounded bg-surface-elevated px-1.5 py-0.5 text-text-secondary">Pinned</span>}
                </p>
                {snapshot.files_preview?.length > 0 && <details>
                  <summary className="cursor-pointer text-text-accent">Preview files</summary>
                  {snapshot.files_preview.map(path => <code key={path} className="block break-all">{path}</code>)}
                </details>}
                <details className="text-text-muted">
                  <summary className="cursor-pointer">Technical details</summary>
                  <p className="break-all">Snapshot ID: <code>{snapshot.snapshot_id}</code></p>
                  {snapshot.manifest_sha256 && <p className="break-all">Manifest: <code>{snapshot.manifest_sha256}</code></p>}
                </details>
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
          {dynamic.isSuccess && !dynamicEntries.length && <p className={empty}>No live-only files. Files excluded from Git tracking appear here.</p>}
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

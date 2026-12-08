import { useState } from "react";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import type { DeleteServerArtifacts } from "@/server_manager/types";

type Disposition = DeleteServerArtifacts["backup_disposition"];

export function DeleteServerDialog({
  title, serverName, confirmLabel, isPending, onConfirm, onCancel,
}: {
  title: string;
  serverName: string;
  confirmLabel: string;
  isPending: boolean;
  onConfirm: (artifacts: DeleteServerArtifacts) => void;
  onCancel: () => void;
}) {
  const [backups, setBackups] = useState<Disposition | "">("");
  const [templates, setTemplates] = useState<Disposition | "">("");
  return (
    <ConfirmDialog
      open
      title={title}
      description={`This permanently deletes the live files and worlds for "${serverName}". Choose separately what happens to stored backups and templates, if present.`}
      confirmLabel={isPending ? "Deleting..." : confirmLabel}
      isPending={isPending}
      confirmDisabled={!backups || !templates}
      onConfirm={() => {
        if (backups && templates) onConfirm({ backup_disposition: backups, template_disposition: templates });
      }}
      onCancel={onCancel}
    >
      <fieldset disabled={isPending} className="space-y-3 text-sm">
        <legend className="sr-only">Stored artifacts</legend>
        <label className="block">
          Backups
          <select value={backups} onChange={(event) => setBackups(event.target.value as Disposition | "")} className="mt-1 block w-full rounded border border-border-subtle bg-surface-page p-2">
            <option value="" disabled>Choose an action</option>
            <option value="archive">Archive backups</option>
            <option value="delete">Delete backups permanently</option>
          </select>
        </label>
        <label className="block">
          Data templates
          <select value={templates} onChange={(event) => setTemplates(event.target.value as Disposition | "")} className="mt-1 block w-full rounded border border-border-subtle bg-surface-page p-2">
            <option value="" disabled>Choose an action</option>
            <option value="archive">Archive data templates</option>
            <option value="delete">Delete data templates permanently</option>
          </select>
        </label>
      </fieldset>
    </ConfirmDialog>
  );
}

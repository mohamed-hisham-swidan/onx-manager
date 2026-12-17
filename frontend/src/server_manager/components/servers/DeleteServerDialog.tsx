import { useState } from "react";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import type { DeleteServerArtifacts } from "@/server_manager/types";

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
  const [deleteBackups, setDeleteBackups] = useState(false);
  const [deleteSnapshots, setDeleteSnapshots] = useState(false);
  return (
    <ConfirmDialog
      open
      title={title}
      description={`This affects the whole server and all branches. It permanently deletes the live files and worlds for "${serverName}". Backups and saved world snapshots are kept unless you choose to delete them.`}
      confirmLabel={isPending ? "Deleting..." : confirmLabel}
      isPending={isPending}
      onConfirm={() => onConfirm({
        backup_disposition: deleteBackups ? "delete" : "archive",
        template_disposition: deleteSnapshots ? "delete" : "archive",
      })}
      onCancel={onCancel}
    >
      <fieldset disabled={isPending} className="space-y-3 text-sm">
        <legend className="sr-only">Optional deletions</legend>
        <label className="flex items-center gap-2">
          <input
            type="checkbox"
            className="onx-checkbox"
            checked={deleteBackups}
            onChange={(event) => setDeleteBackups(event.target.checked)}
          />
          Delete all backups for this server
        </label>
        <label className="flex items-center gap-2">
          <input
            type="checkbox"
            className="onx-checkbox"
            checked={deleteSnapshots}
            onChange={(event) => setDeleteSnapshots(event.target.checked)}
          />
          Delete saved world snapshots
        </label>
      </fieldset>
    </ConfirmDialog>
  );
}

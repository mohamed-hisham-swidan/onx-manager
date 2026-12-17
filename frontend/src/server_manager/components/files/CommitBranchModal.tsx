import { Modal } from "@/components/ui/Modal";
import { Button } from "@/components/ui/Button";
import { CommitEditor } from "../versioning/WorktreePreview";

export interface CommitBranchModalProps {
  serverId: string;
  open: boolean;
  activeBranch?: string;
  isPending: boolean;
  onClose: () => void;
  onCommit: (message: string) => void;
}

export function CommitBranchModal({
  serverId, open, activeBranch = "main", isPending, onClose, onCommit,
}: CommitBranchModalProps) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Save & Commit"
      description={`Review changes on ${activeBranch}.`}
      size="lg"
      closeOnBackdrop={!isPending}
      closeOnEscape={!isPending}
      disableClose={isPending}
    >
      {open && <CommitEditor key={`${serverId}:${activeBranch}`} serverId={serverId} branch={activeBranch} disabled={isPending} onSubmit={onCommit}>
        {ready => (
          <div className="flex justify-end gap-2">
            <Button type="button" size="sm" variant="ghost" onClick={onClose} disabled={isPending}>Cancel</Button>
            <Button type="submit" size="sm" icon="save" loading={isPending} disabled={!ready}>
              Commit
            </Button>
          </div>
        )}
      </CommitEditor>}
    </Modal>
  );
}

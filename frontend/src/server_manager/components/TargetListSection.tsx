import { useState } from "react";
import { Icon } from "@/components/ui/Icon";
import { TargetCard } from "@/server_manager/components/TargetCard";
import { AddCompanionTargetModal } from "@/server_manager/components/AddCompanionTargetModal";
import { EditPublicAddressModal } from "@/server_manager/components/EditPublicAddressModal";
import type {
  ServerExposureResponse,
  TargetResponse,
  TargetCreateRequest,
} from "@/types";

export interface TargetListSectionProps {
  exposure: ServerExposureResponse | null | undefined;
  serverGamePort?: number;
  onCreateTarget: (data: TargetCreateRequest) => Promise<void> | void;
  onUpdateTargetAddress: (params: { targetId: string; publicAddress: string }) => Promise<void> | void;
  onDeleteTarget: (targetId: string) => Promise<void> | void;
  isCreatingTarget?: boolean;
  isUpdatingTargetAddress?: boolean;
  isDeletingTarget?: boolean;
  isReadOnly?: boolean;
}

export function TargetListSection({
  exposure,
  serverGamePort = 25565,
  onCreateTarget,
  onUpdateTargetAddress,
  onDeleteTarget,
  isCreatingTarget = false,
  isUpdatingTargetAddress = false,
  isDeletingTarget = false,
  isReadOnly = false,
}: TargetListSectionProps) {
  const [isAddModalOpen, setIsAddModalOpen] = useState(false);
  const [editingTarget, setEditingTarget] = useState<TargetResponse | null>(null);

  const targets = exposure?.targets || [];
  const isEnabled = exposure?.desired_state === "ENABLED";
  const existingServiceTypes = targets.map((t) => t.service_type);

  const handleAddSubmit = async (data: TargetCreateRequest) => {
    await onCreateTarget(data);
    setIsAddModalOpen(false);
  };

  const handleEditSubmit = async (publicAddress: string) => {
    if (!editingTarget) return;
    await onUpdateTargetAddress({
      targetId: editingTarget.id,
      publicAddress,
    });
    setEditingTarget(null);
  };

  return (
    <section aria-label="Ports & Targets" className="space-y-3 rounded-xl border border-border-subtle bg-surface-card p-4 sm:p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <Icon name="network" size={16} className="shrink-0 text-text-accent" />
          <h3 className="text-sm font-semibold text-text-primary">
            Ports &amp; Targets
          </h3>
          <span className="rounded-full border border-border-subtle bg-surface-muted px-2 py-0.5 text-xs font-medium tabular-nums text-text-secondary">
            {targets.length} {targets.length === 1 ? "Target" : "Targets"}
          </span>
        </div>

        {!isReadOnly && isEnabled && (
          <button
            type="button"
            onClick={() => setIsAddModalOpen(true)}
            className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-medium transition-colors shadow-xs"
          >
            <Icon name="plus" size={14} />
            <span>Add Companion Target</span>
          </button>
        )}
      </div>

      {/* Targets List */}
      {targets.length > 0 ? (
        <div className="grid grid-cols-1 gap-3">
          {targets.map((target) => (
            <TargetCard
              key={target.id}
              target={target}
              onEditAddress={(t) => setEditingTarget(t)}
              onRemoveTarget={(targetId) => onDeleteTarget(targetId)}
              isDeleting={isDeletingTarget}
              isReadOnly={isReadOnly || (
                target.service_type === "java" && exposure?.method === "port_forward" &&
                exposure.upnp_status !== "MANUAL" && Boolean(target.public_address)
              )}
            />
          ))}
        </div>
      ) : (
        <div className="rounded-lg border border-border-subtle bg-surface-page px-3 py-2.5">
          <p className="text-xs leading-relaxed text-text-muted">
            <span className="font-medium text-text-secondary">No active targets configured</span>
            {" · "}
            {isEnabled
              ? "Apply an exposure method to provision the primary game target."
              : isReadOnly
                ? "Public access is disabled."
                : "Enable an exposure method to publish this server."}
          </p>
        </div>
      )}

      {/* Add Companion Target Modal */}
      <AddCompanionTargetModal
        isOpen={isAddModalOpen}
        onClose={() => setIsAddModalOpen(false)}
        onSubmit={handleAddSubmit}
        serverGamePort={serverGamePort}
        existingServiceTypes={existingServiceTypes}
        isSubmitting={isCreatingTarget}
      />

      {/* Edit Public Address Modal */}
      <EditPublicAddressModal
        isOpen={Boolean(editingTarget)}
        onClose={() => setEditingTarget(null)}
        onSubmit={handleEditSubmit}
        target={editingTarget}
        isSubmitting={isUpdatingTargetAddress}
      />
    </section>
  );
}

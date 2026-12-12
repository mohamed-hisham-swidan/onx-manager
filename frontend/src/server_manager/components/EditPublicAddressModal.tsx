import { useState, useRef } from "react";
import { notice } from "@/server_manager/utils/notice";
import { Icon } from "@/components/ui/Icon";
import { Modal } from "@/components/ui/Modal";
import type { TargetResponse } from "@/types";

export interface EditPublicAddressModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSubmit: (publicAddress: string) => Promise<void> | void;
  target: TargetResponse | null;
  isSubmitting?: boolean;
}

// Regex for <host>:<port> or hostname:port / IP:port / FQDN (F-75-14)
const PUBLIC_ADDRESS_REGEX = /^([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*|\d{1,3}(\.\d{1,3}){3})(:\d{1,5})?$/;

function validatePublicAddress(addr: string): { valid: boolean; error?: string } {
  const trimmed = addr.trim();
  if (!trimmed) {
    return { valid: false, error: "Public address is required." };
  }
  if (trimmed.length > 512) {
    return { valid: false, error: "Address cannot exceed 512 characters." };
  }
  if (!PUBLIC_ADDRESS_REGEX.test(trimmed)) {
    return {
      valid: false,
      error: "Please enter a valid address in <host>:<port> or domain format (e.g. custom.ply.gg:12345).",
    };
  }
  const [hostPart, portPart] = trimmed.split(":");
  if (/^\d+(\.\d+){3}$/.test(hostPart)) {
    const octets = hostPart.split(".").map(Number);
    if (octets.some((o) => !Number.isInteger(o) || o < 0 || o > 255)) {
      return { valid: false, error: "IPv4 address octets must be between 0 and 255." };
    }
  }
  if (portPart !== undefined) {
    const portNum = Number(portPart);
    if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
      return { valid: false, error: "Port must be between 1 and 65535." };
    }
  }
  return { valid: true };
}

export function EditPublicAddressModal({
  isOpen,
  onClose,
  onSubmit,
  target,
  isSubmitting = false,
}: EditPublicAddressModalProps) {
  const [address, setAddress] = useState(target?.public_address || "");
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [syncKey, setSyncKey] = useState<string | null>(null);

  const nextSyncKey = isOpen && target ? `${target.id}::${target.public_address ?? ""}` : null;
  if (nextSyncKey !== syncKey) {
    setSyncKey(nextSyncKey);
    if (isOpen && target) {
      setAddress(target.public_address || "");
      setSubmitError(null);
    }
  }

  const inputRef = useRef<HTMLInputElement>(null);

  const validation = validatePublicAddress(address);

  const handleClose = () => {
    if (isSubmitting) return;
    setSubmitError(null);
    onClose();
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!validation.valid || isSubmitting) return;
    setSubmitError(null);
    try {
      await onSubmit(address.trim());
    } catch (err: unknown) {
      setSubmitError(notice(err, "Check the address and try again."));
    }
  };

  if (!isOpen || !target) return null;

  return (
    <Modal
      open={isOpen}
      onClose={handleClose}
      title="Update Public Address"
      description={
        <span>
          Service: <span className="font-semibold uppercase">{target.service_type}</span> ({target.protocol.toUpperCase()} {target.local_port})
        </span>
      }
      size="md"
      closeOnBackdrop={false}
      closeOnEscape={!isSubmitting}
      disableClose={isSubmitting}
      closeButtonAriaLabel="Close dialog"
      initialFocusRef={inputRef}
    >
      <form onSubmit={handleSubmit} className="space-y-4">
        <div className="space-y-1.5">
          <label
            htmlFor="public-address-input"
            className="block text-xs font-semibold text-text-secondary"
          >
            Public Address <span className="text-status-danger">*</span>
          </label>
          <input
            ref={inputRef}
            id="public-address-input"
            type="text"
            disabled={isSubmitting}
            value={address}
            onChange={(e) => setAddress(e.target.value)}
            placeholder="e.g. custom.ply.gg:12345 or 147.185.221.16:25565"
            className={`w-full px-3 py-2 rounded-lg border bg-surface-card text-text-primary text-xs font-mono focus:ring-2 focus:ring-accent-primary focus:border-transparent outline-none transition-all disabled:opacity-50 ${
              !validation.valid && address
                ? "border-status-danger"
                : "border-border-default"
            }`}
          />

          {!validation.valid && address ? (
            <p className="text-[11px] text-status-danger flex items-center gap-1">
              <Icon name="alert" size={12} className="shrink-0" />
              <span>{validation.error}</span>
            </p>
          ) : (
            <p className="text-[11px] text-text-muted">
              Paste the allocated public domain or IP:port from your tunnel provider.
            </p>
          )}
        </div>

        {submitError && (
          <p role="alert" className="rounded-lg border border-status-danger-border bg-status-danger-bg px-3 py-2 text-xs text-status-danger">
            {submitError}
          </p>
        )}

        <div className="flex justify-end gap-3 pt-3 border-t border-border-subtle">
          <button
            type="button"
            onClick={handleClose}
            disabled={isSubmitting}
            className="px-4 py-2 rounded-lg border border-border-default text-xs font-medium text-text-secondary hover:bg-surface-hover transition-colors disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={!validation.valid || isSubmitting}
            className="px-4 py-2 rounded-lg bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-medium transition-colors disabled:opacity-50 shadow-xs"
          >
            {isSubmitting ? "Saving Address..." : "Save Address"}
          </button>
        </div>
      </form>
    </Modal>
  );
}

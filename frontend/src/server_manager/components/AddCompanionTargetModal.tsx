import { useState, useRef } from "react";
import { notice } from "@/server_manager/utils/notice";
import { Icon } from "@/components/ui/Icon";
import { Modal } from "@/components/ui/Modal";
import {
  SERVICE_METADATA,
  validateLocalPort,
  type ServiceType,
  type TargetCreateRequest,
} from "@/types";

export interface AddCompanionTargetModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSubmit: (data: TargetCreateRequest) => Promise<void> | void;
  serverGamePort?: number;
  existingServiceTypes?: string[];
  isSubmitting?: boolean;
}

const COMPANION_SERVICES: Array<Exclude<ServiceType, "java">> = [
  "bedrock",
  "voice",
  "bluemap",
];

export function AddCompanionTargetModal({
  isOpen,
  onClose,
  onSubmit,
  serverGamePort = 25565,
  existingServiceTypes = [],
  isSubmitting = false,
}: AddCompanionTargetModalProps) {
  const [selectedService, setSelectedService] = useState<Exclude<ServiceType, "java">>("bedrock");
  const [port, setPort] = useState<number>(SERVICE_METADATA.bedrock.defaultPort);
  const [customPortStr, setCustomPortStr] = useState<string>(
    String(SERVICE_METADATA.bedrock.defaultPort)
  );
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [wasOpen, setWasOpen] = useState(isOpen);

  if (isOpen !== wasOpen) {
    setWasOpen(isOpen);
    if (isOpen) {
      setSelectedService("bedrock");
      setPort(SERVICE_METADATA.bedrock.defaultPort);
      setCustomPortStr(String(SERVICE_METADATA.bedrock.defaultPort));
      setSubmitError(null);
    }
  }

  const firstInputRef = useRef<HTMLInputElement>(null);

  // Sync default port when service selection changes
  const handleSelectService = (service: Exclude<ServiceType, "java">) => {
    setSelectedService(service);
    const defPort = SERVICE_METADATA[service].defaultPort;
    setPort(defPort);
    setCustomPortStr(String(defPort));
    setSubmitError(null);
  };

  const handlePortChange = (valStr: string) => {
    setCustomPortStr(valStr);
    setSubmitError(null);
    const trimmed = valStr.trim();
    if (!/^\d+$/.test(trimmed)) {
      setPort(0);
      return;
    }
    const parsed = Number(trimmed);
    setPort(Number.isSafeInteger(parsed) ? parsed : 0);
  };

  // Validation
  const validation = validateLocalPort(port, serverGamePort);
  const isAlreadyAdded = existingServiceTypes.includes(selectedService);
  const isValid = validation.valid && !isAlreadyAdded;

  const handleClose = () => {
    if (isSubmitting) return;
    setSubmitError(null);
    onClose();
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!isValid || isSubmitting) return;
    setSubmitError(null);
    try {
      await onSubmit({
        service_type: selectedService,
        protocol: SERVICE_METADATA[selectedService].defaultProtocol,
        local_port: port,
      });
    } catch (err: unknown) {
      setSubmitError(notice(err, "Check the service port and try again."));
    }
  };

  return (
    <Modal
      open={isOpen}
      onClose={handleClose}
      title="Add Companion Service Target"
      description="Expose additional game services like Bedrock cross-play, voice chat, or web maps."
      size="lg"
      closeOnBackdrop={false}
      closeOnEscape={!isSubmitting}
      disableClose={isSubmitting}
      closeButtonAriaLabel="Close dialog"
      initialFocusRef={firstInputRef}
    >
      <form onSubmit={handleSubmit} className="space-y-4">
        {/* Service Selector */}
        <div className="space-y-2">
          <label className="block text-xs font-semibold uppercase tracking-wider text-text-secondary">
            Select Companion Service
          </label>
          <div className="grid grid-cols-1 gap-2.5">
            {COMPANION_SERVICES.map((srv) => {
              const meta = SERVICE_METADATA[srv];
              const isSelected = selectedService === srv;
              const alreadyConfigured = existingServiceTypes.includes(srv);

              return (
                <button
                  key={srv}
                  type="button"
                  disabled={isSubmitting}
                  onClick={() => handleSelectService(srv)}
                  className={`flex items-start justify-between p-3 rounded-lg border text-left transition-all ${
                    isSelected
                      ? "border-accent-primary bg-accent-primary/10 shadow-xs"
                      : "border-border-default hover:border-border-strong bg-surface-card"
                  } ${alreadyConfigured ? "opacity-75" : ""} disabled:opacity-50`}
                >
                  <div className="space-y-0.5">
                    <div className="flex items-center gap-2">
                      <span className="text-xs font-semibold text-text-primary">
                        {meta.label}
                      </span>
                      <span className="text-[10px] font-mono font-medium px-1.5 py-0.5 rounded bg-surface-muted text-text-secondary uppercase">
                        {meta.defaultProtocol}
                      </span>
                      {alreadyConfigured && (
                        <span className="text-[10px] font-medium px-1.5 py-0.5 rounded bg-status-warning-bg text-status-warning">
                          Already Configured
                        </span>
                      )}
                    </div>
                    <p className="text-[11px] text-text-muted">
                      {meta.description}
                    </p>
                  </div>
                  <span className="font-mono text-xs font-semibold text-text-secondary shrink-0 ml-2">
                    Port {meta.defaultPort}
                  </span>
                </button>
              );
            })}
          </div>

          {/* Note on Primary Java Edition immutability (F-75-13) */}
          <p className="text-[11px] text-text-muted italic pt-1">
            Note: The primary Java Edition server target is managed automatically by the exposure method and cannot be added as a companion.
          </p>
        </div>

        {/* Local Port Field */}
        <div className="space-y-1.5">
          <label
            htmlFor="target-local-port"
            className="block text-xs font-semibold text-text-secondary"
          >
            Local Service Port <span className="text-status-danger">*</span>
          </label>
          <input
            ref={firstInputRef}
            id="target-local-port"
            type="number"
            min={1}
            max={65535}
            disabled={isSubmitting}
            value={customPortStr}
            onChange={(e) => handlePortChange(e.target.value)}
            placeholder="e.g. 19132"
            className={`w-full px-3 py-2 rounded-lg border bg-surface-card text-text-primary text-xs font-mono focus:ring-2 focus:ring-accent-primary focus:border-transparent outline-none transition-all disabled:opacity-50 ${
              !validation.valid
                ? "border-status-danger"
                : "border-border-default"
            }`}
          />

          {!validation.valid && (
            <p className="text-[11px] text-status-danger flex items-center gap-1">
              <Icon name="alert" size={12} className="shrink-0" />
              <span>{validation.error}</span>
            </p>
          )}

          {isAlreadyAdded && (
            <p className="text-[11px] text-status-warning flex items-center gap-1">
              <Icon name="alert" size={12} className="shrink-0" />
              <span>A target for {SERVICE_METADATA[selectedService].label} is already active on this server.</span>
            </p>
          )}
        </div>

        {submitError && (
          <p role="alert" className="rounded-lg border border-status-danger-border bg-status-danger-bg px-3 py-2 text-xs text-status-danger">
            {submitError}
          </p>
        )}

        {/* Actions */}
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
            disabled={!isValid || isSubmitting}
            className="px-4 py-2 rounded-lg bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-medium transition-colors disabled:opacity-50 shadow-xs"
          >
            {isSubmitting ? "Creating Target..." : "Add Target"}
          </button>
        </div>
      </form>
    </Modal>
  );
}

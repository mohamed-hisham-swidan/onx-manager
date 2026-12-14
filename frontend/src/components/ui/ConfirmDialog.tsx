import React, { useEffect, useRef } from "react";
import { Icon } from "@/components/ui/Icon";
import { Modal } from "@/components/ui/Modal";

export interface ConfirmDialogProps {
  open: boolean;
  title: React.ReactNode;
  ariaLabel?: string;
  description?: string;
  children?: React.ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  variant?: "danger" | "warning" | "info";
  isPending?: boolean;
  confirmDisabled?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export function ConfirmDialog({
  open,
  title,
  ariaLabel,
  description,
  children,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  variant = "danger",
  isPending = false,
  confirmDisabled = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const confirmButtonRef = useRef<HTMLButtonElement>(null);
  const cancelButtonRef = useRef<HTMLButtonElement>(null);
  const confirmLockRef = useRef(false);

  useEffect(() => {
    if (!open || !isPending) {
      confirmLockRef.current = false;
    }
  }, [open, isPending]);

  // Initial focus selection is specific to confirmation dialogs: danger
  // variants focus Cancel so Enter/Space cannot confirm accidentally.
  // Focus trapping, Escape handling, scroll locking, and focus restoration
  // are delegated to the shared Modal composition below.
  useEffect(() => {
    if (!open) return;
    if (variant === "danger") {
      cancelButtonRef.current?.focus();
    } else {
      confirmButtonRef.current?.focus();
    }
  }, [open, variant]);

  if (!open) return null;

  const iconColors =
    variant === "danger"
      ? "bg-status-danger-bg text-status-danger border border-status-danger-border"
      : variant === "warning"
      ? "bg-status-warning-bg text-status-warning border border-status-warning-border"
      : "bg-status-info-bg text-status-info border border-status-info-border";

  const confirmColors =
    variant === "danger"
      ? "bg-status-danger-solid hover:bg-status-danger-solid-hover text-white border-transparent shadow-xs"
      : variant === "warning"
      ? "bg-status-warning hover:opacity-90 text-text-inverse border-transparent shadow-xs"
      : "bg-accent-primary hover:bg-accent-hover text-accent-contrast-text border-transparent shadow-xs";

  const handleClose = () => {
    if (!isPending) {
      onCancel();
    }
  };

  return (
    <Modal
      open={open}
      onClose={handleClose}
      title={
        <span className="flex items-center gap-3">
          <span
            className={`flex h-11 w-11 shrink-0 items-center justify-center rounded-xl ${iconColors}`}
          >
            <Icon name="alert" size={22} />
          </span>
          <span>{title}</span>
        </span>
      }
      ariaLabel={ariaLabel}
      ariaBusy={isPending}
      size="sm"
      showCloseButton={false}
      closeOnBackdrop={!isPending}
      closeOnEscape={!isPending}
      disableClose={isPending}
      initialFocusRef={variant === "danger" ? cancelButtonRef : confirmButtonRef}
      footer={
        <div className="flex justify-end gap-2">
          <button
            ref={cancelButtonRef}
            type="button"
            disabled={isPending}
            onClick={onCancel}
            className="rounded-lg border border-border-subtle px-4 py-2 text-sm font-medium text-text-secondary transition-colors hover:border-border-hover hover:bg-surface-hover hover:text-text-primary disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
          >
            {cancelLabel}
          </button>
          <button
            ref={confirmButtonRef}
            type="button"
            disabled={isPending || confirmDisabled}
            onClick={() => {
              if (isPending || confirmDisabled || confirmLockRef.current) return;
              confirmLockRef.current = true;
              onConfirm();
            }}
            className={`rounded-lg border px-4 py-2 text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer ${confirmColors}`}
          >
            {confirmLabel}
          </button>
        </div>
      }
    >
      {description && (
        <p className="text-sm text-text-muted">{description}</p>
      )}
      {children && <div className={description ? "mt-4" : undefined}>{children}</div>}
    </Modal>
  );
}

import React, { useEffect, useRef } from "react";
import { Button } from "@/components/ui/Button";
import { useOperationStore } from "@/operations/stores/operationStore";
import { useUIStore } from "@/stores/uiStore";

export interface SidePanelProps {
  open: boolean;
  onClose: () => void;
  title: React.ReactNode;
  description?: React.ReactNode;
  children: React.ReactNode;
  footer?: React.ReactNode;
  ariaLabel?: string;
  panelTestId?: string;
  closeButtonTestId?: string;
  closeButtonAriaLabel?: string;
  closeButtonTitle?: string;
  closeButtonLabel?: string;
  closeOnBackdrop?: boolean;
  closeOnEscape?: boolean;
  closeOnOperationDrawer?: boolean;
  disableClose?: boolean;
  scrollable?: boolean;
  size?: "default" | "wide";
  bodyClassName?: string;
  className?: string;
}

/**
 * Non-blocking right-hand side panel matching the Change Version / Operation panel pattern.
 * On desktop (`lg+`), renders without a screen-covering backdrop and shifts main content left.
 */
export function SidePanel({
  open,
  onClose,
  title,
  description,
  children,
  footer,
  ariaLabel,
  panelTestId,
  closeButtonTestId,
  closeButtonAriaLabel,
  closeButtonTitle = "Hide panel",
  closeButtonLabel = "Hide",
  closeOnBackdrop = true,
  closeOnEscape = true,
  closeOnOperationDrawer = false,
  disableClose = false,
  scrollable = true,
  size = "default",
  bodyClassName = "",
  className = "",
}: SidePanelProps) {
  const acquireRightPanel = useUIStore((s) => s.acquireRightPanel);
  const releaseRightPanel = useUIStore((s) => s.releaseRightPanel);
  const activeDrawerId = useOperationStore((s) => s.activeDrawerId);
  const prevDrawerIdRef = useRef<string | null>(activeDrawerId);
  const prevOpenRef = useRef(false);

  useEffect(() => {
    if (!open) return;
    acquireRightPanel();
    return () => {
      releaseRightPanel();
    };
  }, [open, acquireRightPanel, releaseRightPanel]);

  // Prevent OperationDrawer and SidePanel from z-stacking on top of each other.
  useEffect(() => {
    const wasOpen = prevOpenRef.current;
    prevOpenRef.current = open;
    if (!wasOpen && open && useOperationStore.getState().activeDrawerId) {
      useOperationStore.getState().closeDrawer();
    }
  }, [open]);

  useEffect(() => {
    const prev = prevDrawerIdRef.current;
    prevDrawerIdRef.current = activeDrawerId;
    if (
      closeOnOperationDrawer &&
      open &&
      !disableClose &&
      activeDrawerId &&
      activeDrawerId !== prev
    ) {
      onClose();
    }
  }, [closeOnOperationDrawer, open, disableClose, activeDrawerId, onClose]);

  useEffect(() => {
    if (!open || !closeOnEscape || disableClose) return;
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        event.stopPropagation();
        onClose();
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [open, closeOnEscape, disableClose, onClose]);

  if (!open) return null;

  const accessibleTitle =
    ariaLabel ?? (typeof title === "string" ? title : "Side Panel");

  const bodyOverflowClasses = scrollable
    ? "overflow-y-auto overscroll-contain"
    : "flex flex-col overflow-hidden";

  return (
    <>
      <div
        aria-hidden="true"
        onClick={() => {
          if (closeOnBackdrop && !disableClose) onClose();
        }}
        className="fixed inset-x-0 top-14 bottom-0 z-30 bg-surface-overlay backdrop-blur-xs lg:hidden"
      />
      <aside
        role="complementary"
        aria-label={accessibleTitle}
        data-testid={panelTestId}
        className={`fixed inset-x-3 top-16 z-40 mx-auto flex max-h-[calc(100vh-5rem)] max-h-[calc(100dvh-5rem)] max-w-xl flex-col overflow-hidden rounded-xl border border-border-subtle bg-surface-card shadow-2xl lg:inset-x-auto lg:left-auto lg:top-16 lg:right-4 lg:bottom-auto lg:mx-0 lg:h-fit lg:max-h-[calc(100vh-5.5rem)] lg:max-h-[calc(100dvh-5.5rem)] ${
          size === "wide"
            ? "lg:max-w-none lg:w-[600px] xl:w-[700px]"
            : "lg:w-[480px] xl:w-[540px]"
        } lg:shadow-xl ${className}`}
      >
        <div className="flex items-start justify-between gap-3 border-b border-border-subtle px-4 py-3 shrink-0">
          <div className="min-w-0">
            <h2 className="text-sm font-bold text-text-primary">{title}</h2>
            {description && (
              <p className="text-[11px] text-text-muted leading-snug">
                {description}
              </p>
            )}
          </div>
          <Button
            type="button"
            data-testid={closeButtonTestId}
            aria-label={closeButtonAriaLabel || `Hide ${accessibleTitle} panel`}
            title={closeButtonTitle}
            size="sm"
            variant="ghost"
            icon="panel-right-close"
            disabled={disableClose}
            onClick={() => {
              if (!disableClose) onClose();
            }}
          >
            {closeButtonLabel}
          </Button>
        </div>

        <div className={`flex-1 min-h-0 p-4 ${bodyOverflowClasses} ${bodyClassName}`}>
          {children}
        </div>

        {footer && (
          <div className="shrink-0 border-t border-border-subtle px-4 py-3">
            {footer}
          </div>
        )}
      </aside>
    </>
  );
}

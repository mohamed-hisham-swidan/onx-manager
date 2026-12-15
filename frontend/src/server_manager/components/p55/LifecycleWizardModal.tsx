import React from "react";
import { Icon, type IconName } from "@/components/ui/Icon";
import { Modal } from "@/components/ui/Modal";

export interface WizardStepDefinition {
  step: number;
  label: string;
}

export interface LifecycleWizardModalProps {
  open: boolean;
  onClose: () => void;
  icon: IconName;
  title: string;
  subtitle: string;
  steps: WizardStepDefinition[];
  currentStep: number;
  blockDismiss?: boolean;
  children: React.ReactNode;
  footer?: React.ReactNode;
  headerBadge?: React.ReactNode;
  modalTestId?: string;
  ariaLabel?: string;
}

/**
 * Shared centered modal shell for lifecycle wizards (Install Modpack & Change Version).
 * Built strictly on `<Modal size="2xl">` (`max-w-3xl`) using semantic tokens only.
 */
export function LifecycleWizardModal({
  open,
  onClose,
  icon,
  title,
  subtitle,
  steps,
  currentStep,
  blockDismiss = false,
  children,
  footer,
  headerBadge,
  modalTestId,
  ariaLabel,
}: LifecycleWizardModalProps) {
  const headerTitle = (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2.5">
        <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-border-subtle bg-surface-elevated text-text-accent">
          <Icon name={icon} size={16} />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-base font-semibold text-text-primary">{title}</span>
            {headerBadge}
          </div>
          <p className="mt-0.5 wrap-anywhere text-sm font-normal text-text-muted">{subtitle}</p>
        </div>
      </div>

      {steps.length > 0 && (
        <nav
          aria-label="Wizard steps"
          data-testid="wizard-step-indicator"
          className="flex flex-wrap items-center gap-2 pt-0.5"
        >
          <span className="text-sm font-medium sm:hidden">Step {currentStep} of {steps.length} · {steps.find((s) => s.step === currentStep)?.label}</span>
          {steps.map((item, idx) => {
            const isCurrent = item.step === currentStep;
            const isDone = item.step < currentStep;
            return (
              <React.Fragment key={item.step}>
                <div
                  aria-current={isCurrent ? "step" : undefined}
                  className="hidden sm:inline-flex items-center gap-1.5"
                >
                  <span
                    className={`inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[10px] font-bold transition-colors ${
                      isCurrent
                        ? "bg-accent-primary text-accent-contrast-text"
                        : isDone
                          ? "border border-status-success-border bg-status-success-bg text-status-success"
                          : "border border-border-subtle bg-surface-muted text-text-muted"
                    }`}
                  >
                    {isDone ? <Icon name="check" size={11} /> : item.step}
                  </span>
                  <span
                    className={`text-xs ${
                      isCurrent
                        ? "font-semibold text-text-primary"
                        : isDone
                          ? "font-medium text-text-secondary"
                          : "text-text-muted"
                    }`}
                  >
                    {item.label}
                  </span>
                </div>
                {idx < steps.length - 1 && (
                  <span
                    aria-hidden="true"
                    className="hidden h-px w-4 bg-border-subtle sm:block"
                  />
                )}
              </React.Fragment>
            );
          })}
        </nav>
      )}
    </div>
  );

  return (
    <Modal
      open={open}
      onClose={blockDismiss ? () => undefined : onClose}
      size="2xl"
      title={headerTitle}
      ariaLabel={ariaLabel ?? title}
      showCloseButton={!blockDismiss}
      closeOnBackdrop={!blockDismiss}
      closeOnEscape={!blockDismiss}
      disableClose={blockDismiss}
      closeButtonAriaLabel={`Close ${title}`}
      footer={footer}
      bodyClassName="space-y-4"
    >
      <div data-testid={modalTestId} className="space-y-4 min-w-0">
        {children}
      </div>
    </Modal>
  );
}

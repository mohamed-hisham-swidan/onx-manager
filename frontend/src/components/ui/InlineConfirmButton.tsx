import React, { useCallback, useEffect, useRef, useState } from "react";
import { Icon, type IconName } from "@/components/ui/Icon";

export type InlineConfirmVariant = "danger" | "danger-soft" | "secondary" | "ghost";
export type InlineConfirmSize = "xs" | "sm" | "md" | "lg";

export interface InlineConfirmButtonProps {
  label: string;
  confirmLabel?: string;
  onConfirm: () => void | Promise<void>;
  disabled?: boolean;
  isLoading?: boolean;
  loadingLabel?: string;
  autoResetMs?: number;
  variant?: InlineConfirmVariant;
  size?: InlineConfirmSize;
  icon?: IconName;
  iconOnly?: boolean;
  stopPropagation?: boolean;
  className?: string;
  title?: string;
  ariaLabel?: string;
  "data-testid"?: string;
}

const idleVariantStyles: Record<InlineConfirmVariant, string> = {
  danger:
    "bg-status-danger text-accent-contrast-text hover:opacity-90 active:opacity-100 border-transparent shadow-xs",
  "danger-soft":
    "border-status-danger/40 bg-status-danger-bg text-status-danger hover:opacity-90",
  secondary:
    "bg-surface-card text-text-primary hover:bg-surface-hover border-border-subtle hover:border-border-hover active:bg-surface-active shadow-2xs",
  ghost:
    "bg-transparent text-status-danger hover:bg-status-danger-bg border-transparent",
};

const armedVariantStyle =
  "bg-status-danger text-accent-contrast-text hover:opacity-90 active:opacity-100 border-status-danger shadow-xs ring-2 ring-status-danger/30";

const sizeStyles: Record<InlineConfirmSize, string> = {
  xs: "px-2 py-1 text-xs gap-1 rounded-md",
  sm: "px-2.5 py-1.5 text-xs font-medium gap-1.5 rounded-lg",
  md: "px-3.5 py-2 text-sm font-medium gap-2 rounded-lg",
  lg: "px-4.5 py-2.5 text-base font-medium gap-2.5 rounded-xl",
};

const iconOnlySizeStyles: Record<InlineConfirmSize, string> = {
  xs: "p-1 rounded-md",
  sm: "p-1.5 rounded-lg",
  md: "p-2 rounded-lg",
  lg: "p-2.5 rounded-xl",
};

export function InlineConfirmButton({
  label,
  confirmLabel = "Sure?",
  onConfirm,
  disabled = false,
  isLoading = false,
  loadingLabel,
  autoResetMs = 5000,
  variant = "danger",
  size = "sm",
  icon,
  iconOnly = false,
  stopPropagation = false,
  className = "",
  title,
  ariaLabel,
  "data-testid": dataTestId,
}: InlineConfirmButtonProps) {
  const [armed, setArmed] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const timerRef = useRef<number | null>(null);

  const isDisabled = disabled || isLoading;
  const [prevDisabled, setPrevDisabled] = useState(isDisabled);
  if (prevDisabled !== isDisabled) {
    setPrevDisabled(isDisabled);
    if (isDisabled && armed) {
      setArmed(false);
    }
  }
  const isArmed = armed && !isDisabled;

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const disarm = useCallback(() => {
    clearTimer();
    setArmed(false);
  }, [clearTimer]);

  // Clear timer on unmount
  useEffect(() => clearTimer, [clearTimer]);

  // Auto-disarm after autoResetMs while armed
  useEffect(() => {
    if (!isArmed) {
      clearTimer();
      return;
    }
    if (autoResetMs > 0) {
      timerRef.current = window.setTimeout(() => {
        timerRef.current = null;
        setArmed(false);
      }, autoResetMs);
    }
    return clearTimer;
  }, [isArmed, autoResetMs, clearTimer]);

  // Disarm on outside pointerdown (without swallowing second click on the button itself)
  useEffect(() => {
    if (!isArmed) return;
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (target && buttonRef.current?.contains(target)) {
        return;
      }
      disarm();
    };
    document.addEventListener("pointerdown", handlePointerDown, true);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown, true);
    };
  }, [isArmed, disarm]);

  // Disarm on Escape without letting parent modals close
  useEffect(() => {
    if (!isArmed) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        disarm();
      }
    };
    window.addEventListener("keydown", handleKeyDown, true);
    return () => {
      window.removeEventListener("keydown", handleKeyDown, true);
    };
  }, [isArmed, disarm]);

  const handleClick = (event: React.MouseEvent<HTMLButtonElement>) => {
    if (stopPropagation) {
      event.stopPropagation();
    }
    if (isDisabled) return;

    if (!isArmed) {
      setArmed(true);
      return;
    }

    disarm();
    void onConfirm();
  };

  const handleBlur = (event: React.FocusEvent<HTMLButtonElement>) => {
    if (!isArmed) return;
    const nextTarget = event.relatedTarget as Node | null;
    if (nextTarget && buttonRef.current?.contains(nextTarget)) {
      return;
    }
    disarm();
  };

  const iconSize = size === "xs" || size === "sm" ? 14 : 16;
  const computedSizeClass =
    iconOnly && !isArmed && !isLoading ? iconOnlySizeStyles[size] : sizeStyles[size];
  const computedVariantClass = isArmed ? armedVariantStyle : idleVariantStyles[variant];

  const computedAriaLabel = ariaLabel
    ? isArmed
      ? `${confirmLabel} (${ariaLabel})`
      : ariaLabel
    : undefined;

  const computedTitle = isArmed ? `Click again to confirm (${label})` : title ?? label;

  return (
    <button
      ref={buttonRef}
      type="button"
      disabled={isDisabled}
      aria-label={computedAriaLabel}
      aria-live="polite"
      title={computedTitle}
      data-testid={dataTestId}
      data-armed={isArmed ? "true" : "false"}
      onClick={handleClick}
      onBlur={handleBlur}
      className={`inline-flex items-center justify-center font-medium border transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus disabled:pointer-events-none disabled:opacity-50 cursor-pointer whitespace-nowrap ${computedVariantClass} ${computedSizeClass} ${className}`}
    >
      {isLoading ? (
        <>
          <span className="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-current border-t-transparent" />
          {loadingLabel ? <span>{loadingLabel}</span> : !iconOnly ? <span>{label}</span> : null}
        </>
      ) : isArmed ? (
        <>
          {icon && <Icon name={icon} size={iconSize} />}
          <span>{confirmLabel}</span>
        </>
      ) : (
        <>
          {icon && <Icon name={icon} size={iconSize} />}
          {!iconOnly && <span>{label}</span>}
        </>
      )}
    </button>
  );
}

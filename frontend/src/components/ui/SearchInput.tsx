import React from "react";
import { Icon } from "@/components/ui/Icon";

export interface SearchInputProps
  extends Omit<
    React.InputHTMLAttributes<HTMLInputElement>,
    "value" | "onChange" | "type" | "size"
  > {
  value: string;
  onChange: (value: string) => void;
  onClear?: () => void;
  isLoading?: boolean;
  allowFormSubmit?: boolean;
  preventFormSubmit?: boolean;
  variant?: "default" | "terminal";
  size?: "xs" | "sm" | "md";
  iconSize?: number;
  clearAriaLabel?: string;
  containerClassName?: string;
  inputClassName?: string;
}

const SIZE_CLASSES: Record<NonNullable<SearchInputProps["size"]>, string> = {
  xs: "py-1 ps-7 text-xs rounded-md",
  sm: "py-1.5 ps-8 text-xs rounded-lg",
  md: "h-9 ps-9 text-sm rounded-lg",
};

const ICON_LEFT_CLASSES: Record<NonNullable<SearchInputProps["size"]>, string> = {
  xs: "ps-2",
  sm: "ps-2.5",
  md: "ps-3",
};

const DEFAULT_ICON_SIZE: Record<NonNullable<SearchInputProps["size"]>, number> = {
  xs: 12,
  sm: 14,
  md: 15,
};

export const SearchInput = React.forwardRef<HTMLInputElement, SearchInputProps>(
  (
    {
      value,
      onChange,
      onClear,
      isLoading = false,
      allowFormSubmit = false,
      preventFormSubmit,
      variant = "default",
      size = "md",
      iconSize,
      clearAriaLabel = "Clear search",
      containerClassName = "",
      inputClassName = "",
      placeholder,
      "aria-label": ariaLabel,
      onKeyDown,
      ...rest
    },
    ref,
  ) => {
    const shouldPreventSubmit = allowFormSubmit
      ? false
      : (preventFormSubmit ?? true);
    const hasValue = value.length > 0;
    const resolvedIconSize = iconSize ?? DEFAULT_ICON_SIZE[size];

    const handleClear = () => {
      onChange("");
      onClear?.();
    };

    const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
      onKeyDown?.(e);
      if (e.defaultPrevented) return;

      if (e.key === "Escape" && hasValue) {
        e.preventDefault();
        e.stopPropagation();
        handleClear();
        return;
      }

      if (e.key === "Enter" && shouldPreventSubmit) {
        e.preventDefault();
      }
    };

    const rightPadClass = hasValue && isLoading ? "pe-14" : "pe-8";

    const variantClasses =
      variant === "terminal"
        ? "border border-terminal-border bg-terminal-bg font-mono text-terminal-text placeholder:text-terminal-muted focus:border-border-focus focus:outline-hidden"
        : "border border-border-default bg-surface-page text-text-primary placeholder:text-text-muted focus:border-border-focus focus:outline-hidden focus:ring-1 focus:ring-border-focus";

    const iconToneClass =
      variant === "terminal" ? "text-terminal-muted" : "text-text-muted";

    const clearToneClass =
      variant === "terminal"
        ? "text-terminal-muted hover:text-terminal-text"
        : "text-text-muted hover:text-text-primary";

    return (
      <div className={`relative ${containerClassName}`}>
        <span
          className={`pointer-events-none absolute inset-y-0 start-0 flex items-center ${ICON_LEFT_CLASSES[size]} ${iconToneClass}`}
        >
          <Icon name="search" size={resolvedIconSize} />
        </span>
        <input
          ref={ref}
          type="text"
          role="searchbox"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder={placeholder}
          aria-label={ariaLabel ?? placeholder ?? "Search"}
          className={`w-full transition-colors ${SIZE_CLASSES[size]} ${rightPadClass} ${variantClasses} ${inputClassName}`}
          {...rest}
        />
        {(isLoading || hasValue) && (
          <div className="absolute inset-y-0 end-0 flex items-center gap-1 pe-2">
            {isLoading && (
              <span
                role="status"
                aria-label="Searching"
                className={`inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-current border-t-transparent ${iconToneClass}`}
              />
            )}
            {hasValue && (
              <button
                type="button"
                onClick={handleClear}
                aria-label={clearAriaLabel}
                className={`rounded p-0.5 transition-colors cursor-pointer ${clearToneClass}`}
              >
                <Icon name="x" size={size === "xs" ? 11 : 13} />
              </button>
            )}
          </div>
        )}
      </div>
    );
  },
);

SearchInput.displayName = "SearchInput";

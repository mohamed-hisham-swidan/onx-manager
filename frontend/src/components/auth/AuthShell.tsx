import { useState, type ReactNode } from "react";
import { BrandLogo } from "@/components/brand/BrandLogo";
import { Icon } from "@/components/ui/Icon";

export const MINECRAFT_DISCLAIMER =
  "Not an official Minecraft product. Not approved by or associated with Mojang or Microsoft.";

export interface AuthShellProps {
  children: ReactNode;
  subtitle?: string;
  maxWidthClass?: string;
}

export function AuthShell({
  children,
  subtitle,
  maxWidthClass = "max-w-md",
}: AuthShellProps) {
  return (
    <div
      className="min-h-screen flex flex-col items-center justify-center bg-surface-page px-4 py-8 sm:py-12 relative overflow-x-hidden"
      style={{
        background:
          "radial-gradient(ellipse at 50% 12%, color-mix(in srgb, var(--accent-primary) 7%, transparent) 0%, transparent 65%), var(--surface-page)",
      }}
    >
      <div className={`w-full ${maxWidthClass} flex-1 flex flex-col justify-center`}>
        <div className="flex flex-col items-center mb-6 text-center">
          <BrandLogo variant="full" size="md" />
          {subtitle && (
            <p className="text-sm text-text-muted mt-2 max-w-sm">
              {subtitle}
            </p>
          )}
        </div>

        <div className={`w-full ${maxWidthClass}`}>
          {children}
        </div>
      </div>

      <footer className="mt-8 w-full max-w-md text-center">
        <p className="text-[11px] leading-relaxed text-text-muted">
          {MINECRAFT_DISCLAIMER}
        </p>
      </footer>
    </div>
  );
}

export interface AuthPasswordInputProps {
  id: string;
  name?: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  autoComplete?: string;
  required?: boolean;
  showPassword?: boolean;
  onToggleShowPassword?: () => void;
}

export function AuthPasswordInput({
  id,
  name,
  label,
  value,
  onChange,
  placeholder,
  autoComplete,
  required,
  showPassword: controlledShow,
  onToggleShowPassword,
}: AuthPasswordInputProps) {
  const [internalShow, setInternalShow] = useState(false);
  const isShown = controlledShow !== undefined ? controlledShow : internalShow;
  const toggleShow = onToggleShowPassword ?? (() => setInternalShow((v) => !v));

  return (
    <div>
      <label htmlFor={id} className="block text-sm font-medium text-text-secondary mb-1.5">
        {label}
      </label>
      <div className="relative">
        <input
          id={id}
          name={name ?? id}
          type={isShown ? "text" : "password"}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          className="h-11 w-full px-3.5 pr-11 rounded-lg border border-border-default bg-surface-page text-text-primary text-sm transition-colors focus:outline-none focus:ring-2 focus:ring-border-focus"
          placeholder={placeholder}
          autoComplete={autoComplete}
          required={required}
        />
        <button
          type="button"
          onClick={toggleShow}
          className="absolute inset-y-0 right-0 flex items-center px-3 text-text-muted hover:text-text-primary rounded-r-lg focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus cursor-pointer"
          aria-label={isShown ? "Hide password" : "Show password"}
          aria-pressed={isShown}
        >
          <Icon name={isShown ? "eye-off" : "eye"} size={16} />
        </button>
      </div>
    </div>
  );
}

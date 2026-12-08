import { useState, type ReactNode } from "react";
import { BrandLogo } from "@/components/brand/BrandLogo";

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
  placeholder = "••••••••",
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
        >
          {isShown ? (
            <svg aria-hidden="true" className="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
              <path strokeLinecap="round" strokeLinejoin="round" d="M13.875 18.825A10.05 10.05 0 0112 19c-4.478 0-8.268-2.943-9.543-7a9.97 9.97 0 011.563-3.029m5.858.908a3 3 0 114.243 4.243M9.878 9.878l4.242 4.242M9.878 9.878L3 3m6.878 6.878L21 21" />
            </svg>
          ) : (
            <svg aria-hidden="true" className="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
              <path strokeLinecap="round" strokeLinejoin="round" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z" />
              <path strokeLinecap="round" strokeLinejoin="round" d="M2.458 12C3.732 7.943 7.523 5 12 5c4.478 0 8.268 2.943 9.542 7-1.274 4.057-5.064 7-9.542 7-4.477 0-8.268-2.943-9.542-7z" />
            </svg>
          )}
        </button>
      </div>
    </div>
  );
}

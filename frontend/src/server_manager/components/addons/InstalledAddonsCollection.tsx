import type { ReactNode } from "react";
import { InlineConfirmButton } from "@/components/ui/InlineConfirmButton";
import { Pagination } from "@/components/ui/Pagination";
import type { ViewMode } from "@/components/ui/ViewModeToggle";

type Metadata = readonly [primary: ReactNode, secondary: ReactNode];

interface InstalledAddonsCollectionProps {
  mode: ViewMode;
  label: string;
  columns: readonly [name: string, primary: string, secondary: string];
  totalItems: number;
  page: number;
  pageSize: number;
  onPageChange: (page: number) => void;
  children: ReactNode;
}

export function InstalledAddonsCollection({
  mode,
  label,
  columns: [nameColumn, primaryColumn, secondaryColumn],
  totalItems,
  page,
  pageSize,
  onPageChange,
  children,
}: InstalledAddonsCollectionProps) {
  const isList = mode === "list";

  return (
    <div className={isList ? "rounded-xl border border-border-default bg-surface-card shadow-xs" : "space-y-4"}>
      {isList ? (
        <div className="overflow-x-auto rounded-t-xl">
          <table aria-label={label} className="w-full text-sm">
            <thead>
              <tr className="border-b border-border-subtle bg-surface-page/50">
                <th scope="col" className="px-4 py-3 text-left font-medium text-text-muted">{nameColumn}</th>
                <th scope="col" className="hidden px-4 py-3 text-left font-medium text-text-muted sm:table-cell">{primaryColumn}</th>
                <th scope="col" className="hidden px-4 py-3 text-left font-medium text-text-muted md:table-cell">{secondaryColumn}</th>
                <th scope="col" className="px-4 py-3 text-left font-medium text-text-muted">Status</th>
                <th scope="col" className="px-4 py-3 text-right font-medium text-text-muted">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border-subtle">{children}</tbody>
          </table>
        </div>
      ) : (
        <ul role="list" aria-label={label} className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {children}
        </ul>
      )}

      {totalItems > pageSize && (
        <div className={isList ? "border-t border-border-subtle p-3" : "pt-2"}>
          <Pagination totalItems={totalItems} pageSize={pageSize} page={page} onPageChange={onPageChange} />
        </div>
      )}
    </div>
  );
}

interface InstalledAddonProps {
  mode: ViewMode;
  icon: ReactNode;
  title: string;
  description?: string | null;
  filename?: string | null;
  badges?: ReactNode;
  metadata: Metadata;
  status: ReactNode;
  actions: ReactNode;
  onReveal?: () => void;
}

export function InstalledAddon({
  mode,
  icon,
  title,
  description,
  filename,
  badges,
  metadata: [primary, secondary],
  status,
  actions,
  onReveal,
}: InstalledAddonProps) {
  if (mode === "list") {
    return (
      <tr className="transition-colors hover:bg-surface-hover/50">
        <td className="px-4 py-3">
          <div className="flex items-start gap-3">
            {icon}
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                {onReveal ? (
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      onReveal();
                    }}
                    className="cursor-pointer text-left font-medium text-text-primary transition-colors hover:text-text-accent"
                    title={`Show ${title} in Files`}
                  >
                    {title}
                  </button>
                ) : (
                  <p className="font-medium text-text-primary">{title}</p>
                )}
                {badges}
              </div>
              {description && <p title={description} className="mt-0.5 line-clamp-1 text-xs text-text-muted">{description}</p>}
              {filename && onReveal ? (
                <button
                  type="button"
                  title={filename}
                  onClick={(e) => {
                    e.stopPropagation();
                    onReveal();
                  }}
                  className="mt-0.5 block max-w-full cursor-pointer truncate text-left font-mono text-xs text-text-muted opacity-80 transition-colors hover:text-text-accent"
                >
                  {filename}
                </button>
              ) : null}
              {filename && !onReveal && <p title={filename} className="mt-0.5 truncate font-mono text-xs text-text-muted opacity-80">{filename}</p>}
            </div>
          </div>
        </td>
        <td className="hidden px-4 py-3 text-text-muted sm:table-cell">{primary}</td>
        <td className="hidden px-4 py-3 text-text-muted md:table-cell">{secondary}</td>
        <td className="px-4 py-3">{status}</td>
        <td className="px-4 py-3">
          <div className="flex items-center justify-end gap-1.5">{actions}</div>
        </td>
      </tr>
    );
  }

  return (
    <li
      onClick={onReveal}
      tabIndex={onReveal ? 0 : undefined}
      role={onReveal ? "button" : undefined}
      aria-label={onReveal ? `Show ${title} in Files` : undefined}
      title={onReveal ? `Show ${title} in Files` : undefined}
      onKeyDown={
        onReveal
          ? (e) => {
              if (e.target !== e.currentTarget) return;
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                onReveal();
              }
            }
          : undefined
      }
      className={`flex min-w-0 flex-col justify-between rounded-lg border border-border-subtle bg-surface-card p-4 transition-colors hover:border-border-default ${
        onReveal
          ? "cursor-pointer focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
          : ""
      }`}
    >
      <div>
        <div className="flex items-start gap-3">
          {icon}
          <div className="min-w-0 flex-1">
            <h3 title={title} className="truncate text-[15px] font-semibold text-text-primary">{title}</h3>
            <div className="mt-1 flex flex-wrap items-center gap-1.5 text-xs text-text-muted">
              {primary}
              {secondary}
              {badges}
            </div>
          </div>
        </div>
        {description && <p title={description} className="mt-3 line-clamp-2 text-[13px] leading-[1.45] text-text-muted">{description}</p>}
        {filename && (
          <p title={filename} className="mt-2.5 truncate rounded border border-border-subtle/50 bg-surface-page px-2 py-1 font-mono text-[11px] text-text-muted">
            {filename}
          </p>
        )}
      </div>
      <div className="mt-3.5 flex flex-wrap items-center justify-between gap-2 border-t border-border-subtle pt-3">
        <div onClick={(e) => e.stopPropagation()}>{status}</div>
        <div className="ml-auto flex items-center gap-1.5" onClick={(e) => e.stopPropagation()}>
          {actions}
        </div>
      </div>
    </li>
  );
}

export function InstalledAddonToggle({
  name,
  enabled,
  disabled,
  showLabel = false,
  onToggle,
}: {
  name: string;
  enabled: boolean;
  disabled: boolean;
  showLabel?: boolean;
  onToggle: () => void;
}) {
  const label = `${enabled ? "Disable" : "Enable"} ${name}`;

  return (
    <div className="flex items-center gap-2">
      <button
        type="button"
        role="switch"
        aria-checked={enabled}
        aria-label={label}
        title={label}
        disabled={disabled}
        onClick={(e) => {
          e.stopPropagation();
          onToggle();
        }}
        className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full border-2 border-transparent transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus disabled:cursor-not-allowed disabled:opacity-40 ${
          enabled ? "bg-status-success" : "bg-border-strong"
        }`}
      >
        <span
          aria-hidden="true"
          className={`pointer-events-none inline-block h-4 w-4 transform rounded-full bg-surface-card shadow-xs transition-transform ${
            enabled ? "translate-x-4" : "translate-x-0"
          }`}
        />
      </button>
      {showLabel && (
        <span className={`text-xs font-medium ${enabled ? "text-status-success" : "text-text-muted"}`}>
          {enabled ? "Enabled" : "Disabled"}
        </span>
      )}
    </div>
  );
}

export function InstalledAddonUninstall({
  name,
  disabled,
  iconOnly,
  onUninstall,
}: {
  name: string;
  disabled: boolean;
  iconOnly: boolean;
  onUninstall: () => void;
}) {
  const label = `Uninstall ${name}`;

  return (
    <InlineConfirmButton
      label="Uninstall"
      confirmLabel="Sure?"
      variant={iconOnly ? "ghost" : "danger-soft"}
      size="xs"
      icon="trash"
      iconOnly={iconOnly}
      disabled={disabled}
      stopPropagation
      ariaLabel={label}
      title={label}
      onConfirm={onUninstall}
    />
  );
}

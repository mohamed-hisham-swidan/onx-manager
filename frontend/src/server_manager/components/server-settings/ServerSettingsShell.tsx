import React, { useRef } from "react";
import { Link } from "react-router-dom";
import { Icon } from "@/components/ui/Icon";
import { SearchInput } from "@/components/ui/SearchInput";
import {
  SERVER_SETTINGS_NAV_ITEMS,
  type ServerSettingsNavItem,
  type ServerSettingsTabId,
} from "./serverSettingsModel";

export interface ServerSettingsShellProps {
  serverId: string;
  activeTab: ServerSettingsTabId;
  onTabChange: (tab: ServerSettingsTabId) => void;
  searchQuery: string;
  onSearchChange: (q: string) => void;
  gitBacked: boolean;
  activeBranch?: string;
  canDelete: boolean;
  topNotice?: React.ReactNode;
  topBanners?: React.ReactNode;
  children: React.ReactNode;
  footer?: React.ReactNode;
}

export function ServerSettingsShell({
  serverId,
  activeTab,
  onTabChange,
  searchQuery,
  onSearchChange,
  gitBacked,
  activeBranch,
  canDelete,
  topNotice,
  topBanners,
  children,
  footer,
}: ServerSettingsShellProps) {
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  const configItems = SERVER_SETTINGS_NAV_ITEMS.filter(
    (item) => item.group === "configuration",
  );
  const lifecycleItems = SERVER_SETTINGS_NAV_ITEMS.filter(
    (item) => item.group === "lifecycle",
  );
  const allItems = SERVER_SETTINGS_NAV_ITEMS;

  const isSearching = searchQuery.trim().length > 0;
  const isNonMainBranch = Boolean(
    gitBacked && activeBranch && activeBranch !== "main",
  );
  const serverPropsLink = isNonMainBranch
    ? `/servers/${serverId}/files?file=server.properties&branch=${encodeURIComponent(activeBranch!)}`
    : `/servers/${serverId}/files?file=server.properties`;

  const handleTabKeyDown = (
    e: React.KeyboardEvent<HTMLButtonElement>,
    currentIndex: number,
  ) => {
    if (
      e.key !== "ArrowUp" &&
      e.key !== "ArrowDown" &&
      e.key !== "Home" &&
      e.key !== "End"
    ) {
      return;
    }
    e.preventDefault();
    let targetIndex = currentIndex;
    if (e.key === "ArrowUp") {
      targetIndex = (currentIndex - 1 + allItems.length) % allItems.length;
    } else if (e.key === "ArrowDown") {
      targetIndex = (currentIndex + 1) % allItems.length;
    } else if (e.key === "Home") {
      targetIndex = 0;
    } else if (e.key === "End") {
      targetIndex = allItems.length - 1;
    }
    const target = allItems[targetIndex];
    if (target) {
      onSearchChange("");
      onTabChange(target.id);
      tabRefs.current[`vertical-${target.id}`]?.focus();
    }
  };

  const renderDesktopButton = (item: ServerSettingsNavItem) => {
    const isActive = !isSearching && activeTab === item.id;
    const idx = allItems.findIndex((i) => i.id === item.id);
    const locked = item.id === "danger" && !canDelete;

    return (
      <button
        key={item.id}
        ref={(el) => {
          tabRefs.current[`vertical-${item.id}`] = el;
        }}
        id={`server-settings-tab-${item.id}`}
        type="button"
        role="tab"
        aria-selected={isActive}
        aria-controls="server-settings-tabpanel"
        tabIndex={isActive ? 0 : -1}
        onClick={() => {
          onSearchChange("");
          onTabChange(item.id);
        }}
        onKeyDown={(e) => handleTabKeyDown(e, idx)}
        className={`relative w-full flex items-center justify-between gap-2.5 rounded-lg px-3 py-2 text-sm transition-colors cursor-pointer text-left focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus ${
          isActive
            ? item.danger
              ? "bg-status-danger-bg text-status-danger font-medium"
              : "bg-accent-primary/10 text-text-accent font-medium"
            : item.danger
              ? "text-text-secondary hover:text-status-danger hover:bg-status-danger-bg/40 font-medium"
              : "text-text-secondary hover:text-text-primary hover:bg-surface-hover font-medium"
        }`}
      >
        {isActive && (
          <span
            aria-hidden="true"
            className={`absolute left-0 top-1/2 -translate-y-1/2 h-4 w-[3px] rounded-full ${
              item.danger ? "bg-status-danger" : "bg-accent-primary"
            }`}
          />
        )}
        <span className="flex items-center gap-2.5 min-w-0">
          <Icon
            name={item.icon}
            size={16}
            className={
              isActive
                ? item.danger
                  ? "text-status-danger shrink-0"
                  : "text-text-accent shrink-0"
                : "text-text-muted shrink-0"
            }
          />
          <span className="truncate">{item.label}</span>
        </span>
        {locked && <Icon name="lock" size={13} className="text-text-muted shrink-0" />}
      </button>
    );
  };

  return (
    <div className="mx-auto w-full max-w-6xl xl:max-w-[80rem] space-y-4">
      <div className="flex flex-col @4xl:flex-row @4xl:items-stretch gap-6 @4xl:gap-8">
        {/* Narrow Viewport Search + Accessible Section Picker */}
        <div className="@4xl:hidden space-y-2.5 bg-surface-page pb-2 border-b border-border-subtle">
          <SearchInput
            size="sm"
            preventFormSubmit
            value={searchQuery}
            onChange={onSearchChange}
            placeholder="Search settings..."
            aria-label="Search server settings"
            inputClassName="py-2 bg-surface-card border-border-subtle"
          />

          <div className="flex flex-wrap items-center justify-between gap-2.5">
            <div className="flex items-center gap-2 min-w-[200px] flex-1">
              <label
                htmlFor="server-settings-section-picker"
                className="text-xs font-medium text-text-muted shrink-0"
              >
                Section
              </label>
              <select
                id="server-settings-section-picker"
                aria-label="Server settings section"
                value={activeTab}
                onChange={(e) => {
                  onSearchChange("");
                  onTabChange(e.target.value as ServerSettingsTabId);
                }}
                className="h-9 min-w-0 flex-1 rounded-lg border border-border-default bg-surface-card px-3 py-1.5 text-sm font-medium text-text-primary focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
              >
                <optgroup label="Configuration">
                  {configItems.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.label}
                    </option>
                  ))}
                </optgroup>
                <optgroup label="Lifecycle & System">
                  {lifecycleItems.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.label}
                    </option>
                  ))}
                </optgroup>
              </select>
            </div>

            <Link
              to={serverPropsLink}
              data-testid="edit-server-properties-link-mobile"
              className="inline-flex items-center gap-1.5 text-xs font-medium text-text-secondary hover:text-text-accent transition-colors shrink-0"
            >
              <Icon name="file" size={13} />
              <span>Edit server.properties →</span>
            </Link>
          </div>
        </div>

        {/* Desktop Left Rail */}
        <aside className="hidden @4xl:block @4xl:w-60 shrink-0 @4xl:border-r @4xl:border-border-subtle @4xl:pr-6">
          <div className="@4xl:sticky @4xl:top-32 flex flex-col gap-5">
            {/* Compact Rail Search */}
            <SearchInput
              size="sm"
              preventFormSubmit
              value={searchQuery}
              onChange={onSearchChange}
              placeholder="Search settings..."
              aria-label="Search server settings"
              inputClassName="py-2 bg-surface-card border-border-subtle"
            />

            <nav
              role="tablist"
              aria-label="Server settings navigation"
              aria-orientation="vertical"
              className="space-y-5"
            >
              <div className="space-y-1">
                <div className="flex flex-col items-start gap-1 px-3 pb-1">
                  <span className="text-[11px] font-semibold uppercase tracking-wider text-text-muted">
                    Configuration
                  </span>
                  {gitBacked && activeBranch && (
                    <span
                      data-testid="settings-branch-pill"
                      className="rounded-md bg-surface-muted px-1.5 py-0.5 font-mono text-[10px] font-medium text-text-secondary max-w-full wrap-anywhere"
                    >
                      {activeBranch === "main" ? "main" : `branch: ${activeBranch}`}
                    </span>
                  )}
                </div>
                {configItems.map(renderDesktopButton)}
              </div>

              <div className="space-y-1">
                <div className="px-3 pb-1 text-[11px] font-semibold uppercase tracking-wider text-text-muted">
                  Lifecycle &amp; System
                </div>
                {lifecycleItems.map(renderDesktopButton)}
              </div>
            </nav>

            <div className="border-t border-border-subtle pt-3 px-2">
              <Link
                to={serverPropsLink}
                data-testid="edit-server-properties-link"
                className="inline-flex items-center gap-1.5 text-xs font-medium text-text-secondary hover:text-text-accent transition-colors"
              >
                <Icon name="file" size={13} />
                <span>Edit server.properties →</span>
              </Link>
            </div>
          </div>
        </aside>

        {/* Right Content Workspace */}
        <div
          id="server-settings-tabpanel"
          role="tabpanel"
          aria-labelledby={
            isSearching ? undefined : `server-settings-tab-${activeTab}`
          }
          className="@container/form min-w-0 flex-1 max-w-4xl xl:max-w-5xl space-y-5"
        >
          {topNotice}
          {topBanners}
          {children}
          {footer}
        </div>
      </div>
    </div>
  );
}

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useAuthStore } from "@/stores/authStore";
import { useUIStore } from "@/stores/uiStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import { toast } from "@/stores/toastStore";
import { Icon } from "@/components/ui/Icon";
import { BrandLogo } from "@/components/brand/BrandLogo";
import { ConfigureCredentialsModal } from "@/components/auth/ConfigureCredentialsModal";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import type { OperationDetail } from "@/operations/types";

const OPERATION_LABELS: Record<string, string> = {
  MODPACK_INSTALL: "Modpack Install",
  SERVER_UPGRADE: "Server Upgrade",
  SERVER_CREATE: "Create Server",
  SERVER_IMPORT: "Import Server",
  SERVER_DELETE: "Delete Server",
  BACKUP_CREATE: "Create Backup",
  BACKUP_RESTORE: "Restore Backup",
  BACKUP_VERIFY: "Verify Backup",
  PLUGIN_INSTALL: "Install Plugin",
  MOD_INSTALL: "Install Mod",
};

function formatOperationLabel(op: OperationDetail): string {
  const known = OPERATION_LABELS[op.type];
  if (known) return known;
  return op.type
    .toLowerCase()
    .split("_")
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

function getOperationSubtitle(op: OperationDetail): string {
  const serverName =
    typeof op.metadata?.server_name === "string" && op.metadata.server_name.trim()
      ? op.metadata.server_name.trim()
      : null;
  const branch =
    typeof op.metadata?.branch === "string" && op.metadata.branch.trim()
      ? op.metadata.branch.trim()
      : null;
  const parts = [serverName, branch ? `branch ${branch}` : null].filter(Boolean);
  if (parts.length > 0) return parts.join(" · ");
  if (op.error_message && op.error_message.trim()) return op.error_message.trim();
  return op.status.replace(/_/g, " ").toLowerCase();
}

function isActiveStatus(status: string): boolean {
  return (
    status === "RUNNING" ||
    status === "PREPARING" ||
    status === "QUEUED" ||
    status === "CANCEL_REQUESTED"
  );
}

function isFailedStatus(status: string): boolean {
  return status === "FAILED" || status === "TIMED_OUT" || status === "CANCELLED";
}

export function TopBar() {
  const logout = useAuthStore((s) => s.logout);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);

  const theme = useUIStore((s) => s.theme);
  const toggleTheme = useUIStore((s) => s.toggleTheme);
  const sidebarOpen = useUIStore((s) => s.sidebarOpen);
  const mobileSidebarOpen = useUIStore((s) => s.mobileSidebarOpen);
  const toggleSidebar = useUIStore((s) => s.toggleSidebar);
  const toggleMobileSidebar = useUIStore((s) => s.toggleMobileSidebar);

  const operations = useOperationStore((s) => s.operations);
  const activeDrawerId = useOperationStore((s) => s.activeDrawerId);
  const openDrawer = useOperationStore((s) => s.openDrawer);

  const navigate = useNavigate();
  const { isLocalZeroLogin } = useDeploymentProfile();
  const hasSessionAccess = isAuthenticated || isLocalZeroLogin;

  const [showCredentialsModal, setShowCredentialsModal] = useState(false);
  const [loggingOut, setLoggingOut] = useState(false);
  const [switchingConnection, setSwitchingConnection] = useState(false);
  const [inboxOpen, setInboxOpen] = useState(false);
  const inboxRef = useRef<HTMLDivElement>(null);

  const [isDesktop, setIsDesktop] = useState<boolean>(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? !window.matchMedia("(max-width: 1023px)").matches
      : true,
  );

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia("(max-width: 1023px)");
    const onChange = (e: MediaQueryListEvent) => setIsDesktop(!e.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  useEffect(() => {
    if (!inboxOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (inboxRef.current && !inboxRef.current.contains(e.target as Node)) {
        setInboxOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setInboxOpen(false);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [inboxOpen]);

  const desktopBridge =
    typeof window !== "undefined" &&
    window.onxDesktop?.isDesktop === true &&
    typeof window.onxDesktop.switchConnection === "function"
      ? window.onxDesktop
      : null;

  const handleSwitchConnection = useCallback(async () => {
    if (!desktopBridge || switchingConnection) return;
    setSwitchingConnection(true);
    try {
      await desktopBridge.switchConnection();
    } catch (err: unknown) {
      toast(
        "error",
        "Switch Connection Failed",
        err instanceof Error ? err.message : "Could not open the connection switcher.",
      );
    } finally {
      setSwitchingConnection(false);
    }
  }, [desktopBridge, switchingConnection]);

  const { activeOpList, failedOpList, completedOpList, totalOps } = useMemo(() => {
    const sorted = Object.values(operations).sort(
      (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at),
    );
    const active = sorted.filter((op) => isActiveStatus(op.status));
    const failed = sorted.filter((op) => isFailedStatus(op.status)).slice(0, 5);
    const completed = sorted.filter((op) => op.status === "COMPLETED").slice(0, 5);
    return {
      activeOpList: active,
      failedOpList: failed,
      completedOpList: completed,
      totalOps: active.length + failed.length + completed.length,
    };
  }, [operations]);

  const hasActiveOps = activeOpList.length > 0;
  const hasFailedOps = failedOpList.length > 0;

  const handleLogout = useCallback(async () => {
    if (loggingOut) return;
    setLoggingOut(true);
    try {
      await logout();
      navigate("/login", { replace: true });
    } catch (err: unknown) {
      toast(
        "error",
        "Logout Failed",
        err instanceof TypeError
          ? "Could not reach the server. Your session was not confirmed revoked. Try again."
          : err instanceof Error ? err.message : "Unable to sign out right now. Please try again.",
      );
    } finally {
      setLoggingOut(false);
    }
  }, [loggingOut, logout, navigate]);

  const handleToggleSidebar = () => {
    if (isDesktop) {
      toggleSidebar();
    } else {
      toggleMobileSidebar();
    }
  };

  const isSidebarVisible = isDesktop ? sidebarOpen : mobileSidebarOpen;

  const handleSelectOperation = (opId: string) => {
    setInboxOpen(false);
    openDrawer(opId);
  };

  return (
    <header className="fixed left-0 right-0 top-0 z-40 flex h-14 items-center justify-between border-b border-border-subtle bg-surface-card px-4 text-text-primary shadow-2xs">
      <div className="flex items-center gap-3">
        {hasSessionAccess && (
          <button
            type="button"
            onClick={handleToggleSidebar}
            className="rounded-lg p-1.5 text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary focus:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus cursor-pointer"
            aria-label={isSidebarVisible ? "Close sidebar" : "Open sidebar"}
            aria-expanded={isSidebarVisible}
          >
            <Icon name="menu" size={22} />
          </button>
        )}
        <BrandLogo variant="full" size="sm" />
      </div>

      {(hasSessionAccess || desktopBridge) && (
        <div className="flex items-center gap-2">
          {desktopBridge && (
            <button
              type="button"
              onClick={() => void handleSwitchConnection()}
              disabled={switchingConnection}
              aria-label="Switch Connection"
              title="Switch Connection (Ctrl+Shift+K)"
              className="inline-flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-elevated px-2.5 py-1.5 text-xs font-medium text-text-primary transition-colors hover:border-border-hover hover:bg-surface-hover focus:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus disabled:opacity-50 cursor-pointer"
            >
              <Icon name="network" size={14} />
              <span>Switch Connection</span>
            </button>
          )}

          {hasSessionAccess && totalOps > 0 && (
            <div ref={inboxRef} className="relative">
              <button
                type="button"
                onClick={() => setInboxOpen((v) => !v)}
                aria-label="Background Operations"
                aria-expanded={inboxOpen}
                aria-haspopup="menu"
                data-testid="topbar-ops-inbox-btn"
                className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-semibold transition-colors cursor-pointer focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus ${
                  hasActiveOps
                    ? "border-accent-primary/40 bg-accent-primary/10 text-text-accent hover:bg-accent-primary/20"
                    : hasFailedOps
                      ? "border-status-danger-border bg-status-danger-bg text-status-danger hover:opacity-90"
                      : "border-border-subtle bg-surface-elevated text-text-secondary hover:bg-surface-hover hover:text-text-primary"
                }`}
              >
                {hasActiveOps ? (
                  <>
                    <span className="h-2 w-2 rounded-full bg-accent-primary animate-pulse" />
                    <span>Running ({activeOpList.length})</span>
                  </>
                ) : hasFailedOps ? (
                  <>
                    <span className="h-2 w-2 rounded-full bg-status-danger" />
                    <span>Failed ({failedOpList.length})</span>
                  </>
                ) : (
                  <>
                    <span className="h-2 w-2 rounded-full bg-status-success" />
                    <span>Tasks ({completedOpList.length})</span>
                  </>
                )}
                <Icon name="chevron-down" size={12} />
              </button>

              {inboxOpen && (
                <div
                  role="menu"
                  aria-label="Operation Inbox"
                  data-testid="operation-inbox-popover"
                  className="absolute right-0 mt-2 w-80 max-w-[calc(100vw-2rem)] rounded-xl border border-border-subtle bg-surface-card shadow-xl z-50 overflow-hidden"
                >
                  <div className="flex items-center justify-between border-b border-border-subtle px-3.5 py-2.5">
                    <span className="text-xs font-semibold text-text-primary">
                      Operation Inbox
                    </span>
                    <span className="text-[11px] font-mono text-text-muted">
                      {activeOpList.length} active
                    </span>
                  </div>

                  <div className="max-h-80 overflow-y-auto divide-y divide-border-subtle">
                    {activeOpList.length > 0 && (
                      <div className="p-2 space-y-1">
                        <div className="px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-text-muted">
                          Active
                        </div>
                        {activeOpList.map((op) => (
                          <button
                            key={op.id}
                            type="button"
                            role="menuitem"
                            onClick={() => handleSelectOperation(op.id)}
                            className={`w-full text-left rounded-lg px-2.5 py-2 transition-colors hover:bg-surface-hover cursor-pointer flex items-start justify-between gap-2 ${
                              activeDrawerId === op.id ? "bg-accent-primary/10" : ""
                            }`}
                          >
                            <div className="min-w-0">
                              <div className="text-xs font-semibold text-text-primary truncate">
                                {formatOperationLabel(op)}
                              </div>
                              <div className="text-[11px] text-text-muted truncate">
                                {getOperationSubtitle(op)}
                              </div>
                            </div>
                            <span className="shrink-0 rounded-full bg-status-info-bg border border-status-info-border px-1.5 py-0.5 text-[10px] font-medium text-status-info">
                              {op.status === "QUEUED" ? "Queued" : "Running"}
                            </span>
                          </button>
                        ))}
                      </div>
                    )}

                    {failedOpList.length > 0 && (
                      <div className="p-2 space-y-1">
                        <div className="px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-status-danger">
                          Failed
                        </div>
                        {failedOpList.map((op) => (
                          <button
                            key={op.id}
                            type="button"
                            role="menuitem"
                            onClick={() => handleSelectOperation(op.id)}
                            className={`w-full text-left rounded-lg px-2.5 py-2 transition-colors hover:bg-surface-hover cursor-pointer flex items-start justify-between gap-2 ${
                              activeDrawerId === op.id ? "bg-accent-primary/10" : ""
                            }`}
                          >
                            <div className="min-w-0">
                              <div className="text-xs font-semibold text-text-primary truncate">
                                {formatOperationLabel(op)}
                              </div>
                              <div className="text-[11px] text-text-muted truncate">
                                {getOperationSubtitle(op)}
                              </div>
                            </div>
                            <span className="shrink-0 rounded-full bg-status-danger-bg border border-status-danger-border px-1.5 py-0.5 text-[10px] font-medium text-status-danger">
                              {op.status === "CANCELLED" ? "Cancelled" : "Failed"}
                            </span>
                          </button>
                        ))}
                      </div>
                    )}

                    {completedOpList.length > 0 && (
                      <div className="p-2 space-y-1">
                        <div className="px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-text-muted">
                          Completed
                        </div>
                        {completedOpList.map((op) => (
                          <button
                            key={op.id}
                            type="button"
                            role="menuitem"
                            onClick={() => handleSelectOperation(op.id)}
                            className={`w-full text-left rounded-lg px-2.5 py-2 transition-colors hover:bg-surface-hover cursor-pointer flex items-start justify-between gap-2 ${
                              activeDrawerId === op.id ? "bg-accent-primary/10" : ""
                            }`}
                          >
                            <div className="min-w-0">
                              <div className="text-xs font-semibold text-text-primary truncate">
                                {formatOperationLabel(op)}
                              </div>
                              <div className="text-[11px] text-text-muted truncate">
                                {getOperationSubtitle(op)}
                              </div>
                            </div>
                            <span className="shrink-0 rounded-full bg-status-success-bg border border-status-success-border px-1.5 py-0.5 text-[10px] font-medium text-status-success">
                              Done
                            </span>
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}

          {hasSessionAccess && (
            <>
              {/* Theme Toggle (Dark / Light) */}
              <button
                type="button"
                onClick={toggleTheme}
                className="rounded-lg p-2 text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary cursor-pointer"
                aria-label="Toggle theme"
                title={theme === "dark" ? "Switch to light mode" : "Switch to dark mode"}
              >
                <Icon name={theme === "dark" ? "sun" : "moon"} size={18} />
              </button>

              {/* Logout / Set Password */}
              {isLocalZeroLogin ? (
                <button
                  type="button"
                  onClick={() => setShowCredentialsModal(true)}
                  className="rounded-lg border border-border-subtle bg-surface-elevated px-3 py-1.5 text-xs font-medium text-text-primary transition-colors hover:border-border-hover hover:bg-surface-hover cursor-pointer"
                >
                  Set Password
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => void handleLogout()}
                  disabled={loggingOut}
                  className="rounded-lg px-3 py-1.5 text-sm font-medium text-text-secondary transition-colors hover:bg-status-danger-bg hover:text-status-danger disabled:opacity-50 cursor-pointer"
                >
                  {loggingOut ? "Logging out..." : "Logout"}
                </button>
              )}
            </>
          )}
        </div>
      )}
      {showCredentialsModal && (
        <ConfigureCredentialsModal
          open={showCredentialsModal}
          onClose={() => setShowCredentialsModal(false)}
          reason="Configure an administrator username and password to secure this local instance."
        />
      )}
    </header>
  );
}

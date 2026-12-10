import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Navigate, Outlet, useLocation } from "react-router-dom";
import { createAuthenticatedApi } from "@/services/api";

function getDesktopBridge() {
  if (typeof window === "undefined") return null;
  if (
    window.onxDesktop?.isDesktop === true &&
    typeof window.onxDesktop.switchConnection === "function"
  ) {
    return window.onxDesktop;
  }
  return null;
}

function getTargetLabel(): string {
  if (typeof window === "undefined" || !window.location?.origin) {
    return "Target: unknown";
  }
  const origin = window.location.origin;
  try {
    const host = new URL(origin).hostname;
    if (host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]") {
      return `Target: Local Panel (${origin})`;
    }
  } catch {
    // Fall through to the raw origin label.
  }
  return `Target: ${origin}`;
}

function getErrorReason(error: unknown): string | null {
  if (!error) return null;
  if (error instanceof Error) {
    const status = (error as Error & { status?: unknown }).status;
    if (typeof status === "number" && status > 0) {
      return `HTTP ${status}: ${error.message}`;
    }
    return error.message || null;
  }
  if (typeof error === "string" && error.trim()) return error;
  return String(error);
}

export function SystemStatusGuard() {
  const location = useLocation();
  const queryClient = useQueryClient();
  const [switchingConnection, setSwitchingConnection] = useState(false);
  const [switchError, setSwitchError] = useState<string | null>(null);

  useEffect(() => {
    if (location.pathname !== "/setup" && queryClient.getQueryData<boolean>(["setupJustCompleted"])) {
      queryClient.removeQueries({ queryKey: ["setupJustCompleted"], exact: true });
    }
  }, [location.pathname, queryClient]);

  const { data: status, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["systemStatus"],
    queryFn: () => createAuthenticatedApi().getSetupStatus(),
    staleTime: 1000 * 30, // 30s cache
  });

  if (isLoading) {
    return (
      <div className="flex h-screen w-screen items-center justify-center bg-surface-page text-text-primary">
        <div className="flex flex-col items-center gap-3">
          <div aria-hidden="true" className="h-8 w-8 animate-spin rounded-full border-4 border-accent-primary border-t-transparent" />
          <p className="text-sm text-text-muted">Checking system status...</p>
        </div>
      </div>
    );
  }

  if (isError || !status) {
    const desktopBridge = getDesktopBridge();
    const targetLabel = getTargetLabel();
    const errorReason = getErrorReason(error);

    const handleSwitchConnection = async () => {
      if (!desktopBridge || switchingConnection) return;
      setSwitchingConnection(true);
      setSwitchError(null);
      try {
        await desktopBridge.switchConnection();
      } catch (err: unknown) {
        setSwitchError(
          err instanceof Error ? err.message : "Could not open the connection switcher.",
        );
      } finally {
        setSwitchingConnection(false);
      }
    };

    return (
      <div className="flex h-screen w-screen items-center justify-center bg-surface-page p-4">
        <div role="alert" className="max-w-md w-full rounded-xl border border-status-danger-border bg-surface-card p-6 shadow-sm text-center space-y-4">
          <h3 className="text-base font-semibold text-status-danger">System Status Error</h3>
          <p className="text-xs text-text-secondary">
            Unable to connect to the server or retrieve system initialization status. Please verify server connectivity.
          </p>
          <p className="text-xs text-text-secondary break-all">{targetLabel}</p>
          {errorReason ? (
            <p className="text-xs text-status-danger break-all">{errorReason}</p>
          ) : null}
          {switchError ? (
            <p className="text-xs text-status-danger">{switchError}</p>
          ) : null}
          <div className="flex flex-wrap items-center justify-center gap-2">
            <button
              type="button"
              onClick={() => refetch()}
              className="px-4 py-2 bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-medium rounded-lg transition-colors"
            >
              Retry Connection
            </button>
            {desktopBridge ? (
              <button
                type="button"
                onClick={() => void handleSwitchConnection()}
                disabled={switchingConnection}
                className="px-4 py-2 border border-border-subtle bg-surface-elevated hover:bg-surface-hover text-text-primary text-xs font-medium rounded-lg transition-colors disabled:opacity-50"
              >
                Switch Connection
              </button>
            ) : null}
          </div>
        </div>
      </div>
    );
  }

  const isSetupRoute = location.pathname === "/setup";
  const isLoginRoute = location.pathname === "/login";

  if (status.auth_mode === "local_zero_login") {
    if (isLoginRoute && status.require_local_capability) {
      return (
        <main className="min-h-screen flex items-center justify-center bg-surface-page p-4">
          <p role="status" className="text-text-primary">
            This Local panel requires a launcher capability. Open the Local panel from ONX Manager Desktop, or use the Local CLI.
          </p>
        </main>
      );
    }
    if (isSetupRoute || isLoginRoute) {
      return <Navigate to="/" replace />;
    }
    return <Outlet />;
  }

  if (!status.initialized) {
    if (!isSetupRoute) {
      return <Navigate to="/setup" replace />;
    }
  } else {
    if (isSetupRoute) {
      const justCompleted = Boolean(queryClient.getQueryData<boolean>(["setupJustCompleted"]));
      return <Navigate to={justCompleted ? "/login?setup=1" : "/login"} replace />;
    }
  }

  return <Outlet />;
}

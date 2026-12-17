import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import { useAuthStore } from "@/stores/authStore";
import { Icon } from "@/components/ui/Icon";
import { Button } from "@/components/ui/Button";
import { Banner } from "@/components/ui/Banner";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { EmptyState, Skeleton } from "@/components/ui/States";
import type { BrowserSession, SystemStatusResponse } from "@/types";

const BROWSER_SESSIONS_QUERY_KEY = ["auth", "sessions"] as const;
const SYSTEM_STATUS_QUERY_KEY = ["systemStatus"] as const;

export interface SessionSettingsTabProps {
  isLocalOwner: boolean;
  isLocalZeroLogin: boolean;
}

function formatSessionTimestamp(value: string | null | undefined): string {
  if (!value) return "Unknown";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "Unknown";
  return parsed.toLocaleString(undefined, { timeZoneName: "short" });
}

function getDeviceDisplayName(deviceLabel: string | null | undefined): string {
  const trimmed = deviceLabel?.trim();
  return trimmed && trimmed.length > 0 ? trimmed : "Unknown device";
}

function extractErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof Error && err.message.trim().length > 0) {
    return err.message.trim();
  }
  return fallback;
}

export function SessionSettingsTab({
  isLocalOwner,
  isLocalZeroLogin,
}: SessionSettingsTabProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const api = useMemo(() => createAuthenticatedApi(), []);

  const user = useAuthStore((s) => s.user);
  const revokeCurrentSession = useAuthStore((s) => s.revokeCurrentSession);

  const isBrowserSession = user?.auth_type === "cookie";

  const [sessionStatusMessage, setSessionStatusMessage] = useState<string | null>(null);
  const [sessionActionError, setSessionActionError] = useState<string | null>(null);
  const [confirmCurrentSession, setConfirmCurrentSession] = useState<BrowserSession | null>(null);
  const [pendingSessionId, setPendingSessionId] = useState<string | null>(null);

  const [localCapStatusMessage, setLocalCapStatusMessage] = useState<string | null>(null);
  const [localCapError, setLocalCapError] = useState<string | null>(null);

  const sessionsQuery = useQuery<BrowserSession[]>({
    queryKey: BROWSER_SESSIONS_QUERY_KEY,
    queryFn: () => api.listBrowserSessions(),
    enabled: isBrowserSession,
  });

  const systemStatusQuery = useQuery<SystemStatusResponse>({
    queryKey: SYSTEM_STATUS_QUERY_KEY,
    queryFn: () => api.getSetupStatus(),
    enabled: isLocalOwner && isLocalZeroLogin,
    staleTime: 1000 * 30,
  });

  const statusData = systemStatusQuery.data;
  const showLocalCapabilityPolicy = isLocalOwner && isLocalZeroLogin;

  const requireLocalCapability = Boolean(statusData?.require_local_capability);

  const revokeOtherRowMutation = useMutation({
    mutationFn: (sessionId: string) => api.revokeBrowserSession(sessionId),
    onMutate: (sessionId) => {
      setPendingSessionId(sessionId);
      setSessionActionError(null);
      setSessionStatusMessage(null);
    },
    onSuccess: async () => {
      setSessionStatusMessage("Browser session revoked.");
      await queryClient.invalidateQueries({ queryKey: BROWSER_SESSIONS_QUERY_KEY });
    },
    onError: (err) => {
      setSessionActionError(extractErrorMessage(err, "Failed to revoke browser session."));
    },
    onSettled: () => {
      setPendingSessionId(null);
    },
  });

  const revokeOtherSessionsMutation = useMutation({
    mutationFn: () => api.revokeOtherBrowserSessions(),
    onMutate: () => {
      setSessionActionError(null);
      setSessionStatusMessage(null);
    },
    onSuccess: async (result) => {
      const count = result?.revoked_count ?? 0;
      setSessionStatusMessage(
        count === 0
          ? "No other active browser sessions to revoke."
          : count === 1
            ? "Revoked 1 other browser session."
            : `Revoked ${count} other browser sessions.`,
      );
      await queryClient.invalidateQueries({ queryKey: BROWSER_SESSIONS_QUERY_KEY });
    },
    onError: (err) => {
      setSessionActionError(
        extractErrorMessage(err, "Failed to revoke other browser sessions."),
      );
    },
  });

  const revokeCurrentSessionMutation = useMutation({
    mutationFn: (sessionId: string) => revokeCurrentSession(sessionId),
    onMutate: (sessionId) => {
      setPendingSessionId(sessionId);
      setSessionActionError(null);
      setSessionStatusMessage(null);
    },
    onSuccess: () => {
      setConfirmCurrentSession(null);
      navigate("/login", { replace: true });
    },
    onError: (err) => {
      setConfirmCurrentSession(null);
      setSessionActionError(
        extractErrorMessage(err, "Failed to revoke the current browser session."),
      );
    },
    onSettled: () => {
      setPendingSessionId(null);
    },
  });

  const localCapabilityMutation = useMutation({
    mutationFn: (required: boolean) => api.setLocalCapabilityRequired(required),
    onMutate: () => {
      setLocalCapError(null);
      setLocalCapStatusMessage(null);
    },
    onSuccess: (result) => {
      const nextValue = Boolean(result.require_local_capability);
      setLocalCapStatusMessage(
        nextValue
          ? "Local capability requirement is now enabled."
          : "Local capability requirement is now disabled.",
      );
      queryClient.setQueryData<SystemStatusResponse | undefined>(
        SYSTEM_STATUS_QUERY_KEY,
        (prev) => (prev ? { ...prev, require_local_capability: nextValue } : prev),
      );
      void queryClient.invalidateQueries({ queryKey: SYSTEM_STATUS_QUERY_KEY });
    },
    onError: (err) => {
      setLocalCapError(
        extractErrorMessage(
          err,
          "Could not update the Local capability requirement.",
        ),
      );
    },
  });

  const sessions = useMemo(() => [...(sessionsQuery.data ?? [])].sort((a, b) => Number(b.current) - Number(a.current)), [sessionsQuery.data]);
  const otherSessionCount = sessions.filter((s) => !s.current).length;
  const isAnySessionActionPending =
    revokeOtherRowMutation.isPending ||
    revokeOtherSessionsMutation.isPending ||
    revokeCurrentSessionMutation.isPending;

  const handleConfirmCurrentRevoke = () => {
    if (!confirmCurrentSession || isAnySessionActionPending) return;
    revokeCurrentSessionMutation.mutate(confirmCurrentSession.session_id);
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h2 className="text-lg font-semibold text-text-primary">Sessions &amp; Devices</h2>
          <p className="text-sm text-text-muted mt-0.5">
            Review active browser sessions for your account and revoke access on devices you no longer use.
          </p>
        </div>

        {isBrowserSession && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            icon="logout"
            loading={revokeOtherSessionsMutation.isPending}
            disabled={
              isAnySessionActionPending ||
              sessionsQuery.isLoading ||
              otherSessionCount === 0
            }
            onClick={() => revokeOtherSessionsMutation.mutate()}
          >
            Revoke other sessions
          </Button>
        )}
      </div>

      {sessionStatusMessage && (
        <Banner
          variant="success"
          title="Session updated"
          description={sessionStatusMessage}
          onDismiss={() => setSessionStatusMessage(null)}
        />
      )}

      {sessionActionError && (
        <Banner
          variant="danger"
          title="Session action failed"
          description={sessionActionError}
          onDismiss={() => setSessionActionError(null)}
        />
      )}

      {!isBrowserSession ? (
        <section className="rounded-xl border border-border-subtle bg-surface-card p-5 shadow-2xs">
          <div className="flex items-start gap-3">
            <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-surface-muted text-text-muted border border-border-subtle">
              <Icon name="shield" size={18} />
            </div>
            <div className="min-w-0 space-y-1">
              <h3 className="text-sm font-semibold text-text-primary">
                Browser sessions not active
              </h3>
              <p className="text-sm text-text-muted">
                {isLocalZeroLogin
                  ? "This panel is currently using Local zero-login mode, which does not create browser login sessions."
                  : "Active browser session management is only available when signed in with a browser session."}
              </p>
            </div>
          </div>
        </section>
      ) : sessionsQuery.isLoading ? (
        <section
          aria-busy="true"
          aria-label="Loading active browser sessions"
          className="rounded-xl border border-border-subtle bg-surface-card p-5 space-y-4 shadow-2xs"
        >
          <p className="text-sm text-text-muted">Loading active sessions…</p>
          <div className="space-y-3">
            <Skeleton className="h-16 w-full rounded-lg" />
            <Skeleton className="h-16 w-full rounded-lg" />
          </div>
        </section>
      ) : sessionsQuery.isError ? (
        <section
          role="alert"
          className="flex flex-col items-center justify-center rounded-2xl border border-status-danger-border bg-status-danger-bg/50 p-8 text-center"
        >
          <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-xl bg-status-danger-bg text-status-danger border border-status-danger-border">
            <Icon name="alert" size={24} />
          </div>
          <h3 className="text-base font-semibold text-text-primary">
            Unable to load browser sessions
          </h3>
          <p className="mt-1 max-w-md text-sm text-text-muted">
            {extractErrorMessage(
              sessionsQuery.error,
              "An unexpected error occurred while loading your active sessions.",
            )}
          </p>
          <div className="mt-5">
            <Button
              type="button"
              variant="secondary"
              size="sm"
              icon="restart"
              onClick={() => void sessionsQuery.refetch()}
            >
              Retry
            </Button>
          </div>
        </section>
      ) : sessions.length === 0 ? (
        <EmptyState
          icon="shield"
          title="No active browser sessions"
          description="There are no active browser sessions recorded for your account right now."
        />
      ) : (
        <section
          aria-label="Active browser sessions"
          className="rounded-xl border border-border-subtle bg-surface-card divide-y divide-border-subtle shadow-2xs overflow-hidden"
        >
          {sessions.map((session) => {
            const deviceName = getDeviceDisplayName(session.device_label);
            const isRowPending = pendingSessionId === session.session_id;
            return (
              <div
                key={session.session_id}
                className="flex flex-col gap-3 p-4 sm:flex-row sm:items-center sm:justify-between"
              >
                <div className="min-w-0 space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-text-primary truncate">
                      {deviceName}
                    </span>
                    {session.current && (
                      <span className="inline-flex items-center rounded-full border border-accent-primary/30 bg-accent-primary/12 px-2 py-0.5 text-[11px] font-semibold text-text-accent">
                        This device
                      </span>
                    )}
                    <span className="inline-flex items-center rounded-full border border-border-subtle bg-surface-muted px-2 py-0.5 text-[11px] font-medium text-text-secondary">
                      {session.remember_me ? "Remembered" : "Standard session"}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-text-muted">
                    <span>Last active: {formatSessionTimestamp(session.last_activity_at)}</span>
                      <details>
                        <summary className="cursor-pointer text-text-accent">Expiration details</summary>
                        <p>Idle expires: {formatSessionTimestamp(session.idle_expires_at)}</p>
                        <p>Absolute expiration: {formatSessionTimestamp(session.absolute_expires_at)}</p>
                      </details>
                  </div>
                </div>

                <div className="shrink-0">
                  <Button
                    type="button"
                    variant={session.current ? "danger" : "outline"}
                    size="sm"
                    loading={isRowPending}
                    disabled={isAnySessionActionPending}
                    aria-label={
                      session.current
                        ? `Revoke current session on ${deviceName}`
                        : `Revoke session on ${deviceName}`
                    }
                    onClick={() => {
                      if (session.current) {
                        setConfirmCurrentSession(session);
                      } else {
                        revokeOtherRowMutation.mutate(session.session_id);
                      }
                    }}
                  >
                    {session.current ? "Sign out" : "Revoke"}
                  </Button>
                </div>
              </div>
            );
          })}
        </section>
      )}

      {showLocalCapabilityPolicy && (
        <section
          aria-labelledby="local-capability-heading"
          className="rounded-xl border border-border-subtle bg-surface-card p-5 space-y-4 shadow-2xs"
        >
          <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
            <div className="min-w-0 space-y-1">
              <div className="flex flex-wrap items-center gap-2">
                <h3
                  id="local-capability-heading"
                  className="text-sm font-semibold text-text-primary"
                >
                  Require Local capability
                </h3>
                <span
                  className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                    requireLocalCapability
                      ? "border-status-success-border bg-status-success-bg text-status-success"
                      : "border-border-subtle bg-surface-muted text-text-secondary"
                  }`}
                >
                  {systemStatusQuery.isLoading
                    ? "Checking…"
                    : requireLocalCapability
                      ? "Enabled"
                      : "Disabled"}
                </span>
              </div>
              <p className="text-sm text-text-muted">
                Require a verified local capability grant for Local zero-login requests. The
                Desktop app and local CLI/launcher attach this grant automatically.
              </p>
              <p className="text-xs text-text-muted">
                Ordinary browsers cannot supply this grant directly. If an update is rejected from
                a browser tab, open the panel in the Desktop app or retry using the local CLI or
                launcher.
              </p>
            </div>

            <div className="shrink-0 pt-0.5">
              <button
                type="button"
                role="switch"
                aria-checked={requireLocalCapability}
                aria-label="Require Local capability"
                disabled={!statusData || systemStatusQuery.isError || localCapabilityMutation.isPending}
                onClick={() => localCapabilityMutation.mutate(!requireLocalCapability)}
                className={`relative inline-flex h-6 w-11 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus disabled:pointer-events-none disabled:opacity-50 ${
                  requireLocalCapability ? "bg-accent-primary" : "bg-border-default"
                }`}
              >
                <span
                  aria-hidden="true"
                  className={`pointer-events-none inline-block h-5 w-5 rounded-full bg-accent-contrast-text shadow-xs transition-transform ${
                    requireLocalCapability ? "translate-x-5" : "translate-x-0"
                  }`}
                />
              </button>
            </div>
          </div>

          {localCapStatusMessage && (
            <Banner
              variant="success"
              title="Local policy updated"
              description={localCapStatusMessage}
              onDismiss={() => setLocalCapStatusMessage(null)}
            />
          )}

          {localCapError && (
            <Banner
              variant="danger"
              title="Unable to update Local capability policy"
              description={`${localCapError} Open the panel in the Desktop app or retry via the local CLI/launcher to apply this change.`}
              onDismiss={() => setLocalCapError(null)}
            />
          )}
        </section>
      )}

      <ConfirmDialog
        open={confirmCurrentSession !== null}
        title="Sign out this device?"
        description="Revoking your current browser session will sign you out on this device and return you to the sign-in screen."
        confirmLabel="Sign out"
        cancelLabel="Cancel"
        variant="danger"
        isPending={revokeCurrentSessionMutation.isPending}
        onConfirm={handleConfirmCurrentRevoke}
        onCancel={() => {
          if (!revokeCurrentSessionMutation.isPending) {
            setConfirmCurrentSession(null);
          }
        }}
      />
    </div>
  );
}

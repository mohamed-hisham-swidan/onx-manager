import { useState, useMemo, useEffect, useRef, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { useAuthStore } from "@/stores/authStore";
import { createApiClient } from "@/services/api";
import { AuthPasswordInput, AuthShell } from "@/components/auth/AuthShell";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import type { SystemStatusResponse } from "@/types";

export function SetupPage() {
  const api = useMemo(() => createApiClient(window.location.origin), []);
  const queryClient = useQueryClient();
  const clearLocalSession = useAuthStore((s) => s.clearLocalSession);
  const navigate = useNavigate();
  const { isLocal, bootstrapTokenRequired } = useDeploymentProfile();
  const hasManuallySelectedAccessMode = useRef(false);

  const [bootstrapToken, setBootstrapToken] = useState("");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [accessMode, setAccessMode] = useState<"LOCAL" | "GLOBAL">(() =>
    isLocal ? "LOCAL" : "GLOBAL",
  );
  const [showAccessOptions, setShowAccessOptions] = useState(false);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [alreadyInitialized, setAlreadyInitialized] = useState(false);

  useEffect(() => {
    if (!hasManuallySelectedAccessMode.current) {
      setAccessMode(isLocal ? "LOCAL" : "GLOBAL");
    }
  }, [isLocal]);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError("");

    if (bootstrapTokenRequired && !bootstrapToken.trim()) {
      setError("One-time setup token is required.");
      return;
    }

    if (!username.trim() || !password) {
      setError("Username and password are required.");
      return;
    }

    if (password.length < 8) {
      setError("Password must be at least 8 characters long.");
      return;
    }

    if (password !== confirmPassword) {
      setError("Passwords do not match.");
      return;
    }

    setLoading(true);
    try {
      const trimmedToken = bootstrapToken.trim();
      await api.bootstrapInstance({
        username: username.trim(),
        display_name: username.trim(),
        password,
        access_mode: accessMode,
        ...(bootstrapTokenRequired && trimmedToken ? { bootstrap_token: trimmedToken } : {}),
      });

      const previous = queryClient.getQueryData<SystemStatusResponse>(["systemStatus"]);
      await queryClient.cancelQueries({ queryKey: ["systemStatus"] });
      clearLocalSession();
      queryClient.setQueryData(["setupJustCompleted"], true);
      if (previous) {
        queryClient.setQueryData<SystemStatusResponse>(["systemStatus"], {
          ...previous,
          initialized: true,
          user_count: 1,
          access_mode: accessMode,
          password_configured: true,
          auth_mode: "jwt",
          bootstrap_token_required: false,
        });
      }
      navigate("/login?setup=1", { replace: true });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Bootstrap failed";
      setError(msg);

      if (msg.toLowerCase().includes("already initialized")) {
        setAlreadyInitialized(true);
        await queryClient.invalidateQueries({ queryKey: ["systemStatus"] });
      }
    } finally {
      setLoading(false);
    }
  };

  const handleGoToLogin = () => {
    queryClient.invalidateQueries({ queryKey: ["systemStatus"] });
    navigate("/login");
  };

  return (
    <AuthShell
      subtitle={
        isLocal
          ? "Local Desktop Setup — create your owner account to get started"
          : "First-time Instance Setup"
      }
    >
      <form
        onSubmit={handleSubmit}
        className="bg-surface-card rounded-xl shadow-xs border border-border-subtle p-6 sm:p-8 space-y-5"
      >
        <div className="border-b border-border-subtle pb-3">
          <h1 className="text-xl font-bold tracking-tight text-text-primary">
            Create Owner Account
          </h1>
          <p className="text-xs text-text-muted mt-1">
            This account will have full Owner privileges over this instance.
          </p>
        </div>

        {error && (
          <div role="alert" className="px-3 py-2 text-sm text-status-danger bg-status-danger-bg border border-status-danger-border rounded-lg space-y-2">
            <p>{error}</p>
            {alreadyInitialized && (
              <button
                type="button"
                onClick={handleGoToLogin}
                className="px-3 py-1.5 bg-status-danger-solid hover:bg-status-danger-solid-hover text-white text-xs font-medium rounded-lg transition-colors cursor-pointer"
              >
                Go to Login Page
              </button>
            )}
          </div>
        )}

        {bootstrapTokenRequired && (
          <div>
            <label htmlFor="bootstrapToken" className="block text-sm font-medium text-text-secondary mb-1.5">
              One-Time Setup Token
            </label>
            <input
              id="bootstrapToken"
              type="text"
              value={bootstrapToken}
              onChange={(e) => setBootstrapToken(e.target.value)}
              className="h-11 w-full px-3.5 rounded-lg border border-border-default bg-surface-page text-text-primary text-sm font-mono focus:outline-none focus:ring-2 focus:ring-border-focus"
              placeholder="Paste one-time setup token"
              autoComplete="off"
              spellCheck={false}
              required
            />
            <p className="text-xs text-text-muted mt-1">
              Find this token in your server logs (onx logs or docker compose logs backend).
            </p>
          </div>
        )}

        <div>
          <label htmlFor="username" className="block text-sm font-medium text-text-secondary mb-1.5">
            Username
          </label>
          <input
            id="username"
            type="text"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            className="h-11 w-full px-3.5 rounded-lg border border-border-default bg-surface-page text-text-primary text-sm focus:outline-none focus:ring-2 focus:ring-border-focus"
            placeholder="admin"
            autoComplete="username"
            required
          />
        </div>

        <AuthPasswordInput
          id="password"
          label="Password"
          value={password}
          onChange={setPassword}
          placeholder="At least 8 characters"
          autoComplete="new-password"
          required
          showPassword={showPassword}
          onToggleShowPassword={() => setShowPassword((v) => !v)}
        />

        <div>
          <label htmlFor="confirmPassword" className="block text-sm font-medium text-text-secondary mb-1.5">
            Confirm Password
          </label>
          <input
            id="confirmPassword"
            type={showPassword ? "text" : "password"}
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
            className="h-11 w-full px-3.5 rounded-lg border border-border-default bg-surface-page text-text-primary text-sm focus:outline-none focus:ring-2 focus:ring-border-focus"
            placeholder="Re-enter password"
            autoComplete="new-password"
            required
          />
        </div>

        <div className="space-y-2.5 pt-2 border-t border-border-subtle">
          {isLocal ? (
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs text-text-muted">
                Access Mode: <strong className="text-text-primary">{accessMode}</strong>
                {accessMode === "LOCAL" ? " (default for personal desktop)" : " (invite-only)"}
              </span>
              <button
                type="button"
                aria-expanded={showAccessOptions}
                aria-controls="setup-access-options"
                onClick={() => setShowAccessOptions((v) => !v)}
                className="text-xs font-medium text-text-accent hover:underline cursor-pointer shrink-0"
              >
                {showAccessOptions ? "Hide options" : "Network access options"}
              </button>
            </div>
          ) : (
            <span id="setup-access-mode-label" className="block text-sm font-medium text-text-secondary">
              Access Mode
            </span>
          )}
          {(!isLocal || showAccessOptions) && (
            <div
              id="setup-access-options"
              role="radiogroup"
              aria-label="Access Mode"
              className="grid grid-cols-1 gap-2.5"
            >
              <label
                className={`flex items-start p-3 rounded-lg border cursor-pointer transition-colors ${
                  accessMode === "LOCAL"
                    ? "border-accent-primary bg-accent-primary/10"
                    : "border-border-default hover:border-border-strong"
                }`}
              >
                <input
                  type="radio"
                  name="accessMode"
                  value="LOCAL"
                  checked={accessMode === "LOCAL"}
                  onChange={() => {
                    hasManuallySelectedAccessMode.current = true;
                    setAccessMode("LOCAL");
                  }}
                  className="mt-0.5 text-accent-primary focus:ring-border-focus"
                />
                <div className="ml-3">
                  <span className="block text-sm font-medium text-text-primary">
                    Local Mode
                  </span>
                  <span className="block text-xs text-text-muted mt-0.5">
                    Open registration. Anyone on the local network can register and receives Viewer access by default.
                  </span>
                </div>
              </label>

              <label
                className={`flex items-start p-3 rounded-lg border cursor-pointer transition-colors ${
                  accessMode === "GLOBAL"
                    ? "border-accent-primary bg-accent-primary/10"
                    : "border-border-default hover:border-border-strong"
                }`}
              >
                <input
                  type="radio"
                  name="accessMode"
                  value="GLOBAL"
                  checked={accessMode === "GLOBAL"}
                  onChange={() => {
                    hasManuallySelectedAccessMode.current = true;
                    setAccessMode("GLOBAL");
                  }}
                  className="mt-0.5 text-accent-primary focus:ring-border-focus"
                />
                <div className="ml-3">
                  <span className="block text-sm font-medium text-text-primary">
                    Global Mode
                  </span>
                  <span className="block text-xs text-text-muted mt-0.5">
                    Invite-only. Registration is restricted to users with a valid invitation token link.
                  </span>
                </div>
              </label>
            </div>
          )}
        </div>

        <button
          type="submit"
          disabled={loading}
          className="h-11 w-full px-4 rounded-lg bg-accent-primary hover:bg-accent-hover active:bg-accent-active text-accent-contrast-text text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
        >
          {loading ? "Initializing System..." : "Complete Setup & Create Owner"}
        </button>
      </form>
    </AuthShell>
  );
}

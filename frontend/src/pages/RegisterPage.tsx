import { useState, useMemo, type FormEvent } from "react";
import { Navigate, useNavigate, useSearchParams, Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { createApiClient } from "@/services/api";
import { AuthPasswordInput, AuthShell } from "@/components/auth/AuthShell";

function extractInviteToken(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";

  const hashIndex = trimmed.indexOf("#");
  if (hashIndex !== -1) {
    const hashParams = new URLSearchParams(trimmed.slice(hashIndex + 1));
    const hashToken = hashParams.get("token")?.trim();
    if (hashToken) return hashToken;
  }

  const queryMatch = trimmed.match(/[?&]token=([^&#]+)/i);
  if (queryMatch?.[1]) {
    try {
      return decodeURIComponent(queryMatch[1]).trim();
    } catch {
      return queryMatch[1].trim();
    }
  }

  return trimmed;
}

export function RegisterPage() {
  const api = useMemo(() => createApiClient(window.location.origin), []);
  const [searchParams] = useSearchParams();
  const tokenFromUrl = searchParams.get("token") || "";
  const initialToken = extractInviteToken(tokenFromUrl);

  const navigate = useNavigate();

  const { data: systemStatus, isLoading: statusLoading } = useQuery({
    queryKey: ["systemStatus"],
    queryFn: () => api.getSetupStatus(),
  });

  const [inviteToken, setInviteToken] = useState(initialToken);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [passwordConfirm, setPasswordConfirm] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  const [activeVerifyToken, setActiveVerifyToken] = useState(initialToken);

  const verifyQuery = useQuery({
    queryKey: ["invite", "verify", activeVerifyToken],
    queryFn: () => api.verifyInvite(activeVerifyToken.trim()),
    enabled: !!activeVerifyToken.trim(),
    retry: false,
  });

  const verification = verifyQuery.data;
  const tokenVerified = verification?.valid === true;
  const verifyingToken = verifyQuery.isFetching;

  const requestError = verifyQuery.error instanceof Error ? verifyQuery.error.message : "";
  const verificationError = verification && !verification.valid ? "Invalid or expired invitation token." : "";
  const verifyError = requestError || verificationError;
  const displayError = error || verifyError;

  const verifiedEmail = verification?.valid ? verification.email ?? "" : "";
  const isGlobalMode = systemStatus?.access_mode === "GLOBAL";
  const isInviteOnlyLocked = isGlobalMode && !tokenVerified;

  const handleClickVerify = () => {
    setError("");
    const tok = extractInviteToken(inviteToken);
    if (!tok) return;
    setInviteToken(tok);
    if (tok === activeVerifyToken) {
      void verifyQuery.refetch();
    } else {
      setActiveVerifyToken(tok);
    }
  };

  const handleChangeToken = () => {
    setActiveVerifyToken("");
    setInviteToken("");
    setError("");
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (isInviteOnlyLocked) {
      handleClickVerify();
      return;
    }
    setError("");

    const trimmedUsername = username.trim();
    if (!trimmedUsername || !password) {
      setError("Username and password are required");
      return;
    }
    if (password.length < 8) {
      setError("Password must be at least 8 characters");
      return;
    }
    if (password !== passwordConfirm) {
      setError("Passwords do not match");
      return;
    }

    setLoading(true);
    try {
      const verifiedTok = activeVerifyToken || extractInviteToken(inviteToken);
      if (tokenVerified && verifiedTok) {
        await api.acceptInvite({
          token: verifiedTok,
          username: trimmedUsername,
          display_name: trimmedUsername,
          password,
          ...(verifiedEmail ? { email: verifiedEmail } : {}),
        });
        navigate("/login?registered=1", { replace: true });
      } else {
        await api.createUser({
          username: trimmedUsername,
          display_name: trimmedUsername,
          password,
        });
        navigate("/login?registered=1", { replace: true });
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Registration failed";
      setError(msg);
    } finally {
      setLoading(false);
    }
  };

  if (statusLoading) {
    return (
      <AuthShell>
        <div className="bg-surface-card rounded-xl shadow-xs border border-border-subtle p-8 flex flex-col items-center gap-3">
          <div className="h-7 w-7 animate-spin rounded-full border-3 border-accent-primary border-t-transparent" />
          <p className="text-sm text-text-muted">Loading registration status...</p>
        </div>
      </AuthShell>
    );
  }

  if (systemStatus?.deployment_profile === "local" && !systemStatus.initialized) {
    return <Navigate to="/setup" replace />;
  }

  return (
    <AuthShell>
      <form
        onSubmit={handleSubmit}
        className="bg-surface-card rounded-xl shadow-xs border border-border-subtle p-6 sm:p-8 space-y-5"
      >
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-text-primary">
            {tokenVerified ? "Accept Invitation" : "Create account"}
          </h1>
          <p className="text-sm text-text-muted mt-1">
            {tokenVerified
              ? "Complete your profile to accept your invitation."
              : "Create an account to access this instance."}
          </p>
        </div>

        {displayError && (
          <div role="alert" className="px-3 py-2 text-sm text-status-danger bg-status-danger-bg border border-status-danger-border rounded-lg">
            {displayError}
          </div>
        )}

        {isInviteOnlyLocked && (
          <div className="space-y-3">
            <div className="p-3 text-xs text-status-warning bg-status-warning-bg rounded-lg border border-status-warning-border">
              This instance uses invitation-only registration. Please enter your invitation token below.
            </div>

            <div>
              <label htmlFor="inviteToken" className="block text-sm font-medium text-text-secondary mb-1.5">
                Invitation Token
              </label>
              <div className="flex gap-2">
                <input
                  id="inviteToken"
                  type="text"
                  value={inviteToken}
                  onChange={(e) => {
                    setInviteToken(e.target.value);
                    setError("");
                    if (activeVerifyToken) {
                      setActiveVerifyToken("");
                    }
                  }}
                  className="h-11 w-full px-3.5 rounded-lg border border-border-default bg-surface-page text-text-primary text-sm focus:outline-none focus:ring-2 focus:ring-border-focus"
                  placeholder="Enter token"
                />
                <button
                  type="button"
                  onClick={handleClickVerify}
                  disabled={verifyingToken || !inviteToken.trim()}
                  className="h-11 px-4 rounded-lg bg-surface-elevated hover:bg-surface-hover text-text-primary text-xs font-medium border border-border-default disabled:opacity-50 transition-colors cursor-pointer shrink-0"
                >
                  {verifyingToken ? "Verifying..." : "Verify"}
                </button>
              </div>
            </div>
          </div>
        )}

        {(!isInviteOnlyLocked || tokenVerified) && (
          <>
            {tokenVerified && (
              <div className="px-3 py-2 text-xs text-status-success bg-status-success-bg rounded-lg border border-status-success-border space-y-1">
                <div className="flex items-center justify-between">
                  <span className="font-medium">Invitation verified!</span>
                  <button
                    type="button"
                    onClick={handleChangeToken}
                    className="text-xs text-text-muted hover:text-text-primary hover:underline cursor-pointer"
                  >
                    Change
                  </button>
                </div>
                {verifiedEmail && (
                  <p>
                    Restricted to: <strong>{verifiedEmail}</strong>
                  </p>
                )}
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
                placeholder="username"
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
            />

            <AuthPasswordInput
              id="passwordConfirm"
              label="Confirm password"
              value={passwordConfirm}
              onChange={setPasswordConfirm}
              placeholder="Repeat password"
              autoComplete="new-password"
              required
            />

            <button
              type="submit"
              disabled={loading}
              className="h-11 w-full px-4 rounded-lg bg-accent-primary hover:bg-accent-hover active:bg-accent-active text-accent-contrast-text text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
            >
              {loading ? "Creating account..." : tokenVerified ? "Accept & Complete Account" : "Create account"}
            </button>
          </>
        )}

        <p className="text-sm text-center text-text-muted pt-1">
          Already have an account?{" "}
          <Link to="/login" className="text-text-accent hover:underline font-medium">
            Sign in
          </Link>
        </p>
      </form>
    </AuthShell>
  );
}

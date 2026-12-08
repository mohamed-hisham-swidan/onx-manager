import { useState, useMemo, type FormEvent } from "react";
import { useLocation, useNavigate, Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { createApiClient } from "@/services/api";
import { AuthPasswordInput, AuthShell } from "@/components/auth/AuthShell";
import { Icon } from "@/components/ui/Icon";
import { parseServerDate } from "@/server_manager/utils/format";

export function InvitePage() {
  const location = useLocation();
  const token = useMemo(() => {
    const rawHash = location.hash.startsWith("#") ? location.hash.slice(1) : location.hash;
    return new URLSearchParams(rawHash).get("token")?.trim() ?? "";
  }, [location.hash]);
  const navigate = useNavigate();
  const api = useMemo(() => createApiClient(window.location.origin), []);

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [passwordConfirm, setPasswordConfirm] = useState("");
  const [submitError, setSubmitError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const { data: inviteStatus, isFetching, isError, refetch } = useQuery({
    queryKey: ["verifyInvite", token],
    queryFn: () => api.verifyInvite(token),
    enabled: Boolean(token),
    retry: false,
  });

  const boundEmail = inviteStatus?.valid && inviteStatus.email ? inviteStatus.email : "";

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setSubmitError("");

    const trimmedUsername = username.trim();
    if (!trimmedUsername || !password) {
      setSubmitError("Username and password are required.");
      return;
    }

    if (password.length < 8) {
      setSubmitError("Password must be at least 8 characters long.");
      return;
    }

    if (password !== passwordConfirm) {
      setSubmitError("Passwords do not match.");
      return;
    }

    setSubmitting(true);
    try {
      await api.acceptInvite({
        token,
        username: trimmedUsername,
        display_name: trimmedUsername,
        password,
        ...(boundEmail ? { email: boundEmail } : {}),
      });

      navigate("/login?registered=1", { replace: true });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to redeem invitation";
      setSubmitError(msg);
    } finally {
      setSubmitting(false);
    }
  };

  if (isFetching && !inviteStatus?.valid) {
    return (
      <AuthShell>
        <div className="bg-surface-card rounded-xl shadow-xs border border-border-subtle p-8 flex flex-col items-center gap-3">
          <div className="h-8 w-8 animate-spin rounded-full border-3 border-accent-primary border-t-transparent" />
          <p className="text-sm text-text-muted">Verifying invitation link...</p>
        </div>
      </AuthShell>
    );
  }

  if (isError || !inviteStatus || !inviteStatus.valid) {
    return (
      <AuthShell>
        <div className="bg-surface-card rounded-xl shadow-xs border border-border-subtle p-6 sm:p-8 text-center space-y-4">
          <div className="w-12 h-12 rounded-full bg-status-danger-bg text-status-danger flex items-center justify-center mx-auto">
            <Icon name="x" size={20} />
          </div>
          <h1 className="text-xl font-bold tracking-tight text-text-primary">
            {isError ? "Unable to Verify Invitation" : "Invalid or Expired Invitation"}
          </h1>
          <p role="alert" className="text-xs text-text-muted leading-relaxed">
            {isError
              ? "The server could not verify this invitation. Try again."
              : "This invitation link is invalid, expired, revoked, or has already reached its maximum usage count."}
          </p>
          <div className="pt-2 flex justify-center gap-3">
            {isError && (
              <button
                type="button"
                onClick={() => void refetch()}
                className="px-4 py-2 rounded-lg border border-border-default text-xs font-medium text-text-primary hover:bg-surface-hover transition-colors cursor-pointer"
              >
                Retry
              </button>
            )}
            <Link
              to="/login"
              className="px-4 py-2 bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-medium rounded-lg transition-colors"
            >
              Go to Sign In
            </Link>
          </div>
        </div>
      </AuthShell>
    );
  }

  return (
    <AuthShell subtitle="Redeem Invitation">
      <form
        onSubmit={handleSubmit}
        className="bg-surface-card rounded-xl shadow-xs border border-border-subtle p-6 sm:p-8 space-y-5"
      >
        <div className="border-b border-border-subtle pb-3">
          <h1 className="text-xl font-bold tracking-tight text-text-primary">
            Create Your Account
          </h1>
          <p className="text-xs text-text-muted mt-1">
            Complete your profile to accept the invitation and join this instance.
          </p>
        </div>

        {submitError && (
          <div role="alert" className="px-3 py-2 text-sm text-status-danger bg-status-danger-bg border border-status-danger-border rounded-lg">
            {submitError}
          </div>
        )}

        <div className="px-3 py-2 text-xs text-status-success bg-status-success-bg rounded-lg border border-status-success-border space-y-0.5">
          <p className="font-semibold">Invitation Verified!</p>
          {inviteStatus.email && (
            <p>Restricted to: <strong>{inviteStatus.email}</strong></p>
          )}
          {inviteStatus.expires_at && (
            <p>Expires: {parseServerDate(inviteStatus.expires_at)?.toLocaleString() ?? "—"}</p>
          )}
        </div>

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
          label="Confirm Password"
          value={passwordConfirm}
          onChange={setPasswordConfirm}
          placeholder="Repeat password"
          autoComplete="new-password"
          required
        />

        <button
          type="submit"
          disabled={submitting}
          className="h-11 w-full px-4 rounded-lg bg-accent-primary hover:bg-accent-hover active:bg-accent-active text-accent-contrast-text text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
        >
          {submitting ? "Accepting Invitation..." : "Accept Invitation & Create Account"}
        </button>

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

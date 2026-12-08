import { useEffect, useState, type FormEvent } from "react";
import { useNavigate, useLocation, Link } from "react-router-dom";
import { useAuthStore } from "@/stores/authStore";
import { AuthPasswordInput, AuthShell } from "@/components/auth/AuthShell";

function safeRedirect(from: unknown): string {
  if (typeof from !== "string" || !from.startsWith("/") || from.startsWith("//")) return "/";
  try {
    const target = new URL(from, window.location.origin);
    const path = decodeURIComponent(target.pathname).toLowerCase().replace(/\/+$/, "");
    if (
      target.origin !== window.location.origin ||
      /^\/(?:login|register|setup|invite)(?:\/|$)/.test(path)
    ) return "/";
    return `${target.pathname}${target.search}${target.hash}`;
  } catch {
    return "/";
  }
}

export function LoginPage() {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [rememberMe, setRememberMe] = useState(false);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const login = useAuthStore((s) => s.login);
  const navigate = useNavigate();
  const location = useLocation();
  const redirectTarget = safeRedirect((location.state as { from?: unknown } | null)?.from);
  const [confirmation] = useState(() => {
    const params = new URLSearchParams(location.search);
    if (params.get("setup") === "1") return "Setup complete. Sign in with your Owner account.";
    if (params.get("registered") === "1") return "Account created. Sign in to continue.";
    return "";
  });

  useEffect(() => {
    const params = new URLSearchParams(location.search);
    if (params.get("setup") !== "1" && params.get("registered") !== "1") return;
    params.delete("setup");
    params.delete("registered");
    const search = params.toString();
    navigate(
      { pathname: location.pathname, search: search ? `?${search}` : "", hash: location.hash },
      { replace: true, state: location.state },
    );
  }, [location.hash, location.pathname, location.search, location.state, navigate]);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError("");

    if (!username.trim() || !password) {
      setError("Username and password are required");
      return;
    }

    setLoading(true);
    try {
      await login({ username: username.trim(), password, remember_me: rememberMe });
      navigate(redirectTarget, { replace: true });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Login failed";
      setError(msg);
    } finally {
      setLoading(false);
    }
  };

  return (
    <AuthShell>
      <form
        onSubmit={handleSubmit}
        className="bg-surface-card rounded-xl shadow-xs border border-border-subtle p-6 sm:p-8 space-y-5"
      >
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-text-primary">Sign in</h1>
          <p className="text-sm text-text-muted mt-1">Sign in to manage your Minecraft servers.</p>
        </div>

        {confirmation && (
          <p role="status" className="rounded-lg border border-status-success-border bg-status-success-bg px-3 py-2 text-sm text-status-success">
            {confirmation}
          </p>
        )}

        {error && (
          <div role="alert" className="px-3 py-2 text-sm text-status-danger bg-status-danger-bg border border-status-danger-border rounded-lg">
            {error}
          </div>
        )}

        <div>
          <label htmlFor="username" className="block text-sm font-medium text-text-secondary mb-1.5">
            Username
          </label>
          <input
            id="username"
            name="username"
            type="text"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            className="h-11 w-full px-3.5 rounded-lg border border-border-default bg-surface-page text-text-primary text-sm transition-colors focus:outline-none focus:ring-2 focus:ring-border-focus"
            placeholder="admin"
            autoComplete="username"
          />
        </div>

        <AuthPasswordInput
          id="password"
          name="password"
          label="Password"
          value={password}
          onChange={setPassword}
          autoComplete="current-password"
        />

        <div className="flex items-center">
          <label
            htmlFor="remember-me"
            className="inline-flex items-center gap-2.5 text-sm text-text-secondary cursor-pointer select-none"
          >
            <input
              id="remember-me"
              type="checkbox"
              name="remember-me"
              checked={rememberMe}
              onChange={(e) => setRememberMe(e.target.checked)}
              className="onx-checkbox shrink-0"
            />
            <span>Remember this device</span>
          </label>
        </div>

        <button
          type="submit"
          disabled={loading}
          className="h-11 w-full px-4 rounded-lg bg-accent-primary hover:bg-accent-hover active:bg-accent-active text-accent-contrast-text text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center justify-center cursor-pointer"
        >
          {loading ? "Signing in..." : "Sign in"}
        </button>

        <p className="text-sm text-center text-text-muted">
          Don't have an account?{" "}
          <Link to="/register" className="text-text-accent hover:underline font-medium">
            Create one
          </Link>
        </p>
      </form>
    </AuthShell>
  );
}

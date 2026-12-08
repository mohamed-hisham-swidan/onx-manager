import { useEffect, useState, type FormEvent } from "react";
import { useNavigate, useLocation, Link } from "react-router-dom";
import { useAuthStore } from "@/stores/authStore";
import { BrandLogo } from "@/components/brand/BrandLogo";
import { VoxelBanner } from "@/components/brand/VoxelBanner";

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
  const [showPassword, setShowPassword] = useState(false);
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
    <div
      className="min-h-screen flex items-center justify-center bg-surface-page px-4 relative overflow-hidden"
      style={{
        background:
          "radial-gradient(ellipse at 50% 20%, color-mix(in srgb, var(--accent-primary) 8%, transparent) 0%, transparent 70%), var(--surface-page)",
      }}
    >
      <div className="w-full max-w-md">
        <div className="flex flex-col items-center mb-6">
          <VoxelBanner variant="auth" className="mb-2" />
          <h1 className="text-center">
            <BrandLogo variant="full" size="md" />
          </h1>
        </div>

        <form
          onSubmit={handleSubmit}
          className="bg-surface-card rounded-xl shadow-xs border border-border-default p-8 space-y-5"
        >
          <div>
            <h2 className="text-2xl font-bold tracking-tight text-text-primary">Sign in</h2>
            <p className="text-sm text-text-muted mt-1">Sign in to manage your Minecraft servers.</p>
          </div>

          {confirmation && (
            <p role="status" className="rounded-lg border border-status-success-border bg-status-success-bg px-3 py-2 text-sm text-status-success">
              {confirmation}
            </p>
          )}

          {error && (
            <div role="alert" className="px-3 py-2 text-sm text-status-danger bg-status-danger/10 border border-status-danger/20 rounded-lg">
              {error}
            </div>
          )}

          <div>
            <label htmlFor="username" className="block text-sm font-medium text-text-secondary mb-1">
              Username
            </label>
            <input
              id="username"
              name="username"
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              className="h-11 w-full px-3.5 rounded-lg border border-border-default bg-surface-page text-text-primary text-sm focus:outline-none focus:ring-2 focus:ring-accent-primary"
              placeholder="admin"
              autoComplete="username"
            />
          </div>

          <div>
            <label htmlFor="password" className="block text-sm font-medium text-text-secondary mb-1">
              Password
            </label>
            <div className="relative">
              <input
                id="password"
                name="password"
                type={showPassword ? "text" : "password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="h-11 w-full px-3.5 pr-10 rounded-lg border border-border-default bg-surface-page text-text-primary text-sm focus:outline-none focus:ring-2 focus:ring-accent-primary"
                placeholder="••••••••"
                autoComplete="current-password"
              />
              <button
                type="button"
                onClick={() => setShowPassword((v) => !v)}
                className="absolute inset-y-0 right-0 flex items-center px-3 text-text-muted hover:text-text-primary"
                aria-label={showPassword ? "Hide password" : "Show password"}
              >
                {showPassword ? (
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
            className="h-11 w-full px-4 rounded-lg bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center justify-center"
          >
            {loading ? "Signing in..." : "Sign in"}
          </button>

          <p className="text-sm text-center text-text-muted">
            Don't have an account?{" "}
            <Link to="/register" className="text-accent-primary hover:underline">
              Create one
            </Link>
          </p>
        </form>
      </div>
    </div>
  );
}

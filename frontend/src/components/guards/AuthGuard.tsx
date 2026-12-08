import { useEffect } from "react";
import { Navigate, Outlet, useLocation } from "react-router-dom";
import { useAuthStore } from "@/stores/authStore";

export function AuthGuard() {
  const location = useLocation();
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
  const authStatus = useAuthStore((s) => s.authStatus);
  const hydrateAuth = useAuthStore((s) => s.hydrateAuth);

  useEffect(() => {
    if (authStatus === "unknown") {
      void hydrateAuth();
    }
  }, [authStatus, hydrateAuth]);

  if (authStatus === "unknown") {
    return null;
  }

  if (!isAuthenticated) {
    const { pathname, search, hash } = location;
    return <Navigate to="/login" replace state={{ from: `${pathname}${search}${hash}` }} />;
  }

  return <Outlet />;
}

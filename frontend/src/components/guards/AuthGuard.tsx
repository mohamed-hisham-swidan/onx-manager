import { useEffect } from "react";
import { Navigate, Outlet } from "react-router-dom";
import { useAuthStore } from "@/stores/authStore";

export function AuthGuard() {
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
    return <Navigate to="/login" replace />;
  }

  return <Outlet />;
}

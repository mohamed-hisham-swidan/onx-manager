import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { AuthGuard } from "./AuthGuard";
import { useAuthStore } from "@/stores/authStore";

const hydrateAuth = vi.fn(async () => true);

function renderGuard() {
  render(
    <MemoryRouter>
      <Routes>
        <Route path="/login" element={<p>Login</p>} />
        <Route element={<AuthGuard />}>
          <Route path="/" element={<p>Protected</p>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

describe("AuthGuard", () => {
  beforeEach(() => {
    hydrateAuth.mockClear();
    useAuthStore.setState({ authStatus: "unknown", isAuthenticated: false, hydrateAuth });
  });

  it("waits for live session authority before rendering the protected route", () => {
    renderGuard();
    expect(hydrateAuth).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Protected")).not.toBeInTheDocument();
    expect(screen.queryByText("Login")).not.toBeInTheDocument();
    act(() => useAuthStore.setState({ authStatus: "authenticated", isAuthenticated: true }));
    expect(screen.getByText("Protected")).toBeInTheDocument();
  });

  it("sends anonymous users to login after hydration", () => {
    renderGuard();
    act(() => useAuthStore.setState({ authStatus: "anonymous" }));
    expect(screen.getByText("Login")).toBeInTheDocument();
    expect(screen.queryByText("Protected")).not.toBeInTheDocument();
  });
});

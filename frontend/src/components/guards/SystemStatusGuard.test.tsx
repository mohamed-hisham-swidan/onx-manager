import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, act } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SystemStatusGuard } from "./SystemStatusGuard";

const mockGetSetupStatus = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    getSetupStatus: mockGetSetupStatus,
  }),
}));

function renderWithRouter(initialRoute = "/") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialRoute]}>
        <Routes>
          <Route element={<SystemStatusGuard />}>
            <Route path="/setup" element={<div data-testid="setup-page">Setup</div>} />
            <Route path="/login" element={<div data-testid="login-page">Login</div>} />
            <Route path="/register" element={<div data-testid="register-page">Register</div>} />
            <Route path="/" element={<div data-testid="home-page">Home</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("SystemStatusGuard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    delete window.onxDesktop;
  });

  afterEach(() => {
    delete window.onxDesktop;
  });

  it("1. UNINITIALIZED redirects /login to /setup", async () => {
    mockGetSetupStatus.mockResolvedValueOnce({
      initialized: false,
      access_mode: "LOCAL",
      user_count: 0,
      version: "0.1.0",
    });

    renderWithRouter("/login");
    expect(await screen.findByTestId("setup-page")).toBeInTheDocument();
  });

  it("2. UNINITIALIZED redirects /register to /setup", async () => {
    mockGetSetupStatus.mockResolvedValueOnce({
      initialized: false,
      access_mode: "LOCAL",
      user_count: 0,
      version: "0.1.0",
    });

    renderWithRouter("/register");
    expect(await screen.findByTestId("setup-page")).toBeInTheDocument();
  });

  it("3. UNINITIALIZED allows rendering /setup", async () => {
    mockGetSetupStatus.mockResolvedValueOnce({
      initialized: false,
      access_mode: "LOCAL",
      user_count: 0,
      version: "0.1.0",
    });

    renderWithRouter("/setup");
    expect(await screen.findByTestId("setup-page")).toBeInTheDocument();
  });

  it("4 & 5. INITIALIZED prevents /setup and redirects direct /setup navigation to /login", async () => {
    mockGetSetupStatus.mockResolvedValueOnce({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.0",
    });

    renderWithRouter("/setup");
    expect(await screen.findByTestId("login-page")).toBeInTheDocument();
    expect(screen.queryByTestId("setup-page")).not.toBeInTheDocument();
  });

  it("6. Loading state renders indicator and does not render protected content", () => {
    mockGetSetupStatus.mockReturnValue(new Promise(() => {})); // Never resolves

    renderWithRouter("/");
    expect(screen.getByText(/checking system status\.\.\./i)).toBeInTheDocument();
    expect(screen.queryByTestId("home-page")).not.toBeInTheDocument();
    expect(screen.queryByTestId("setup-page")).not.toBeInTheDocument();
  });

  it("7. API failure state renders error/retry screen and does not expose setup or protected routes", async () => {
    mockGetSetupStatus.mockRejectedValueOnce(new Error("Network Error"));

    renderWithRouter("/");

    expect(await screen.findByRole("alert")).toHaveTextContent("System Status Error");
    expect(screen.queryByTestId("home-page")).not.toBeInTheDocument();
    expect(screen.queryByTestId("setup-page")).not.toBeInTheDocument();

    // Clicking retry calls refetch
    mockGetSetupStatus.mockResolvedValueOnce({
      initialized: false,
      access_mode: "LOCAL",
      user_count: 0,
      version: "0.1.0",
    });

    fireEvent.click(screen.getByRole("button", { name: /retry connection/i }));
    expect(await screen.findByTestId("setup-page")).toBeInTheDocument();
  });

  it("8. LOCAL_ZERO_LOGIN redirects /login and /setup directly to dashboard /", async () => {
    mockGetSetupStatus.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.0",
      deployment_profile: "local",
      password_configured: false,
      auth_mode: "local_zero_login",
    });

    renderWithRouter("/login");
    expect(await screen.findByTestId("home-page")).toBeInTheDocument();

    renderWithRouter("/setup");
    expect(await screen.findAllByTestId("home-page")).not.toHaveLength(0);
  });

  it("error screen shows target and error reason and hides Switch Connection in a browser", async () => {
    const err = Object.assign(new Error("Bad Gateway"), { status: 502 });
    mockGetSetupStatus.mockRejectedValueOnce(err);

    renderWithRouter("/");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("System Status Error");
    expect(alert).toHaveTextContent(`Target:`);
    expect(alert).toHaveTextContent(window.location.origin);
    expect(alert).toHaveTextContent("HTTP 502: Bad Gateway");
    expect(screen.queryByRole("button", { name: /switch connection/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry connection/i })).toBeInTheDocument();
  });

  it("error screen offers Switch Connection in Desktop mode and calls the bridge", async () => {
    const switchConnection = vi.fn().mockResolvedValue(undefined);
    window.onxDesktop = { isDesktop: true, platform: "linux", switchConnection };
    mockGetSetupStatus.mockRejectedValueOnce(new Error("Network unreachable"));

    renderWithRouter("/");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(window.location.origin);
    expect(alert).toHaveTextContent("Network unreachable");

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /switch connection/i }));
    });
    expect(switchConnection).toHaveBeenCalledTimes(1);
  });

  it("error screen reports a failed Switch Connection instead of trapping the user silently", async () => {
    const switchConnection = vi.fn().mockRejectedValue(new Error("chooser unavailable"));
    window.onxDesktop = { isDesktop: true, platform: "linux", switchConnection };
    mockGetSetupStatus.mockRejectedValueOnce(new Error("Network unreachable"));

    renderWithRouter("/");

    await screen.findByRole("alert");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /switch connection/i }));
    });
    expect(await screen.findByText("chooser unavailable")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry connection/i })).toBeInTheDocument();
  });

  it("does not loop back to the protected panel when Local capability is required", async () => {
    mockGetSetupStatus.mockResolvedValueOnce({
      initialized: true,
      auth_mode: "local_zero_login",
      require_local_capability: true,
    });
    renderWithRouter("/login");
    expect(await screen.findByRole("status")).toHaveTextContent(/requires a launcher capability/i);
    expect(screen.queryByTestId("home-page")).not.toBeInTheDocument();
  });
});

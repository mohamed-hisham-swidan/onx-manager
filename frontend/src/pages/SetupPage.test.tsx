import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter, Routes, Route, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SetupPage } from "./SetupPage";
import type { SystemStatusResponse } from "@/types";
import { SystemStatusGuard } from "@/components/guards/SystemStatusGuard";

const mockBootstrapInstance = vi.fn();
const mockGetSetupStatus = vi.fn<() => Promise<SystemStatusResponse>>();

vi.mock("@/services/api", () => {
  const client = {
    bootstrapInstance: (...args: unknown[]) => mockBootstrapInstance(...args),
    getSetupStatus: () => mockGetSetupStatus(),
  };
  return {
    createApiClient: () => client,
    resetAuthenticatedApi: vi.fn(),
    createAuthenticatedApi: () => client,
  };
});

function LoginRoute() {
  return <div data-testid="login-page">{`Login${useLocation().search}`}</div>;
}

function renderSetupPage(prefillStatus?: SystemStatusResponse, withGuard = false) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (prefillStatus) {
    queryClient.setQueryData(["systemStatus"], prefillStatus);
  }

  const routes = (
    <>
      <Route path="/setup" element={<SetupPage />} />
      <Route path="/login" element={<LoginRoute />} />
      <Route path="/" element={<div data-testid="dashboard-page">Dashboard</div>} />
    </>
  );

  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/setup"]}>
        <Routes>
          {withGuard ? <Route element={<SystemStatusGuard />}>{routes}</Route> : routes}
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const VPS_STATUS: SystemStatusResponse = {
  initialized: false,
  access_mode: "LOCAL",
  user_count: 0,
  version: "0.1.0",
  deployment_profile: "vps",
  bootstrap_token_required: true,
};

const LOCAL_STATUS: SystemStatusResponse = {
  initialized: false,
  access_mode: "LOCAL",
  user_count: 0,
  version: "0.1.0",
  deployment_profile: "local",
  bootstrap_token_required: false,
};

describe("SetupPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGetSetupStatus.mockResolvedValue(VPS_STATUS);
  });

  it("1. Renders setup wizard form with all fields from backend contract", () => {
    renderSetupPage(VPS_STATUS);
    expect(screen.getByLabelText(/One-Time Setup Token/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/Username/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/Owner Email/i)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/^Password$/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/Confirm Password/i)).toBeInTheDocument();
    expect(screen.getByText(/Local Mode/i)).toBeInTheDocument();
    expect(screen.getByText(/Global Mode/i)).toBeInTheDocument();
  });

  it("2 & 3. Validates password confirmation mismatch", async () => {
    renderSetupPage(LOCAL_STATUS);

    fireEvent.change(screen.getByLabelText(/Username/i), { target: { value: "ownername" } });
    fireEvent.change(screen.getByLabelText(/^Password$/i), { target: { value: "password123" } });
    fireEvent.change(screen.getByLabelText(/Confirm Password/i), { target: { value: "mismatch321" } });

    fireEvent.click(screen.getByRole("button", { name: /Complete Setup/i }));

    expect(await screen.findByText("Passwords do not match.")).toBeInTheDocument();
    expect(mockBootstrapInstance).not.toHaveBeenCalled();
  });

  it("4. Validates password length requirement (< 8 chars)", async () => {
    renderSetupPage(LOCAL_STATUS);

    fireEvent.change(screen.getByLabelText(/Username/i), { target: { value: "ownername" } });
    fireEvent.change(screen.getByLabelText(/^Password$/i), { target: { value: "short" } });
    fireEvent.change(screen.getByLabelText(/Confirm Password/i), { target: { value: "short" } });

    fireEvent.click(screen.getByRole("button", { name: /Complete Setup/i }));

    expect(await screen.findByText("Password must be at least 8 characters long.")).toBeInTheDocument();
    expect(mockBootstrapInstance).not.toHaveBeenCalled();
  });

  it("5. VPS profile defaults to GLOBAL, renders Setup Token input, and submits both", async () => {
    mockBootstrapInstance.mockResolvedValueOnce({
      success: true,
      message: "Bootstrap successful",
      user_id: "u-123",
      requires_login: true,
    });

    renderSetupPage(VPS_STATUS, true);

    const tokenInput = screen.getByLabelText(/One-Time Setup Token/i);
    expect(tokenInput).toBeInTheDocument();
    expect(screen.getByText(/onx logs or docker compose logs backend/i)).toBeInTheDocument();

    const globalRadio = screen.getByDisplayValue("GLOBAL") as HTMLInputElement;
    expect(globalRadio.checked).toBe(true);

    fireEvent.change(tokenInput, { target: { value: "  vps-one-time-token-42  " } });
    fireEvent.change(screen.getByLabelText(/Username/i), { target: { value: "owneradmin" } });
    fireEvent.change(screen.getByLabelText(/^Password$/i), { target: { value: "password123" } });
    fireEvent.change(screen.getByLabelText(/Confirm Password/i), { target: { value: "password123" } });

    fireEvent.click(screen.getByRole("button", { name: /Complete Setup/i }));

    await waitFor(() => {
      expect(mockBootstrapInstance).toHaveBeenCalledWith({
        username: "owneradmin",
        display_name: "owneradmin",
        password: "password123",
        access_mode: "GLOBAL",
        bootstrap_token: "vps-one-time-token-42",
      });
      expect(screen.getByTestId("login-page")).toHaveTextContent("Login?setup=1");
      expect(screen.queryByTestId("dashboard-page")).not.toBeInTheDocument();
    });
  });

  it("6. Local profile defaults to LOCAL and hides Setup Token input", async () => {
    mockGetSetupStatus.mockResolvedValue(LOCAL_STATUS);
    mockBootstrapInstance.mockResolvedValueOnce({
      success: true,
      message: "Bootstrap successful",
      user_id: "u-local",
      requires_login: true,
    });

    renderSetupPage(LOCAL_STATUS);

    expect(screen.queryByLabelText(/One-Time Setup Token/i)).not.toBeInTheDocument();
    expect(screen.getByText(/Local Desktop Setup/i)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Username/i), { target: { value: "localowner" } });
    fireEvent.change(screen.getByLabelText(/^Password$/i), { target: { value: "password123" } });
    fireEvent.change(screen.getByLabelText(/Confirm Password/i), { target: { value: "password123" } });

    fireEvent.click(screen.getByRole("button", { name: /Complete Setup/i }));

    await waitFor(() => {
      expect(mockBootstrapInstance).toHaveBeenCalledWith({
        username: "localowner",
        display_name: "localowner",
        password: "password123",
        access_mode: "LOCAL",
      });
    });
  });

  it("7. Syncs access mode asynchronously when status loads unless user already clicked", async () => {
    mockGetSetupStatus.mockResolvedValueOnce(LOCAL_STATUS);
    mockBootstrapInstance.mockResolvedValueOnce({
      success: true,
      message: "ok",
      user_id: "u-async",
      requires_login: true,
    });

    renderSetupPage();

    await waitFor(() => {
      expect(screen.getByText(/Local Desktop Setup/i)).toBeInTheDocument();
    });
    expect(screen.queryByLabelText(/One-Time Setup Token/i)).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Username/i), { target: { value: "asyncowner" } });
    fireEvent.change(screen.getByLabelText(/^Password$/i), { target: { value: "password123" } });
    fireEvent.change(screen.getByLabelText(/Confirm Password/i), { target: { value: "password123" } });
    fireEvent.click(screen.getByRole("button", { name: /Complete Setup/i }));

    await waitFor(() => {
      expect(mockBootstrapInstance).toHaveBeenCalledWith({
        username: "asyncowner",
        display_name: "asyncowner",
        password: "password123",
        access_mode: "LOCAL",
      });
    });
  });

  it("8. Surfaces backend 403 invalid/expired setup token errors in the error banner", async () => {
    mockBootstrapInstance.mockRejectedValueOnce(
      new Error(
        "Invalid or missing setup token. Check your server logs (onx logs or docker compose logs backend) for the one-time setup token.",
      ),
    );

    renderSetupPage(VPS_STATUS);

    fireEvent.change(screen.getByLabelText(/One-Time Setup Token/i), { target: { value: "bad-tok" } });
    fireEvent.change(screen.getByLabelText(/Username/i), { target: { value: "owneradmin" } });
    fireEvent.change(screen.getByLabelText(/^Password$/i), { target: { value: "password123" } });
    fireEvent.change(screen.getByLabelText(/Confirm Password/i), { target: { value: "password123" } });

    fireEvent.click(screen.getByRole("button", { name: /Complete Setup/i }));

    expect(
      await screen.findByText(/Invalid or missing setup token/i),
    ).toBeInTheDocument();
  });

  it("9. Handles already-initialized race response", async () => {
    mockBootstrapInstance.mockRejectedValueOnce(new Error("Conflict: Instance is already initialized"));

    renderSetupPage(LOCAL_STATUS);

    fireEvent.change(screen.getByLabelText(/Username/i), { target: { value: "owneradmin" } });
    fireEvent.change(screen.getByLabelText(/^Password$/i), { target: { value: "password123" } });
    fireEvent.change(screen.getByLabelText(/Confirm Password/i), { target: { value: "password123" } });

    fireEvent.click(screen.getByRole("button", { name: /Complete Setup/i }));

    expect(await screen.findByText("Conflict: Instance is already initialized")).toBeInTheDocument();

    const goToLoginBtn = screen.getByRole("button", { name: /Go to Login Page/i });
    expect(goToLoginBtn).toBeInTheDocument();

    fireEvent.click(goToLoginBtn);
    expect(await screen.findByTestId("login-page")).toBeInTheDocument();
  });

  it("10. Updates local access-mode summary cleanly when switching to GLOBAL and sets disclosure ARIA", () => {
    renderSetupPage(LOCAL_STATUS);
    const toggle = screen.getByRole("button", { name: /Network access options/i });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveAttribute("aria-controls", "setup-access-options");
    expect(screen.getByText(/default for personal desktop/i)).toBeInTheDocument();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("radiogroup", { name: /Access Mode/i })).toBeInTheDocument();

    fireEvent.click(screen.getByDisplayValue("GLOBAL"));
    expect(screen.queryByText(/default for personal desktop/i)).not.toBeInTheDocument();
    expect(screen.getByText(/Not an official Minecraft product/i)).toBeInTheDocument();
  });
});

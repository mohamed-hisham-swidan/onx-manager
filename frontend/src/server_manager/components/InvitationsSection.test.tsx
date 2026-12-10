import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { InvitationsSection } from "./InvitationsSection";

const mockListInvites = vi.fn();
const mockGetMe = vi.fn();
const mockListServers = vi.fn();
const mockCreateInvite = vi.fn();
const mockRevokeInvite = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    listInvites: mockListInvites,
    getMe: mockGetMe,
    listServers: mockListServers,
    createInvite: mockCreateInvite,
    revokeInvite: mockRevokeInvite,
  }),
}));

vi.mock("@/stores/authStore", () => ({
  useAuthStore: (select: (state: { authStatus: "authenticated"; user: null }) => unknown) =>
    select({ authStatus: "authenticated", user: null }),
}));

vi.mock("@/stores/toastStore", () => ({
  toast: vi.fn(),
}));

function renderComponent() {
  const qc = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        staleTime: 0,
        gcTime: 0,
      },
    },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/settings?tab=invitations"]}>
        <Routes>
          <Route path="/settings" element={<InvitationsSection />} />
          <Route path="/settings/users/invite" element={<div>Create Invitation Page</div>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("InvitationsSection (RBAC v2)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockListInvites.mockResolvedValue([]);
    mockGetMe.mockResolvedValue({
      user_id: "u1",
      email: "owner@example.com",
      display_name: "Owner",
      is_active: true,
      roles: ["owner"],
      global_role: "owner",
      created_at: "2026-01-01T00:00:00Z",
      last_login_at: null,
    });
    mockListServers.mockResolvedValue([
      {
        server_id: "srv-1",
        name: "Survival Server",
        status: "RUNNING",
        minecraft_version: "1.21.1",
      },
      {
        server_id: "srv-2",
        name: "Creative Server",
        status: "STOPPED",
        minecraft_version: "1.20.4",
      },
    ]);
    mockCreateInvite.mockResolvedValue({
      invite_id: "inv-123",
      token: "mcis_secret_token_123",
      invite_url: "https://panel.example.test/invite#token=mcis_secret_token_123",
      token_prefix: "mcis_secre",
      email: null,
      role: "viewer",
      global_role: "viewer",
      server_id: null,
      server_ids: [],
      server_role: "viewer",
      status: "ACTIVE",
      max_uses: 1,
      expires_at: null,
    });
    mockRevokeInvite.mockResolvedValue({ success: true });
  });

  it("navigates from New Invite to the dedicated invitation page instead of opening a modal", async () => {
    renderComponent();
    const btn = await screen.findByRole("button", { name: /new invite/i });
    fireEvent.click(btn);

    expect(await screen.findByText("Create Invitation Page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockCreateInvite).not.toHaveBeenCalled();
  });

  it("navigates from the empty state Create Invitation button to the invitation page", async () => {
    renderComponent();
    fireEvent.click(await screen.findByRole("button", { name: /create invitation/i }));

    expect(await screen.findByText("Create Invitation Page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("renders multi-server names and capability restriction in invitations table", async () => {
    mockListInvites.mockResolvedValue([
      {
        invite_id: "inv-1",
        token_prefix: "onx_inv1",
        creator_id: "u1",
        email: null,
        role: "server_admin",
        global_role: "server_admin",
        server_id: "srv-1",
        server_ids: ["srv-1", "srv-2"],
        server_role: "server_admin",
        all_servers_access: false,
        denied_permissions: ["power"],
        status: "ACTIVE",
        max_uses: 1,
        use_count: 0,
        expires_at: null,
        created_at: "2026-01-01T00:00:00Z",
      },
    ]);

    renderComponent();
    expect(await screen.findByText("Server Admin")).toBeInTheDocument();
    expect(await screen.findByText("Survival Server")).toBeInTheDocument();
    expect(await screen.findByText("Creative Server")).toBeInTheDocument();
    expect(screen.getByText("No power")).toBeInTheDocument();
  });

  it("keeps Revoke as a compact confirmation dialog", async () => {
    mockListInvites.mockResolvedValue([
      {
        invite_id: "inv-1",
        token_prefix: "onx_inv1",
        creator_id: "u1",
        email: null,
        role: "viewer",
        global_role: "viewer",
        server_id: null,
        server_ids: [],
        server_role: "viewer",
        all_servers_access: false,
        denied_permissions: [],
        status: "ACTIVE",
        max_uses: 1,
        use_count: 0,
        expires_at: null,
        created_at: "2026-01-01T00:00:00Z",
      },
    ]);

    renderComponent();
    fireEvent.click(await screen.findByRole("button", { name: /revoke/i }));

    const confirmBtn = await screen.findByRole("button", { name: /Revoke Invitation/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => expect(mockRevokeInvite).toHaveBeenCalledWith("inv-1"));
  });

  it("shows Permission Required state for Server Admin", async () => {
    mockGetMe.mockResolvedValue({
      user_id: "u3",
      roles: ["server_admin"],
      global_role: "server_admin",
    });
    renderComponent();

    expect(await screen.findByText("Permission Required")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /new invite/i })).not.toBeInTheDocument();
  });

  it("shows Permission Required state for an unauthorized viewer", async () => {
    mockGetMe.mockResolvedValue({
      user_id: "u4",
      roles: ["viewer"],
      global_role: "viewer",
    });
    renderComponent();

    expect(await screen.findByText("Permission Required")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /new invite/i })).not.toBeInTheDocument();
  });

  it("/auth/me failure fails closed gracefully without crashing", async () => {
    mockGetMe.mockRejectedValue(new Error("Failed to load user info"));

    renderComponent();

    expect(await screen.findByText(/permission required/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /new invite/i })).not.toBeInTheDocument();
  });
});

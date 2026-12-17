import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { UsersPermissionsSection } from "./UsersPermissionsSection";
import { useAuthStore } from "@/stores/authStore";

const mockListUsers = vi.fn();
const mockGetMe = vi.fn();
const mockListServers = vi.fn();
const mockAdminCreateUser = vi.fn();
const mockUpdateUserAccess = vi.fn();
const mockUpdateUser = vi.fn();
const mockDeleteUser = vi.fn();
const mockListInvites = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    listUsers: mockListUsers,
    getMe: mockGetMe,
    listServers: mockListServers,
    adminCreateUser: mockAdminCreateUser,
    updateUserAccess: mockUpdateUserAccess,
    updateUser: mockUpdateUser,
    deleteUser: mockDeleteUser,
    listInvites: mockListInvites,
  }),
}));

vi.mock("@/stores/toastStore", () => ({
  toast: vi.fn(),
}));

const SAMPLE_SERVERS = [
  {
    server_id: "srv-1",
    name: "Survival SMP",
    status: "RUNNING",
    minecraft_version: "1.21.1",
  },
  {
    server_id: "srv-2",
    name: "Creative Plot",
    status: "STOPPED",
    minecraft_version: "1.20.4",
  },
];

const SAMPLE_USERS = [
  {
    user_id: "u-owner",
    username: "boss",
    email: "boss@example.com",
    display_name: "Instance Owner",
    is_active: true,
    roles: ["owner"],
    global_role: "owner",
    all_servers_access: true,
    assigned_server_ids: [],
    denied_permissions: [],
    created_at: "2026-01-01T00:00:00Z",
    last_login_at: null,
  },
  {
    user_id: "u-admin",
    username: "secadmin",
    email: "admin@example.com",
    display_name: "Sec Admin",
    is_active: true,
    roles: ["admin"],
    global_role: "admin",
    all_servers_access: true,
    assigned_server_ids: [],
    denied_permissions: [],
    created_at: "2026-01-02T00:00:00Z",
    last_login_at: null,
  },
  {
    user_id: "u-sadmin",
    username: "modop",
    email: "modop@example.com",
    display_name: "Server Operator",
    is_active: true,
    roles: ["server_admin"],
    global_role: "server_admin",
    all_servers_access: false,
    assigned_server_ids: ["srv-1"],
    denied_permissions: ["power"],
    created_at: "2026-01-03T00:00:00Z",
    last_login_at: null,
  },
  {
    user_id: "u-viewer",
    username: "watcher",
    email: "watcher@example.com",
    display_name: "Read Only Viewer",
    is_active: true,
    roles: ["viewer"],
    global_role: "viewer",
    all_servers_access: false,
    assigned_server_ids: ["srv-2"],
    denied_permissions: ["files"],
    created_at: "2026-01-04T00:00:00Z",
    last_login_at: null,
  },
];

function renderSection(initialSubTab?: "users" | "invitations") {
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
      <MemoryRouter initialEntries={["/settings"]}>
        <Routes>
          <Route
            path="/settings"
            element={<UsersPermissionsSection initialSubTab={initialSubTab} />}
          />
          <Route path="/settings/users/new" element={<div>Add User Page</div>} />
          <Route path="/settings/users/invite" element={<div>Create Invitation Page</div>} />
          <Route path="/settings/users/:userId/edit" element={<div>Edit User Page</div>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("UsersPermissionsSection (RBAC v2)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAuthStore.setState({ authStatus: "authenticated", isAuthenticated: true, user: null });
    mockListUsers.mockResolvedValue(SAMPLE_USERS);
    mockListServers.mockResolvedValue(SAMPLE_SERVERS);
    mockListInvites.mockResolvedValue([]);
    mockGetMe.mockResolvedValue(SAMPLE_USERS[0]); // Owner by default
    mockAdminCreateUser.mockResolvedValue({
      ...SAMPLE_USERS[2],
      user_id: "u-new",
      username: "alex",
      display_name: "Alex",
    });
    mockUpdateUserAccess.mockResolvedValue({
      ...SAMPLE_USERS[2],
      denied_permissions: [],
    });
    mockUpdateUser.mockResolvedValue({
      ...SAMPLE_USERS[3],
      is_active: false,
    });
    mockDeleteUser.mockResolvedValue({ success: true });
  });

  it("enforces Admin vs Owner hierarchy on Owner rows and role choices", async () => {
    mockGetMe.mockResolvedValue(SAMPLE_USERS[1]); // Logged in as Admin (non-Owner)
    renderSection();

    await waitFor(() => expect(screen.getByText("Instance Owner")).toBeInTheDocument());

    const ownerRow = screen.getByText("Instance Owner").closest("tr")!;
    fireEvent.click(within(ownerRow).getByText("More"));
    const ownerEditBtn = within(ownerRow).getByRole("button", { name: /Edit Access/i });
    const ownerDisableBtn = within(ownerRow).getByRole("button", { name: /Disable/i });
    const ownerDeleteBtn = within(ownerRow).getByRole("button", { name: /Delete/i });

    expect(ownerEditBtn).toBeDisabled();
    expect(ownerEditBtn).toHaveAttribute("title", "Only an Owner can edit an Owner account");
    expect(ownerDisableBtn).toBeDisabled();
    expect(ownerDeleteBtn).toBeDisabled();

    const sadminRow = screen.getByText("Server Operator").closest("tr")!;
    expect(within(sadminRow).getByRole("button", { name: /Edit Access/i })).not.toBeDisabled();

    // Add User navigates to the dedicated page (role choices are covered there)
    fireEvent.click(screen.getByRole("button", { name: /Add User/i }));
    expect(await screen.findByText("Add User Page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("navigates from Add User to the dedicated page without opening a modal", async () => {
    renderSection();
    await waitFor(() => expect(screen.getByText("Server Operator")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: /Add User/i }));

    expect(await screen.findByText("Add User Page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("navigates from Edit Access to the dedicated edit page", async () => {
    renderSection();
    await waitFor(() => expect(screen.getByText("Read Only Viewer")).toBeInTheDocument());

    const viewerRow = screen.getByText("Read Only Viewer").closest("tr")!;
    fireEvent.click(within(viewerRow).getByRole("button", { name: /Edit Access/i }));

    expect(await screen.findByText("Edit User Page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockUpdateUserAccess).not.toHaveBeenCalled();
  });

  it("supports Disable user, Delete confirmation dialog, and Invitations sub-tab switch", async () => {
    renderSection();
    await waitFor(() => expect(screen.getByText("Read Only Viewer")).toBeInTheDocument());

    const viewerRow = screen.getByText("Read Only Viewer").closest("tr")!;
    fireEvent.click(within(viewerRow).getByText("More"));
    fireEvent.click(within(viewerRow).getByRole("button", { name: /Disable/i }));

    await waitFor(() =>
      expect(mockUpdateUser).toHaveBeenCalledWith("u-viewer", { is_active: false }),
    );

    fireEvent.click(within(viewerRow).getByRole("button", { name: /Delete/i }));
    const confirmBtn = await screen.findByRole("button", { name: /Delete User/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => expect(mockDeleteUser).toHaveBeenCalledWith("u-viewer"));

    // Switch to Invitations sub-tab
    fireEvent.click(screen.getByRole("button", { name: /^Invitations$/i }));
    await waitFor(() => expect(mockListInvites).toHaveBeenCalled());
  });

  it("renders Permission Required state and skips user fetch for Viewer/Server Admin", async () => {
    mockGetMe.mockResolvedValue(SAMPLE_USERS[3]); // Viewer
    renderSection();

    await waitFor(() =>
      expect(screen.getByText(/Permission Required/i)).toBeInTheDocument(),
    );
    expect(mockListUsers).not.toHaveBeenCalled();
  });

  it("navigates to the full Add User page instead of opening a modal", async () => {
    renderSection();
    await waitFor(() => expect(screen.getByText("Server Operator")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: /Add User/i }));

    expect(await screen.findByText("Add User Page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockAdminCreateUser).not.toHaveBeenCalled();
  });
});

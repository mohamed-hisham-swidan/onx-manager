import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation, useParams } from "react-router-dom";
import { AddUserPage, EditUserPage, InviteUserPage } from "./UserAccountPages";
import { useAuthStore } from "@/stores/authStore";

const mockListUsers = vi.fn();
const mockGetMe = vi.fn();
const mockListServers = vi.fn();
const mockAdminCreateUser = vi.fn();
const mockUpdateUserAccess = vi.fn();
const mockUpdateUser = vi.fn();
const mockCreateInvite = vi.fn();
const mockListInvites = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    listUsers: mockListUsers,
    getMe: mockGetMe,
    listServers: mockListServers,
    adminCreateUser: mockAdminCreateUser,
    updateUserAccess: mockUpdateUserAccess,
    updateUser: mockUpdateUser,
    createInvite: mockCreateInvite,
    listInvites: mockListInvites,
  }),
}));

vi.mock("@/stores/toastStore", () => ({
  toast: vi.fn(),
}));

const SAMPLE_SERVERS = [
  { server_id: "srv-1", name: "Survival SMP", status: "RUNNING", minecraft_version: "1.21.1" },
  { server_id: "srv-2", name: "Creative Plot", status: "STOPPED", minecraft_version: "1.20.4" },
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

function LocationProbe() {
  const location = useLocation();
  return <div>{`Location: ${location.pathname}${location.search}`}</div>;
}

function EditPageRoute() {
  const { userId } = useParams();
  return <EditUserPage userId={userId ?? ""} />;
}

function renderSubPage(initialPath: string) {
  const qc = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: 0, gcTime: 0 },
    },
  });
  const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
  const utils = render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialPath]}>
        <Routes>
          <Route path="/settings" element={<LocationProbe />} />
          <Route path="/settings/users/new" element={<AddUserPage />} />
          <Route path="/settings/users/invite" element={<InviteUserPage />} />
          <Route path="/settings/users/:userId/edit" element={<EditPageRoute />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...utils, qc, invalidateSpy };
}

describe("User account sub-pages", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAuthStore.setState({ authStatus: "authenticated", isAuthenticated: true, user: null });
    mockListUsers.mockResolvedValue(SAMPLE_USERS);
    mockListServers.mockResolvedValue(SAMPLE_SERVERS);
    mockListInvites.mockResolvedValue([]);
    mockGetMe.mockResolvedValue(SAMPLE_USERS[0]);
    mockAdminCreateUser.mockResolvedValue({
      ...SAMPLE_USERS[2],
      user_id: "u-new",
      username: "alex",
      display_name: "Alex Op",
    });
    mockUpdateUserAccess.mockResolvedValue({ ...SAMPLE_USERS[2], denied_permissions: [] });
    mockUpdateUser.mockResolvedValue({ ...SAMPLE_USERS[2] });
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
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
      configurable: true,
    });
  });

  it("renders Add User as a full two-column page (not a modal) with read-only Viewer copy by default", async () => {
    renderSubPage("/settings/users/new");

    expect(await screen.findByRole("heading", { name: "Add User Account" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Back to Users & Invitations/i })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByText("Account Details")).toBeInTheDocument();
    expect(screen.getByText(/Role & Server Access/i)).toBeInTheDocument();

    const actions = screen.getByTestId("account-access-actions");
    expect(actions.className).toContain("sticky");

    // Owner sees all 4 roles and defaults to Viewer
    const radios = screen.getAllByRole("radio");
    expect(radios.map((r) => r.textContent)).toEqual([
      expect.stringContaining("Viewer"),
      expect.stringContaining("Server Admin"),
      expect.stringContaining("Administrator"),
      expect.stringContaining("Owner"),
    ]);
    expect(radios[0]).toHaveAttribute("aria-checked", "true");

    // Viewer capability copy is read-only
    expect(
      screen.getByText("Read live and historical console output (commands disabled)"),
    ).toBeInTheDocument();
    expect(screen.getByText("View server logs and crash reports (read-only)")).toBeInTheDocument();
    expect(screen.queryByText(/send server commands/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/edit, upload files/i)).not.toBeInTheDocument();

    // Password visibility toggle
    const password = screen.getByLabelText(/Temporary Password/i) as HTMLInputElement;
    expect(password.type).toBe("password");
    fireEvent.click(screen.getByRole("button", { name: /show password/i }));
    expect(password.type).toBe("text");
    fireEvent.click(screen.getByRole("button", { name: /hide password/i }));
    expect(password.type).toBe("password");
  });

  it("hides the Owner role card for a non-Owner Administrator on the Add page", async () => {
    mockGetMe.mockResolvedValue(SAMPLE_USERS[1]);
    renderSubPage("/settings/users/new");

    expect(await screen.findByRole("heading", { name: "Add User Account" })).toBeInTheDocument();
    expect(screen.getAllByRole("radio")).toHaveLength(3);
    expect(screen.queryByRole("radio", { name: /^Owner/i })).not.toBeInTheDocument();
  });

  it("creates a Server Admin with multi-server scope and denied capabilities, invalidates caches, and navigates back", async () => {
    const { invalidateSpy } = renderSubPage("/settings/users/new");
    expect(await screen.findByLabelText(/Username \*/i)).toBeInTheDocument();
    await screen.findByText("Survival SMP");

    fireEvent.change(screen.getByLabelText(/Username \*/i), { target: { value: "alex" } });
    fireEvent.change(screen.getByLabelText(/Display Name/i), { target: { value: "Alex Op" } });
    fireEvent.change(screen.getByLabelText(/Email/i), { target: { value: "alex@example.com" } });
    fireEvent.change(screen.getByLabelText(/Temporary Password/i), {
      target: { value: "strong-pass-123" },
    });
    fireEvent.click(screen.getByRole("radio", { name: /Server Admin/i }));
    fireEvent.click(screen.getByLabelText(/Survival SMP/i));
    fireEvent.click(screen.getByLabelText(/Creative Plot/i));
    fireEvent.click(screen.getByLabelText(/Power Control/i));

    fireEvent.click(screen.getByRole("button", { name: /Create User/i }));

    await waitFor(() => expect(mockAdminCreateUser).toHaveBeenCalledTimes(1));
    expect(mockAdminCreateUser).toHaveBeenCalledWith({
      username: "alex",
      display_name: "Alex Op",
      email: "alex@example.com",
      password: "strong-pass-123",
      role: "server_admin",
      all_servers_access: false,
      server_ids: ["srv-1", "srv-2"],
      denied_permissions: ["power"],
      is_active: true,
    });
    expect(await screen.findByText("Location: /settings?tab=users")).toBeInTheDocument();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["users"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["currentUser"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["auth", "me"] });
  });

  it("navigates back from Add User Cancel to the Users sub-tab", async () => {
    renderSubPage("/settings/users/new");
    expect(await screen.findByLabelText(/Username \*/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(await screen.findByText("Location: /settings?tab=users")).toBeInTheDocument();
    expect(mockAdminCreateUser).not.toHaveBeenCalled();
  });

  it("edits a user on the full edit page and calls updateUserAccess with the normalized payload", async () => {
    renderSubPage("/settings/users/u-viewer/edit");

    expect(
      await screen.findByRole("heading", { name: /Edit Access: Read Only Viewer/i }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    // Username is read-only, prior denied permission (files) is reflected
    expect((screen.getByLabelText("Username") as HTMLInputElement).readOnly).toBe(true);
    expect((screen.getByLabelText("Username") as HTMLInputElement).value).toBe("watcher");
    expect(screen.getAllByRole("radio")[0]).toHaveAttribute("aria-checked", "true");

    fireEvent.click(screen.getByRole("radio", { name: /Server Admin/i }));
    fireEvent.click(screen.getByLabelText(/Grant access to all servers \(current & future\)/i));
    fireEvent.click(screen.getByRole("button", { name: /Save Changes/i }));

    await waitFor(() => expect(mockUpdateUserAccess).toHaveBeenCalledTimes(1));
    expect(mockUpdateUserAccess).toHaveBeenCalledWith("u-viewer", {
      role: "server_admin",
      all_servers_access: true,
      server_ids: [],
      denied_permissions: ["files"],
      is_active: true,
    });
    expect(mockUpdateUser).not.toHaveBeenCalled();
    expect(await screen.findByText("Location: /settings?tab=users")).toBeInTheDocument();
  });

  it("patches changed display name on edit before saving access", async () => {
    renderSubPage("/settings/users/u-viewer/edit");
    expect(await screen.findByLabelText(/Display Name/i)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Display Name/i), { target: { value: "Renamed Viewer" } });
    fireEvent.click(screen.getByRole("button", { name: /Save Changes/i }));

    await waitFor(() => expect(mockUpdateUserAccess).toHaveBeenCalledTimes(1));
    expect(mockUpdateUser).toHaveBeenCalledWith("u-viewer", { display_name: "Renamed Viewer" });
  });

  it("shows a clean User not found state for an invalid edit id", async () => {
    renderSubPage("/settings/users/does-not-exist/edit");

    expect(await screen.findByText("User not found")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Back to Users & Invitations/i }));
    expect(await screen.findByText("Location: /settings?tab=users")).toBeInTheDocument();
  });

  it("creates a Viewer invitation with the exact payload and shows the one-time link/token reveal", async () => {
    const { invalidateSpy } = renderSubPage("/settings/users/invite");

    expect(
      await screen.findByRole("heading", { name: "Create User Invitation" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await screen.findByText("Survival SMP");

    fireEvent.click(screen.getByRole("button", { name: /Generate Invitation Link/i }));

    await waitFor(() => {
      expect(mockCreateInvite).toHaveBeenCalledWith({
        email: undefined,
        role: "viewer",
        all_servers_access: false,
        server_ids: [],
        denied_permissions: [],
        expires_in_hours: 48,
      });
    });

    // One-time reveal replaces the form in place
    expect(await screen.findByText(/Invitation generated — copy link now/i)).toBeInTheDocument();
    expect(screen.getByText(/shown only once/i)).toBeInTheDocument();
    expect(
      screen.getByText("https://panel.example.test/invite#token=mcis_secret_token_123"),
    ).toBeInTheDocument();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["invites"] });

    const copyLink = screen.getByRole("button", { name: /Copy Link/i });
    fireEvent.click(copyLink);
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
      "https://panel.example.test/invite#token=mcis_secret_token_123",
    );
    fireEvent.click(screen.getByRole("button", { name: /Copy Token/i }));
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith("mcis_secret_token_123");

    // Create another resets back to a fresh form
    fireEvent.click(screen.getByRole("button", { name: /Create Another Invitation/i }));
    expect(
      await screen.findByRole("heading", { name: "Create User Invitation" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/copy link now/i)).not.toBeInTheDocument();
  });

  it("sends Server Admin multi-server invitation payload and Back to Invitations returns to the invitations sub-tab", async () => {
    renderSubPage("/settings/users/invite");
    expect(await screen.findByLabelText(/Email Address/i)).toBeInTheDocument();
    await screen.findByText("Survival SMP");

    fireEvent.click(screen.getByRole("radio", { name: /Server Admin/i }));
    fireEvent.click(screen.getByLabelText(/Survival SMP/i));
    fireEvent.click(screen.getByLabelText(/Creative Plot/i));
    fireEvent.click(screen.getByLabelText(/Power Control/i));
    fireEvent.click(screen.getByRole("button", { name: /Generate Invitation Link/i }));

    await waitFor(() => {
      expect(mockCreateInvite).toHaveBeenCalledWith({
        email: undefined,
        role: "server_admin",
        all_servers_access: false,
        server_ids: ["srv-1", "srv-2"],
        denied_permissions: ["power"],
        expires_in_hours: 48,
      });
    });

    expect(await screen.findByText(/Invitation generated/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Back to Invitations/i }));
    expect(await screen.findByText("Location: /settings?tab=invitations")).toBeInTheDocument();
  });

  it("shows an inline error when invitation creation is rejected", async () => {
    mockCreateInvite.mockRejectedValueOnce(
      new Error("403 Forbidden: Cannot create invitation with role 'owner'"),
    );
    renderSubPage("/settings/users/invite");
    expect(await screen.findByLabelText(/Email Address/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Generate Invitation Link/i }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(
        "403 Forbidden: Cannot create invitation with role 'owner'",
      );
    });
  });

  it("shows a recoverable notice and still allows an empty-server invitation when the server list fails", async () => {
    mockListServers.mockRejectedValue(new Error("Failed to load servers"));
    renderSubPage("/settings/users/invite");
    expect(await screen.findByLabelText(/Email Address/i)).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText(/server list temporarily unavailable/i)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /Generate Invitation Link/i }));
    await waitFor(() => {
      expect(mockCreateInvite).toHaveBeenCalledWith({
        email: undefined,
        role: "viewer",
        all_servers_access: false,
        server_ids: [],
        denied_permissions: [],
        expires_in_hours: 48,
      });
    });
  });

  it("navigates back from Invite Cancel to the invitations sub-tab", async () => {
    renderSubPage("/settings/users/invite");
    expect(await screen.findByLabelText(/Email Address/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(await screen.findByText("Location: /settings?tab=invitations")).toBeInTheDocument();
    expect(mockCreateInvite).not.toHaveBeenCalled();
  });
});

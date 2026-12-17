import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SettingsPage } from "./SettingsPage";
import { useAuthStore } from "@/stores/authStore";

const mockDefaults = {
  app_name: "onx-manager",
  debug: false,
  log_level: "INFO",
  rate_limit_per_minute: 60,
  idempotency_ttl_hours: 24,
  circuit_breaker_max_failures: 5,
  circuit_breaker_timeout_seconds: 30,
  event_bus_retry_attempts: 3,
  saga_timeout_seconds: 300,
  metrics_interval_seconds: 5.0,
  server_startup_timeout_seconds: 120,
  test_boot_timeout_seconds: 120,
  host_ram_reserve_mb: 0,
  host_cpu_reserve: 0,
};

const mockSettings = {
  ...mockDefaults,
  version: "0.1.0",
  requires_restart: ["app_name", "log_level", "debug", "panel_bind_host"],
  defaults: mockDefaults,
};

let mockData: typeof mockSettings | null = mockSettings;
let mockIsLoading = false;
let mockError: Error | null = null;
let mockMutateAsync = vi.fn();
let mockIsPending = false;
const mockToast = vi.fn();
const listBrowserSessions = vi.fn();
const revokeOtherBrowserSessions = vi.fn();
const getUpdate = vi.fn();
const listLecEntries = vi.fn().mockResolvedValue([]);
const getCacheUsage = vi.fn().mockResolvedValue({ loader_bytes: 0, modpack_bytes: 0, modpack_file_count: 0, orphaned_server_count: 0, orphaned_bytes: 0 });
const gcLecEntries = vi.fn();

vi.mock("@/server_manager/hooks/useSettings", () => ({
  useSettings: vi.fn(() => ({
    data: mockData,
    isLoading: mockIsLoading,
    error: mockError,
    refetch: vi.fn(),
  })),
  useUpdateSettings: vi.fn(() => ({
    mutateAsync: mockMutateAsync,
    isPending: mockIsPending,
  })),
}));

vi.mock("@/services/api", () => ({
  ApiError: class MockApiError extends Error {
    status: number;
    constructor(status: number, message: string) {
      super(message);
      this.status = status;
    }
  },
  createAuthenticatedApi: () => ({
    getMe: vi.fn().mockResolvedValue({
      user_id: "u1",
      roles: ["owner"],
      display_name: "Owner",
      email: "owner@example.com",
      is_active: true,
      created_at: "2026-01-01T00:00:00Z",
      last_login_at: null,
    }),
    getSetupStatus: vi.fn().mockResolvedValue({
      initialized: true,
      access_mode: "GLOBAL",
      user_count: 1,
      version: "0.1.0",
      deployment_profile: "vps",
    }),
    listBrowserSessions,
    revokeOtherBrowserSessions,
    getUpdate,
    listInvites: vi.fn().mockResolvedValue([]),
    listUsers: vi.fn().mockResolvedValue([
      {
        user_id: "u1",
        username: "boss",
        email: "owner@example.com",
        display_name: "Owner",
        is_active: true,
        roles: ["owner"],
        global_role: "owner",
        all_servers_access: true,
        assigned_server_ids: [],
        denied_permissions: [],
        created_at: "2026-01-01T00:00:00Z",
        last_login_at: null,
      },
    ]),
    adminCreateUser: vi.fn(),
    updateUserAccess: vi.fn(),
    updateUser: vi.fn(),
    listServers: vi.fn().mockResolvedValue([]),
    createInvite: vi.fn(),
    revokeInvite: vi.fn(),
    getCurseForgeIntegrationStatus: vi.fn().mockResolvedValue({
      configured: false,
      source: "none",
      hint: null,
    }),
    listLecEntries,
    getCacheUsage,
    gcLecEntries,
  }),
}));

vi.mock("@/stores/toastStore", () => ({
  toast: (...args: unknown[]) => mockToast(...args),
  useToastStore: vi.fn(() => ({ toasts: [], dismiss: vi.fn() })),
}));

vi.mock("@/server_manager/hooks/useApiKeys", () => ({
  useApiKeys: vi.fn(() => ({
    data: [
      {
        api_key_id: "key-1",
        name: "Test API Key",
        prefix: "mcs_test",
        key: null,
        permissions: ["read"],
        expires_at: null,
        is_revoked: false,
        created_at: "2026-01-01T00:00:00Z",
      },
    ],
    isLoading: false,
    error: null,
  })),
  useCreateApiKey: vi.fn(() => ({ mutateAsync: vi.fn(), isPending: false })),
  useRevokeApiKey: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
}));

function renderPage(initialEntry = "/settings") {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  qc.setQueryData(["currentUser"], {
    user_id: "u1",
    roles: ["owner"],
    display_name: "Owner",
    email: "owner@example.com",
    is_active: true,
    created_at: "2026-01-01T00:00:00Z",
    last_login_at: null,
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <SettingsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("SettingsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAuthStore.setState({ authStatus: "authenticated", isAuthenticated: true, user: null });
    mockData = mockSettings;
    mockIsLoading = false;
    mockError = null;
    mockIsPending = false;
    mockMutateAsync = vi.fn().mockResolvedValue({
      success: true,
      message: "Settings updated",
      requires_restart: [],
      settings: mockSettings,
    });
  });

  it("defers the Update sidebar entry: ?tab=update falls back to General and never queries update status", async () => {
    renderPage("/settings?tab=update");

    expect(await screen.findByRole("heading", { name: "General" })).toBeInTheDocument();
    expect(screen.getByText("Host Resource Reserve")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Settings" })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Update" })).not.toBeInTheDocument();
    expect(screen.getAllByRole("tab", { name: "General" })[0]).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.queryByText(/Installed release:/)).not.toBeInTheDocument();
    expect(getUpdate).not.toHaveBeenCalled();
  });

  it("renders 2-column settings shell and everyday General sections", () => {
    renderPage();
    expect(screen.getByRole("heading", { name: "General" })).toBeInTheDocument();
    expect(screen.getByText("Host Resource Reserve")).toBeInTheDocument();
    expect(screen.getByText("Server Lifecycle")).toBeInTheDocument();
    expect(screen.getByText("Advanced Engine Settings")).toBeInTheDocument();
    expect(screen.queryByLabelText("App Name")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("API Rate Limit")).not.toBeInTheDocument();
  });

  it("maps legacy ?tab=system query param cleanly to General tab", () => {
    renderPage("/settings?tab=system");
    expect(screen.getByRole("heading", { name: "General" })).toBeInTheDocument();
    expect(screen.getByText("Host Resource Reserve")).toBeInTheDocument();
  });

  it("shows loading skeletons", () => {
    mockIsLoading = true;
    const { container } = renderPage();
    expect(container.querySelector(".animate-pulse")).toBeInTheDocument();
  });

  it("shows error on initial fetch failure and ForbiddenState on 403", () => {
    mockError = new Error("Settings failed to load");
    const { unmount } = renderPage();
    expect(
      screen.getByText("Could not load settings. Check your connection and try again."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Settings failed to load")).not.toBeInTheDocument();
    unmount();

    mockError = new Error("403 Forbidden - permission 'settings:read' required");
    renderPage();
    expect(screen.getByText("Settings Access Restricted")).toBeInTheDocument();
  });

  it("shows ErrorState when settings payload is missing", () => {
    mockData = null;
    renderPage();
    expect(screen.getByRole("alert")).toHaveTextContent("Settings not available");
  });

  it("displays version pill from settings.version and handles missing/null version", () => {
    const { unmount } = renderPage();
    expect(screen.getByTestId("settings-version-pill")).toHaveTextContent("v0.1.0");
    unmount();

    mockData = { ...mockSettings, version: "5.7.2" };
    const { unmount: unmount2 } = renderPage();
    expect(screen.getByTestId("settings-version-pill")).toHaveTextContent("v5.7.2");
    unmount2();

    mockData = { ...mockSettings, version: null as unknown as string };
    renderPage();
    expect(screen.queryByTestId("settings-version-pill")).not.toBeInTheDocument();
  });

  it("sends dirty-only PATCH payload and syncs clamped response so dirtyCount resets to 0", async () => {
    mockMutateAsync.mockResolvedValueOnce({
      success: true,
      message: "Settings updated",
      requires_restart: [],
      settings: { ...mockSettings, host_ram_reserve_mb: 4096 },
    });

    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "4 GB (4096)" }));
    expect(screen.getByText("1 unsaved change")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /save changes/i }));

    await waitFor(() => {
      expect(mockMutateAsync).toHaveBeenCalledWith({ host_ram_reserve_mb: 4096 });
    });

    await waitFor(() => {
      expect(screen.queryByText(/unsaved change/i)).not.toBeInTheDocument();
    });
    expect(mockToast).toHaveBeenCalledWith("success", "Settings saved", expect.any(String));
  });

  it("clamps number inputs on Enter-key submit without needing blur first", async () => {
    mockMutateAsync.mockResolvedValueOnce({
      success: true,
      message: "Settings updated",
      requires_restart: [],
      settings: { ...mockSettings, server_startup_timeout_seconds: 1800 },
    });

    renderPage();

    const timeoutInput = screen.getByLabelText("Server Startup Timeout") as HTMLInputElement;
    fireEvent.change(timeoutInput, { target: { value: "99999" } });
    fireEvent.submit(timeoutInput.closest("form")!);

    await waitFor(() => {
      expect(mockMutateAsync).toHaveBeenCalledWith({ server_startup_timeout_seconds: 1800 });
    });
  });

  it("discards unsaved General changes when Discard is clicked", () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "2 GB (2048)" }));
    expect(screen.getByText("1 unsaved change")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.queryByText(/unsaved change/i)).not.toBeInTheDocument();
    expect((screen.getByLabelText("Host RAM Reserve") as HTMLInputElement).value).toBe("0");
  });

  it("opens Advanced Engine Settings drawer, filters settings, edits, and saves dirty-only keys", async () => {
    mockMutateAsync.mockResolvedValueOnce({
      success: true,
      message: "Settings updated",
      requires_restart: ["log_level"],
      settings: { ...mockSettings, rate_limit_per_minute: 120, log_level: "WARNING" },
    });

    renderPage();

    fireEvent.click(screen.getByRole("button", { name: /configure engine/i }));
    const drawer = await screen.findByRole("dialog", { name: /advanced engine settings/i });
    expect(drawer).toBeInTheDocument();

    // Filter with search input
    const searchInput = within(drawer).getByPlaceholderText("Filter engine settings...");
    fireEvent.change(searchInput, { target: { value: "circuit" } });
    expect(within(drawer).getByLabelText("Failure Limit")).toBeInTheDocument();
    expect(within(drawer).queryByLabelText("API Rate Limit")).not.toBeInTheDocument();

    // Clear search and edit Rate Limit + Log Level
    fireEvent.change(searchInput, { target: { value: "" } });
    const rateInput = within(drawer).getByLabelText("API Rate Limit") as HTMLInputElement;
    fireEvent.change(rateInput, { target: { value: "120" } });
    fireEvent.click(within(drawer).getByRole("button", { name: "WARNING" }));

    fireEvent.click(within(drawer).getByRole("button", { name: /save engine settings/i }));

    await waitFor(() => {
      expect(mockMutateAsync).toHaveBeenCalledWith({
        rate_limit_per_minute: 120,
        log_level: "WARNING",
      });
    });

    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: /advanced engine settings/i })).not.toBeInTheDocument();
    });
  });

  it("prompts before discarding dirty changes in Advanced Engine Settings drawer", async () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: /configure engine/i }));
    const drawer = await screen.findByRole("dialog", { name: /advanced engine settings/i });

    const rateInput = within(drawer).getByLabelText("API Rate Limit") as HTMLInputElement;
    fireEvent.change(rateInput, { target: { value: "250" } });

    fireEvent.keyDown(window, { key: "Escape" });
    expect(within(drawer).getByText(/discard 1 unsaved engine change/i)).toBeInTheDocument();

    fireEvent.click(within(drawer).getByRole("button", { name: /discard & close/i }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: /advanced engine settings/i })).not.toBeInTheDocument();
    });
  });

  it("switches between Appearance, Modpacks & Cache, Users & Invitations, and API Keys tabs", async () => {
    renderPage();

    fireEvent.click(screen.getAllByRole("tab", { name: /Appearance/i })[0]);
    expect(await screen.findByText("Visual Skin")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("tab", { name: /Modpacks & Cache/i })[0]);
    expect(await screen.findByText("CurseForge API Key")).toBeInTheDocument();
    expect(await screen.findByTestId("curseforge-experimental-badge")).toHaveTextContent(
      "Experimental",
    );
    expect(
      screen.getByText(/requires your own CurseForge developer API key/i),
    ).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("tab", { name: /Invitations/i })[0]);
    expect(await screen.findByRole("heading", { name: "Team Members" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Invitations" }));
    expect(await screen.findByRole("heading", { name: "Invitations" })).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("tab", { name: /API Keys/i })[0]);
    expect(await screen.findByText("Test API Key")).toBeInTheDocument();
  });

  it("identifies cached loader users and confirms deletion if a loader is in use", async () => {
    const entry = {
      loader_id: "fabric", mc_version: "1.21.1", loader_version: "0.16.0",
      size_bytes: 1024, ready_on_disk: true,
    };
    listLecEntries.mockResolvedValueOnce([
      { ...entry, lec_key: "fabric/1.21.1/0.16.0", used_by: [{ server_id: "srv-live", name: "Survival" }] },
      { ...entry, lec_key: "fabric/1.21.1/0.16.1", used_by: [] },
    ]);
    getCacheUsage.mockResolvedValueOnce({ loader_bytes: 2048, modpack_bytes: 4096, modpack_file_count: 3 });
    gcLecEntries.mockResolvedValue({ pruned_lec_keys: [], pruned_cas_digests: [], freed_bytes: 0 });
    renderPage("/settings?tab=integrations");

    expect(await screen.findByRole("link", { name: "Survival" })).toHaveAttribute("href", "/servers/srv-live");
    expect(screen.getByText("Unused")).toBeVisible();
    expect(await screen.findByText(/3 cached files/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Delete cached loader fabric/1.21.1/0.16.0" }));
    const dialog = screen.getByRole("dialog", { name: "Delete cached loader?" });
    expect(gcLecEntries).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete cached loader" }));
    await waitFor(() => expect(gcLecEntries).toHaveBeenCalledWith({
      scope: "loaders", min_age_days: 0, lec_key: "fabric/1.21.1/0.16.0", confirm_in_use: true,
    }));
  });

  it("shows orphaned badge, confirms orphan deletion, and cleans orphaned data", async () => {
    const entry = {
      loader_id: "fabric", mc_version: "1.21.1", loader_version: "0.16.0",
      size_bytes: 1024, ready_on_disk: true,
    };
    listLecEntries.mockResolvedValueOnce([
      {
        ...entry, lec_key: "fabric/1.21.1/0.16.0",
        used_by: [{ server_id: "srv-live", name: "Survival" }],
        reference_status: "in_use", orphan_server_ids: [],
      },
      {
        ...entry, lec_key: "fabric/1.21.1/0.16.1", used_by: [],
        reference_status: "orphaned", orphan_server_ids: ["srv-gone"],
      },
      {
        ...entry, lec_key: "fabric/1.21.1/0.16.2", used_by: [],
        reference_status: "unused", orphan_server_ids: [],
      },
    ]);
    getCacheUsage.mockResolvedValue({
      loader_bytes: 2048, modpack_bytes: 4096, modpack_file_count: 3,
      orphaned_server_count: 2, orphaned_bytes: 2048,
    });
    gcLecEntries.mockResolvedValue({
      pruned_lec_keys: ["fabric/1.21.1/0.16.1"], pruned_cas_digests: [], freed_bytes: 1024,
      pruned_orphan_server_ids: ["srv-gone"],
    });
    renderPage("/settings?tab=integrations");

    expect(await screen.findByRole("link", { name: "Survival" })).toBeVisible();
    const badge = screen.getByTestId("orphaned-data-badge-fabric/1.21.1/0.16.1");
    expect(badge).toHaveTextContent("Orphaned data");
    expect(badge).toHaveAttribute("title", "Leftover data from a deleted server");
    expect(screen.getByText("Unused")).toBeVisible();
    expect(screen.getByTestId("orphaned-host-data-summary")).toHaveTextContent(/2 deleted servers/);

    fireEvent.click(screen.getByRole("button", { name: "Delete cached loader fabric/1.21.1/0.16.1" }));
    const deleteDialog = screen.getByRole("dialog", { name: "Delete cached loader?" });
    expect(deleteDialog).toHaveTextContent(/leftover data from a deleted server/);
    expect(gcLecEntries).not.toHaveBeenCalled();
    fireEvent.click(within(deleteDialog).getByRole("button", { name: "Delete cached loader" }));
    await waitFor(() => expect(gcLecEntries).toHaveBeenCalledWith({
      scope: "loaders", min_age_days: 0, lec_key: "fabric/1.21.1/0.16.1", confirm_in_use: false,
    }));

    fireEvent.click(screen.getByTestId("clean-orphaned-data-btn"));
    const cleanDialog = screen.getByRole("dialog", { name: "Clean orphaned data?" });
    fireEvent.click(within(cleanDialog).getByRole("button", { name: "Clean Orphaned Data" }));
    await waitFor(() => expect(gcLecEntries).toHaveBeenCalledWith({
      scope: "all", min_age_days: 0, purge_orphans: true,
    }));
  });

  it("uses the full-width SettingsShell frame without page-level max-width classes", () => {
    const { container } = renderPage();
    const outerWrapper = container.firstElementChild;
    expect(outerWrapper).toHaveClass("w-full");
    expect(outerWrapper?.className ?? "").not.toContain("max-w-");
    const tabPanel = screen.getByRole("tabpanel");
    expect(tabPanel).toHaveClass("min-w-0", "flex-1");
    expect(tabPanel.className).not.toContain("max-w-");
  });

  it("shows the exact current session and refetches after revoking other devices", async () => {
    mockData = null;
    mockError = new Error("403 Forbidden");
    const now = new Date().toISOString();
    useAuthStore.setState({ user: {
      user_id: "viewer", email: null, display_name: "Viewer", is_active: true,
      roles: ["viewer"], created_at: now, last_login_at: null, auth_type: "cookie",
      session_id: "current-session",
    } });
    const current = {
      session_id: "current-session", current: true, device_label: "Laptop",
      remember_me: false, created_at: now, last_activity_at: now,
      idle_expires_at: now, absolute_expires_at: now,
    };
    listBrowserSessions
      .mockResolvedValueOnce([{ ...current, session_id: "other", current: false, device_label: "Tablet" }, current])
      .mockResolvedValueOnce([current]);
    revokeOtherBrowserSessions.mockResolvedValueOnce({ revoked_count: 1 });
    renderPage("/settings?tab=sessions");
    expect(await screen.findByText("This device")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Revoke current session on Laptop" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Revoke session on Tablet" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Revoke other sessions" }));
    await waitFor(() => expect(screen.queryByText("Tablet")).not.toBeInTheDocument());
    expect(revokeOtherBrowserSessions).toHaveBeenCalledOnce();
    expect(screen.getByText("This device")).toBeInTheDocument();
  });
  it("shows stored device labels trimmed and falls back to Unknown device for blank or missing labels", async () => {
    mockData = null;
    mockError = new Error("403 Forbidden");
    const now = new Date().toISOString();
    useAuthStore.setState({ user: {
      user_id: "viewer", email: null, display_name: "Viewer", is_active: true,
      roles: ["viewer"], created_at: now, last_login_at: null, auth_type: "cookie",
      session_id: "current-session",
    } });
    const base = {
      remember_me: false, created_at: now, last_activity_at: now,
      idle_expires_at: now, absolute_expires_at: now,
    };
    listBrowserSessions.mockResolvedValueOnce([
      { ...base, session_id: "other-blank", current: false, device_label: "   " },
      { ...base, session_id: "other-missing", current: false, device_label: null },
      {
        ...base, session_id: "current-session", current: true,
        device_label: "  Chrome · Windows  ",
      },
    ]);
    renderPage("/settings?tab=sessions");

    expect(await screen.findByText("Chrome · Windows")).toBeInTheDocument();
    expect(screen.queryByText("  Chrome · Windows  ")).not.toBeInTheDocument();
    expect(screen.getAllByText("Unknown device")).toHaveLength(2);
    expect(
      screen.getByRole("button", { name: "Revoke current session on Chrome · Windows" }),
    ).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Revoke session on Unknown device" }),
    ).toHaveLength(2);
    expect(screen.getByText("This device")).toBeInTheDocument();
  });

  it("allows non-admin users to access Appearance and API Keys tabs when global settings returns 403", async () => {
    mockData = null;
    mockError = new Error("403 Forbidden - permission 'settings:read' required");
    const { unmount } = renderPage("/settings?tab=appearance");
    expect(await screen.findByText("Visual Skin")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("tab", { name: /API Keys/i })[0]);
    expect(await screen.findByText("Test API Key")).toBeInTheDocument();
    unmount();

    // Navigating back to General still shows ForbiddenState cleanly inside SettingsShell
    renderPage("/settings");
    expect(screen.getByText("Settings Access Restricted")).toBeInTheDocument();
  });

  it("renders the Add User sub-page inside the Settings shell at /settings/users/new", async () => {
    renderPage("/settings/users/new");
    expect(await screen.findByRole("heading", { name: "Add User Account" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Settings" })).toBeInTheDocument();
    expect(screen.getAllByRole("tab", { name: /Users & Invitations/i })[0]).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Back to Users & Invitations/i })).toBeInTheDocument();
  });

  it("renders the invitation sub-page at /settings/users/invite and returns to the Invitations sub-tab on back", async () => {
    renderPage("/settings/users/invite");
    expect(await screen.findByRole("heading", { name: "Create User Invitation" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Back to Users & Invitations/i }));
    expect(await screen.findByRole("heading", { name: "Invitations" })).toBeInTheDocument();
  });

  it("renders the edit sub-page at /settings/users/:userId/edit", async () => {
    renderPage("/settings/users/u1/edit");
    expect(await screen.findByRole("heading", { name: /Edit Access: Owner/i })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows User not found on the edit sub-page for an unknown id", async () => {
    renderPage("/settings/users/missing-user/edit");
    expect(await screen.findByText("User not found")).toBeInTheDocument();
  });

  it("keeps /settings?tab=users and /settings?tab=invitations working as list routes", async () => {
    const { unmount } = renderPage("/settings?tab=users");
    expect(await screen.findByRole("heading", { name: "Team Members" })).toBeInTheDocument();
    unmount();

    renderPage("/settings?tab=invitations");
    expect(await screen.findByRole("heading", { name: "Invitations" })).toBeInTheDocument();
  });

  it("navigates sections via the narrow-viewport accessible section picker", async () => {
    renderPage("/settings");
    const picker = screen.getByLabelText("Settings section") as HTMLSelectElement;
    expect(picker.value).toBe("general");
    fireEvent.change(picker, { target: { value: "appearance" } });
    expect(await screen.findByText("Visual Skin")).toBeInTheDocument();
    expect(picker.value).toBe("appearance");
  });
});

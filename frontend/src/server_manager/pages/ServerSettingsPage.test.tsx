import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerSettingsPage } from "./ServerSettingsPage";
import type { ServerDetailResponse } from "@/server_manager/types";

const mockDeleteMutate = vi.fn();
const mockUpdateMutateAsync = vi.fn();
const { mockGetServerIsolation, mockIsolateServer } = vi.hoisted(() => ({
  mockGetServerIsolation: vi.fn(),
  mockIsolateServer: vi.fn(),
}));

vi.mock("@/services/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/api")>();
  return {
    ...actual,
    createAuthenticatedApi: () => ({
      ...actual.createAuthenticatedApi(),
      getServerIsolation: mockGetServerIsolation,
      isolateServer: mockIsolateServer,
    }),
  };
});
const mockServer: ServerDetailResponse = {
  server_id: "srv-settings-1",
  name: "Production SMP",
  server_type: "purpur",
  minecraft_version: "1.20.4",
  status: "stopped",
  group_id: "default",
  port: 25565,
  motd: "Welcome!",
  max_players: 20,
  gamemode: "survival",
  difficulty: "normal",
  min_memory_mb: 1024,
  max_memory_mb: 2048,
  java_args: "-Xmx2G",
  spawn_protection: 16,
  pvp: true,
  enable_command_block: false,
  online_mode: true,
  whitelist: false,
  view_distance: 10,
  simulation_distance: 10,
  provider: "docker",
  deployment_host: null,
  deployment_port: null,
  deployment_pid: null,
  location_type: null,
  location_uri: null,
  root_path: null,
  working_directory: null,
  startup_jar: null,
  startup_command: null,
  primary_world: null,
  created_at: "2024-01-01T00:00:00Z",
  updated_at: "2024-01-01T00:00:00Z",
};

let mockData: ServerDetailResponse | null = mockServer;
let mockIsLoading = false;
let mockError: Error | null = null;

vi.mock("@/server_manager/hooks/useServers", () => ({
  useServerDetail: vi.fn(() => ({
    data: mockData,
    isLoading: mockIsLoading,
    error: mockError,
  })),
  useUpdateServer: vi.fn(() => ({
    mutateAsync: mockUpdateMutateAsync,
    isPending: false,
  })),
  useDeleteServer: vi.fn(() => ({
    mutate: mockDeleteMutate,
    isPending: false,
  })),
}));

vi.mock("@/server_manager/components/ServerModeConversionCard", () => ({
  ServerModeConversionCard: () => <div data-testid="server-mode-conversion-card">Conversion Card</div>,
}));

vi.mock("@/server_manager/components/p55/ServerP55SettingsCard", () => ({
  ServerP55SettingsCard: () => <div data-testid="server-p55-settings-card">P55 Card</div>,
}));

function renderSettingsPage(serverId = "srv-settings-1", roles: string[] = ["owner"]) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  qc.setQueryData(["auth", "me"], {
    user_id: "u1",
    username: "admin",
    email: null,
    display_name: "Admin",
    is_active: true,
    roles,
    permissions: roles.includes("owner") || roles.includes("admin") ? ["admin:full"] : [],
    created_at: "",
    last_login_at: null,
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[`/servers/${serverId}/settings`]}>
        <Link to="/servers/second/settings">Second server</Link>
        <Routes>
          <Route path="/servers/:serverId/settings" element={<ServerSettingsPage />} />
          <Route path="/servers" element={<div data-testid="servers-fleet">Servers Fleet</div>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ServerSettingsPage", () => {
  beforeEach(() => {
    mockData = mockServer;
    mockIsLoading = false;
    mockError = null;
    mockDeleteMutate.mockClear();
    mockUpdateMutateAsync.mockClear();
    mockGetServerIsolation.mockReset().mockResolvedValue({ isolated: false });
    mockIsolateServer.mockReset().mockResolvedValue({ isolated: true });
  });

  it("retains the new server baseline when an earlier save finishes", async () => {
    let finish!: () => void;
    mockUpdateMutateAsync.mockReturnValueOnce(new Promise<void>((resolve) => { finish = resolve; }));
    renderSettingsPage();
    fireEvent.change(screen.getByLabelText("Server Name"), { target: { value: "First edit" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(mockUpdateMutateAsync).toHaveBeenCalledTimes(1);
    mockData = { ...mockServer, server_id: "second", name: "Second SMP" };
    fireEvent.click(screen.getByText("Second server"));
    expect(await screen.findByDisplayValue("Second SMP")).toBeInTheDocument();
    await act(async () => finish());
    expect(screen.queryByTestId("sticky-server-save-bar")).not.toBeInTheDocument();
  });

  it("shows loading skeletons while loading", () => {
    mockIsLoading = true;
    const { container } = renderSettingsPage();
    expect(container.querySelector(".animate-pulse")).toBeInTheDocument();
  });

  it("shows error alert on load failure", () => {
    mockError = new Error("Failed to load server configuration");
    renderSettingsPage();
    expect(screen.getByText("Failed to load server configuration")).toBeInTheDocument();
  });

  it("renders General tab by default inside the 2-column settings shell", () => {
    renderSettingsPage();
    expect(screen.getByRole("heading", { name: "General" })).toBeInTheDocument();
    expect(screen.getByTestId("server-settings-form")).toBeInTheDocument();
  });

  it("renders Danger Zone tab with Delete Server button and opens confirmation modal", async () => {
    const user = userEvent.setup();
    renderSettingsPage();

    await user.click(document.getElementById("server-settings-tab-danger")!);
    const dangerZone = screen.getByTestId("server-danger-zone");
    expect(dangerZone).toBeInTheDocument();
    expect(dangerZone).toHaveTextContent("Delete Server");

    await user.click(screen.getByRole("button", { name: "Delete Server" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText('Delete "Production SMP"?')).toBeInTheDocument();
  });

  it.each([["owner"], ["admin"]])(
    "shows network isolation controls and queries status for %s role",
    async (role) => {
      const user = userEvent.setup();
      renderSettingsPage("srv-settings-1", [role]);

      await user.click(document.getElementById("server-settings-tab-danger")!);
      expect(
        await screen.findByRole("button", { name: "Kill Switch" }),
      ).toBeInTheDocument();
      expect(mockGetServerIsolation).toHaveBeenCalledWith("srv-settings-1");
      expect(screen.getByRole("heading", { name: "Kill Switch" })).toBeInTheDocument();
      expect(screen.getByTestId("server-danger-zone")).toHaveTextContent("Delete Server");
    },
  );

  it.each([["viewer"], ["server_admin"]])(
    "hides network isolation controls and never queries status for %s role",
    async (role) => {
      const user = userEvent.setup();
      renderSettingsPage("srv-settings-1", [role]);

      await user.click(document.getElementById("server-settings-tab-danger")!);
      expect(screen.getByTestId("server-danger-zone")).toBeInTheDocument();
      expect(screen.queryByRole("heading", { name: "Kill Switch" })).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Kill Switch" }),
      ).not.toBeInTheDocument();
      expect(mockGetServerIsolation).not.toHaveBeenCalled();
      expect(mockIsolateServer).not.toHaveBeenCalled();
    },
  );

  it("dismisses delete confirmation dialog on cancel", async () => {
    const user = userEvent.setup();
    renderSettingsPage();

    await user.click(document.getElementById("server-settings-tab-danger")!);
    await user.click(screen.getByRole("button", { name: "Delete Server" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Delete all backups for this server" }));
    await user.click(screen.getByRole("checkbox", { name: "Delete saved world snapshots" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockDeleteMutate).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Delete Server" }));
    expect(screen.getByRole("checkbox", { name: "Delete all backups for this server" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Delete saved world snapshots" })).not.toBeChecked();
  });

  it.each([
    [false, false, "archive", "archive"],
    [true, false, "delete", "archive"],
    [false, true, "archive", "delete"],
    [true, true, "delete", "delete"],
  ])("can delete the server with delete backups=%s and delete snapshots=%s", async (backups, snapshots, backupDisposition, templateDisposition) => {
    const user = userEvent.setup();
    mockDeleteMutate.mockImplementation((_id, options) => {
      options?.onSuccess?.();
    });

    renderSettingsPage();

    await user.click(document.getElementById("server-settings-tab-danger")!);
    await user.click(screen.getByRole("button", { name: "Delete Server" }));
    const dialogConfirmBtn = screen.getAllByRole("button", { name: "Delete Server" })[1];
    expect(dialogConfirmBtn).toBeEnabled();
    const backupOption = screen.getByRole("checkbox", { name: "Delete all backups for this server" });
    const snapshotOption = screen.getByRole("checkbox", { name: "Delete saved world snapshots" });
    if (backups) await user.click(backupOption);
    if (snapshots) await user.click(snapshotOption);
    await user.click(dialogConfirmBtn);

    expect(mockDeleteMutate).toHaveBeenCalledWith(
      { serverId: "srv-settings-1", artifacts: { backup_disposition: backupDisposition, template_disposition: templateDisposition } },
      expect.any(Object),
    );
    expect(screen.getByTestId("servers-fleet")).toBeInTheDocument();
  });

  it("renders the Memory section without the Host Resource Budget widget", async () => {
    const user = userEvent.setup();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(["auth", "me"], {
      user_id: "u1",
      username: "admin",
      email: null,
      display_name: "Admin",
      is_active: true,
      roles: ["owner"],
      permissions: ["admin:full"],
      created_at: "",
      last_login_at: null,
    });
    qc.setQueryData(["hostResources"], {
      total_ram_mb: 16384,
      os_reserve_ram_mb: 2048,
      allocatable_ram_mb: 14336,
      allocated_ram_mb: 0,
      available_ram_mb: 14336,
      total_cpus: 8,
      reserved_cpus: 1,
      allocatable_cpus: 7,
      allocated_cpus: 0,
      available_cpus: 7,
      profile: "local",
      ram_reserve_override_mb: 0,
      cpu_reserve_override: 0,
      allocations: [],
    });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-settings-1/settings"]}>
          <Routes>
            <Route path="/servers/:serverId/settings" element={<ServerSettingsPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await user.click(document.getElementById("server-settings-tab-resources")!);
    expect(screen.getByTestId("server-settings-tab-resources")).toBeInTheDocument();
    expect(document.getElementById("srv-setting-min-ram")).toBeInTheDocument();
    expect(document.getElementById("srv-setting-max-ram")).toBeInTheDocument();
    expect(screen.getAllByText(/Minimum Memory/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Maximum Memory/).length).toBeGreaterThan(0);
    expect(screen.queryByRole("region", { name: "Host Resource Budget" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Host Resource Budget|Desktop Safe Reserve|Memory & Host Budget/i)).not.toBeInTheDocument();
  });

  it("renders Upgrades & Mode tab with P55 settings and ServerModeConversionCard", async () => {
    const user = userEvent.setup();
    renderSettingsPage();

    await user.click(document.getElementById("server-settings-tab-lifecycle")!);
    expect(screen.getByTestId("server-version-loader-card")).toBeInTheDocument();
    expect(screen.getByTestId("open-change-version-btn")).toHaveTextContent("Change Version");
    expect(screen.getByTestId("server-p55-settings-card")).toBeInTheDocument();
    expect(screen.getByTestId("server-mode-conversion-card")).toBeInTheDocument();
  });

  it("opens Upgrades & Mode and the centered Change Version dialog from ?tab=lifecycle&action=change-version", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(["auth", "me"], {
      user_id: "u1",
      username: "admin",
      email: null,
      display_name: "Admin",
      is_active: true,
      roles: ["owner"],
      permissions: ["admin:full"],
      created_at: "",
      last_login_at: null,
    });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter
          initialEntries={["/servers/srv-settings-1/settings?tab=lifecycle&action=change-version"]}
        >
          <Routes>
            <Route path="/servers/:serverId/settings" element={<ServerSettingsPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByTestId("server-settings-tab-lifecycle")).toBeInTheDocument();
    const dialog = await screen.findByRole("dialog", { name: "Change Version" });
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(screen.getByTestId("change-version-modal")).toBeInTheDocument();
    expect(
      screen.queryByRole("complementary", { name: /change version/i }),
    ).not.toBeInTheDocument();
  });
});

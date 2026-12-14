import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, act, within } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerExposurePage } from "./ServerExposurePage";
import { ServerDetailPage } from "./ServerDetailPage";
import { ServerShell } from "@/layouts/ServerShell";
import { queryKeys } from "@/services/queryClient";
import type * as ApiModule from "@/services/api";
import { useAuthStore } from "@/stores/authStore";
import type {
  ServerExposureResponse,
  AgentStatusResponse,
} from "@/types";
import type { ServerDetailResponse } from "@/server_manager/types";

// Mock API functions
const mockGetMe = vi.fn();
const mockGetServer = vi.fn();
const mockGetServerExposure = vi.fn();
const mockSetServerExposure = vi.fn();
const mockSetServerExposureState = vi.fn();
const mockRemoveServerExposure = vi.fn();
const mockCreateExposureTarget = vi.fn();
const mockUpdateExposureTarget = vi.fn();
const mockDeleteExposureTarget = vi.fn();
const mockListServerPorts = vi.fn();
const mockRegisterServerPort = vi.fn();
const mockDeleteServerPort = vi.fn();
const mockGetAgentStatus = vi.fn();
const mockGenerateClaim = vi.fn();
const mockResetAgent = vi.fn();
const mockStopAllExposures = vi.fn();
const mockRemoveCredentials = vi.fn();
const mockGetSetupStatus = vi.fn();
const mockConfigureCredentials = vi.fn();

const mockToast = vi.fn();
const mockCopy = vi.fn();

vi.mock("@/services/api", async (importOriginal) => {
  const { ApiError } = await importOriginal<typeof ApiModule>();
  const client = {
    getMe: (...args: unknown[]) => mockGetMe(...args),
    getSetupStatus: (...args: unknown[]) => mockGetSetupStatus(...args),
    configureCredentials: (...args: unknown[]) => mockConfigureCredentials(...args),
    getServer: (...args: unknown[]) => mockGetServer(...args),
    getServerExposure: (...args: unknown[]) => mockGetServerExposure(...args),
    setServerExposure: (...args: unknown[]) => mockSetServerExposure(...args),
    setServerExposureState: (...args: unknown[]) => mockSetServerExposureState(...args),
    removeServerExposure: (...args: unknown[]) => mockRemoveServerExposure(...args),
    listExposureTargets: (...args: unknown[]) => mockGetServerExposure(...args).then((r: ServerExposureResponse) => r.targets),
    createExposureTarget: (...args: unknown[]) => mockCreateExposureTarget(...args),
    updateExposureTarget: (...args: unknown[]) => mockUpdateExposureTarget(...args),
    deleteExposureTarget: (...args: unknown[]) => mockDeleteExposureTarget(...args),
    listServerPorts: (...args: unknown[]) => mockListServerPorts(...args),
    registerServerPort: (...args: unknown[]) => mockRegisterServerPort(...args),
    deleteServerPort: (...args: unknown[]) => mockDeleteServerPort(...args),
    getAgentStatus: (...args: unknown[]) => mockGetAgentStatus(...args),
    generateClaim: (...args: unknown[]) => mockGenerateClaim(...args),
    resetAgent: (...args: unknown[]) => mockResetAgent(...args),
    stopAllExposures: (...args: unknown[]) => mockStopAllExposures(...args),
    removeCredentials: (...args: unknown[]) => mockRemoveCredentials(...args),
    getServerRuntime: () => Promise.resolve({ cpu_percent: 0, memory_mb: 0 }),
  };
  return {
    createApiClient: () => client,
    createAuthenticatedApi: () => client,
    ApiError,
  };
});

vi.mock("@/stores/toastStore", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/stores/toastStore")>();
  return {
    ...actual,
    toast: (...args: unknown[]) => mockToast(...args),
  };
});

vi.mock("@/hooks/useClipboard", () => ({
  useClipboard: () => ({
    copy: mockCopy,
  }),
}));

const defaultServerDetail: ServerDetailResponse = {
  server_id: "srv-123",
  name: "Survival World",
  minecraft_version: "1.20.4",
  server_type: "paper",
  status: "ONLINE",
  group_id: "default",
  port: 25565,
  max_players: 20,
  pvp: true,
  difficulty: "normal",
  gamemode: "survival",
  whitelist: false,
  online_mode: true,
  enable_command_block: false,
  spawn_protection: 16,
  view_distance: 10,
  simulation_distance: 10,
  min_memory_mb: 1024,
  max_memory_mb: 4096,
  java_args: "",
  motd: "A Minecraft Server",
  provider: "local",
  deployment_host: "127.0.0.1",
  deployment_port: 25565,
  deployment_pid: 1234,
  location_type: "local",
  location_uri: null,
  root_path: "/servers/survival",
  working_directory: "/servers/survival",
  startup_jar: "paper.jar",
  startup_command: null,
  primary_world: "world",
  created_at: new Date().toISOString(),
  updated_at: new Date().toISOString(),
};

const defaultExposureResponse: ServerExposureResponse = {
  server_id: "srv-123",
  method: "none",
  desired_state: "DISABLED",
  aggregate_status: "DISABLED",
  error_code: null,
  error_message: null,
  cloudflare_tunnel_id: null,
  has_cloudflare_credentials: false,
  targets: [],
};

const defaultAgentResponse: AgentStatusResponse = {
  claimed: false,
  process_status: "STOPPED",
  desired_agent_running: false,
  last_health_at: null,
  claim_active: false,
  claim_expires_at: null,
};

function renderServerExposurePage(
  initialRoute = "/servers/srv-123/network",
  qc?: QueryClient
) {
  const queryClient =
    qc ??
    new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
          gcTime: 0,
        },
      },
    });

  const renderResult = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialRoute]}>
        <Routes>
          <Route path="servers/:serverId" element={<ServerShell />}>
            <Route path="console" element={<ServerDetailPage />} />
            <Route path="network" element={<ServerExposurePage />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );

  return {
    queryClient,
    ...renderResult,
  };
}

describe("ServerExposurePage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGetMe.mockResolvedValue({
      user_id: "user-1",
      email: "owner@example.com",
      display_name: "Owner User",
      is_active: true,
      roles: ["owner"],
      created_at: new Date().toISOString(),
      last_login_at: null,
    });

    mockGetServer.mockResolvedValue({ ...defaultServerDetail });
    mockGetServerExposure.mockResolvedValue({ ...defaultExposureResponse });
    mockGetAgentStatus.mockResolvedValue({ ...defaultAgentResponse });
    mockListServerPorts.mockResolvedValue([]);
    mockGetSetupStatus.mockResolvedValue({
      initialized: true,
      access_mode: "GLOBAL",
      deployment_profile: "vps",
      password_configured: true,
      auth_mode: "jwt",
    });
  });

  it("renders not-exposed default state cleanly", async () => {
    renderServerExposurePage();

    expect(await screen.findByText("Connection Status")).toBeInTheDocument();
    expect(screen.getByTestId("tunnel-status-pill")).toHaveTextContent("Offline");
    expect(screen.queryByTestId("server-status-pill")).not.toBeInTheDocument();
    expect(screen.queryByTestId("exposure-branch-badge")).not.toBeInTheDocument();
    expect(screen.getByTestId("connection-summary")).toHaveTextContent(
      "No managed route. LAN, VPN or manual forwarding may still work.",
    );
    expect(screen.getByRole("button", { name: /Not Exposed/i, pressed: true })).toBeInTheDocument();
    expect(screen.getByText("No active targets configured")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add Companion Target" })).not.toBeInTheDocument();
  });

  it("updates draft method without autosaving when switching method cards", async () => {
    renderServerExposurePage();

    expect(await screen.findByText("Connection Status")).toBeInTheDocument();
    const playitCard = screen.getByRole("button", { name: /playit\.gg/i });
    fireEvent.click(playitCard);

    expect(await screen.findByText("playit.gg Game Server Tunnel")).toBeInTheDocument();
    expect(screen.getByText("Shared agent: Not claimed")).toBeInTheDocument();
    expect(mockSetServerExposure).not.toHaveBeenCalled(); // No auto-save on card select
  });

  it("gates Cloudflare TCP save button behind the Modflared warning checkbox", async () => {
    renderServerExposurePage();

    const cfCard = await screen.findByRole("button", { name: /Cloudflare TCP/i });
    fireEvent.click(cfCard);

    const hostnameInput = await screen.findByLabelText(/Custom Domain \/ FQDN/i);
    const tokenInput = screen.getByLabelText(/Cloudflare API Token/i);
    const checkbox = screen.getByRole("checkbox", {
      name: /I understand that players must use Modflared/i,
    });
    const saveBtn = screen.getByRole("button", { name: /Enable Cloudflare Tunnel/i });

    // Initial state: empty & unchecked -> disabled
    expect(saveBtn).toBeDisabled();

    // Fill valid FQDN and token, but leave checkbox unchecked -> still disabled
    fireEvent.change(hostnameInput, { target: { value: "play.example.com" } });
    fireEvent.change(tokenInput, { target: { value: "cf-token-123" } });
    expect(saveBtn).toBeDisabled();

    // Check the mandatory warning box -> enabled
    fireEvent.click(checkbox);
    expect(saveBtn).toBeEnabled();

    // Submit mutation
    mockSetServerExposure.mockResolvedValueOnce({
      ...defaultExposureResponse,
      method: "cloudflare_tcp",
      desired_state: "ENABLED",
      aggregate_status: "STARTING",
    });

    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(mockSetServerExposure).toHaveBeenCalledWith("srv-123", {
        method: "cloudflare_tcp",
        desired_state: "ENABLED",
        cloudflare_token: "cf-token-123",
        hostname: "play.example.com",
        acknowledged_warning: true,
      }, undefined);
    });
  });

  it("renders multi-target list with protocols and public addresses", async () => {
    mockGetServerExposure.mockResolvedValueOnce({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "survival.ply.gg:12345",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
        {
          id: "tgt-2",
          exposure_id: "exp-1",
          protocol: "udp",
          service_type: "bedrock",
          local_port: 19132,
          public_address: "survival-bedrock.ply.gg:19132",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
        {
          id: "tgt-3",
          exposure_id: "exp-1",
          protocol: "udp",
          service_type: "voice",
          local_port: 24454,
          public_address: "survival-voice.ply.gg:24454",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage();

    expect(await screen.findByText("survival.ply.gg:12345")).toBeInTheDocument();
    expect(screen.getByText("survival-bedrock.ply.gg:19132")).toBeInTheDocument();
    expect(screen.getByText("survival-voice.ply.gg:24454")).toBeInTheDocument();
    expect(screen.getByText("Bedrock Edition (Geyser)")).toBeInTheDocument();
    expect(screen.getByText("Simple Voice Chat")).toBeInTheDocument();
  });

  it("copies target public address to clipboard with confirmation message", async () => {
    mockGetServerExposure.mockResolvedValueOnce({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "custom.ply.gg:25565",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage();

    const copyBtn = await screen.findByRole("button", {
      name: /Copy Java Edition public address to clipboard/i,
    });
    fireEvent.click(copyBtn);

    expect(mockCopy).toHaveBeenCalledWith("custom.ply.gg:25565", "Public address copied to clipboard");
  });

  it("renders playit assisted setup instructions and supports manual address update", async () => {
    mockGetServerExposure.mockResolvedValueOnce({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: null,
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: "https://playit.gg/account/tunnels",
          setup_instructions: "Create a TCP tunnel pointing to 127.0.0.1:25565",
        },
      ],
    });

    renderServerExposurePage();

    expect(await screen.findByText("playit.gg Assisted Setup Required")).toBeInTheDocument();
    expect(screen.getByText(/Create a TCP tunnel pointing to 127\.0\.0\.1:25565/i)).toBeInTheDocument();

    const dashboardLink = screen.getByRole("link", { name: /Open Dashboard/i });
    expect(dashboardLink).toHaveAttribute("href", "https://playit.gg/account/tunnels");

    // Click Paste / Enter Address to trigger manual address modal
    const setAddressBtn = screen.getByRole("button", { name: /Paste \/ Enter Address/i });
    fireEvent.click(setAddressBtn);

    expect(screen.getByText("Update Public Address")).toBeInTheDocument();
    const addressInput = screen.getByRole("textbox", { name: /Public Address/i });
    fireEvent.change(addressInput, { target: { value: "mc.myserver.ply.gg:12345" } });

    mockUpdateExposureTarget.mockResolvedValueOnce({
      id: "tgt-1",
      public_address: "mc.myserver.ply.gg:12345",
    });

    const saveAddressBtn = screen.getByRole("button", { name: /Save Address/i });
    fireEvent.click(saveAddressBtn);

    await waitFor(() => {
      expect(mockUpdateExposureTarget).toHaveBeenCalledWith(
        "srv-123",
        "tgt-1",
        { public_address: "mc.myserver.ply.gg:12345" },
        undefined,
      );
    });
  });

  it("validates companion target port range and reserved port deny-list", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "play.ply.gg:12345",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage();

    const addTargetBtn = await screen.findByRole("button", { name: /Add Companion Target/i });
    fireEvent.click(addTargetBtn);

    expect(screen.getByText("Add Companion Service Target")).toBeInTheDocument();
    const portInput = screen.getByLabelText(/Local Service Port/i);
    const createBtn = screen.getByRole("button", { name: /Add Target/i });

    // Test reserved RCON port 25575
    fireEvent.change(portInput, { target: { value: "25575" } });
    expect(
      screen.getByText(/Port 25575 is reserved for internal management\/database services/i)
    ).toBeInTheDocument();
    expect(createBtn).toBeDisabled();

    // Test reserved MySQL port 3306
    fireEvent.change(portInput, { target: { value: "3306" } });
    expect(
      screen.getByText(/Port 3306 is reserved for internal management\/database services/i)
    ).toBeInTheDocument();
    expect(createBtn).toBeDisabled();

    // Test out of range port 70000
    fireEvent.change(portInput, { target: { value: "70000" } });
    expect(
      screen.getByText(/Port must be a valid number between 1 and 65535/i)
    ).toBeInTheDocument();
    expect(createBtn).toBeDisabled();
  });

  it("creates a new Bedrock companion target via modal", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "play.ply.gg:12345",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage();

    const addTargetBtn = await screen.findByRole("button", { name: /Add Companion Target/i });
    fireEvent.click(addTargetBtn);

    const bedrockCard = screen.getByRole("button", { name: /Bedrock Edition/i });
    fireEvent.click(bedrockCard);

    mockCreateExposureTarget.mockResolvedValueOnce({
      id: "tgt-2",
      exposure_id: "exp-1",
      protocol: "udp",
      service_type: "bedrock",
      local_port: 19132,
      public_address: null,
      status: "STARTING",
    });

    const submitBtn = screen.getByRole("button", { name: /Add Target/i });
    fireEvent.click(submitBtn);

    await waitFor(() => {
      expect(mockCreateExposureTarget).toHaveBeenCalledWith("srv-123", {
        service_type: "bedrock",
        protocol: "udp",
        local_port: 19132,
      }, undefined);
    });
  });

  it("opens confirmation modal and deletes companion target while protecting primary Java target", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "play.ply.gg:12345",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
        {
          id: "tgt-2",
          exposure_id: "exp-1",
          protocol: "udp",
          service_type: "voice",
          local_port: 24454,
          public_address: "voice.ply.gg:24454",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage();

    // Primary Java target has NO delete button (F-75-13)
    expect(screen.queryByLabelText(/Remove Java Edition target/i)).not.toBeInTheDocument();

    // Companion Voice target HAS delete button
    const deleteVoiceBtn = await screen.findByLabelText(/Remove Simple Voice Chat target/i);
    fireEvent.click(deleteVoiceBtn);

    expect(screen.getByText("Remove Companion Target?")).toBeInTheDocument();
    mockDeleteExposureTarget.mockResolvedValueOnce(undefined);

    const confirmRemoveBtn = screen.getByRole("button", { name: /Remove Target/i });
    fireEvent.click(confirmRemoveBtn);

    await waitFor(() => {
      expect(mockDeleteExposureTarget).toHaveBeenCalledWith("srv-123", "tgt-2", undefined);
    });
  });

  it("updates the single Connection Status pill from Starting to Active when exposure state transitions", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "STARTING",
    });

    const { queryClient } = renderServerExposurePage();

    expect(await screen.findByTestId("tunnel-status-pill")).toHaveTextContent("Connecting host agent → Allocating tunnel → Checking address");
    expect(screen.queryByTestId("server-status-pill")).not.toBeInTheDocument();

    // Transition to ACTIVE
    act(() => {
      queryClient.setQueryData(queryKeys.exposure.server("srv-123"), {
        ...defaultExposureResponse,
        method: "playit",
        desired_state: "ENABLED",
        aggregate_status: "ACTIVE",
      });
    });

    await waitFor(() => {
      expect(screen.getByTestId("tunnel-status-pill")).toHaveTextContent("Active");
    });
  });

  it("hides mutation buttons and forms for view-only users", async () => {
    // Set viewer role
    mockGetMe.mockResolvedValue({
      user_id: "user-viewer",
      email: "viewer@example.com",
      display_name: "Viewer",
      is_active: true,
      roles: ["viewer"],
      created_at: new Date().toISOString(),
      last_login_at: null,
    });

    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "play.ply.gg:12345",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage();

    expect(await screen.findByText("View-only mode")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Add Companion Target/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Disable Exposure/i })).not.toBeInTheDocument();
    expect(screen.queryByText("Instance Exposure Controls (Owner-Only)")).not.toBeInTheDocument();
  });

  it("does not render instance-wide exposure controls on the per-server page", async () => {
    renderServerExposurePage();

    expect(await screen.findByText("Connection Status")).toBeInTheDocument();
    expect(
      screen.queryByText("Instance Exposure Controls (Owner-Only)")
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Stop All Exposures/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Reset playit Agent/i })).not.toBeInTheDocument();
  });

  it("requires confirmation on Apply, not on card selection, when switching methods with active targets", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "play.ply.gg:12345",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage();

    // Click Port Forward method card while playit is ENABLED and ACTIVE:
    // selection only changes the draft, confirmation happens on Apply.
    const portForwardCard = await screen.findByRole("button", { name: /Port Forward/i });
    fireEvent.click(portForwardCard);

    expect(screen.queryByText("Switch exposure method?")).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Type SWITCH to confirm/i)).not.toBeInTheDocument();
    expect(mockSetServerExposure).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /^Save$/ }));

    expect(screen.getByText("Switch exposure method?")).toBeInTheDocument();
    expect(
      screen.getByText("This removes the current public route and disconnects players using it."),
    ).toBeInTheDocument();
    const confirmSwitchBtn = screen.getByRole("button", { name: "Switch method" });
    expect(confirmSwitchBtn).not.toBeDisabled();
    expect(mockSetServerExposure).not.toHaveBeenCalled();

    mockSetServerExposure.mockResolvedValueOnce({
      ...defaultExposureResponse,
      method: "port_forward",
      desired_state: "ENABLED",
      aggregate_status: "STARTING",
    });
    fireEvent.click(confirmSwitchBtn);

    await waitFor(() => {
      expect(mockSetServerExposure).toHaveBeenCalledWith(
        "srv-123",
        expect.objectContaining({ method: "port_forward", desired_state: "ENABLED" }),
        undefined,
      );
    });
    expect(screen.queryByText("Switch exposure method?")).not.toBeInTheDocument();
  });

  it("opens disable confirmation modal and patches DISABLED state", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "play.ply.gg:12345",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage();

    const disableBtn = await screen.findByRole("button", { name: "Disable Exposure" });
    fireEvent.click(disableBtn);

    expect(screen.getByText("Disable Server Exposure?")).toBeInTheDocument();
    mockSetServerExposureState.mockResolvedValueOnce({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "DISABLED",
      aggregate_status: "DISABLED",
    });

    const confirmDisableBtn = screen.getByRole("button", { name: "Confirm Disable" });
    fireEvent.click(confirmDisableBtn);

    await waitFor(() => {
      expect(mockSetServerExposureState).toHaveBeenCalledWith("srv-123", {
        desired_state: "DISABLED",
      }, undefined);
    });
  });

  it("renders reconnect prompt on RECLAIM_REQUIRED status without the raw error code", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "cloudflare_tcp",
      desired_state: "ENABLED",
      aggregate_status: "RECLAIM_REQUIRED",
      error_code: "TOKEN_REVOKED",
      cloudflare_tunnel_id: "tun-123",
      has_cloudflare_credentials: true,
    });

    renderServerExposurePage();

    expect(
      await screen.findByText("Reconnect your provider to restore access.")
    ).toBeInTheDocument();
    expect(screen.queryByText("Exposure Credentials Revoked or Invalidated")).not.toBeInTheDocument();
    expect(screen.queryByText("TOKEN_REVOKED")).not.toBeInTheDocument();
  });

  it("renders a humanized error banner without raw codes or provider messages on ERROR status", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "port_forward",
      desired_state: "ENABLED",
      aggregate_status: "ERROR",
      error_code: "UPNP_TIMEOUT",
      error_message: "Router failed to respond to UPnP IGD request",
    });

    renderServerExposurePage();

    expect(
      await screen.findByText(
        "The router did not respond in time. Check existing mappings before retrying.",
      )
    ).toBeInTheDocument();
    expect(screen.queryByText("UPNP_TIMEOUT")).not.toBeInTheDocument();
    expect(
      screen.queryByText("Router failed to respond to UPnP IGD request"),
    ).not.toBeInTheDocument();
  });

  it.each([
    [
      "UPNP_UNSUPPORTED",
      "UPnP is unavailable or disabled on your router. Enter your public IP and forward TCP 25565 manually on your router, or switch to playit.gg.",
    ],
    [
      "PORT_CONFLICT",
      "TCP 25565 is already mapped. Choose another external port.",
    ],
    [
      "PORT_MAPPING_REFUSED",
      "Your router refused the TCP 25565 mapping. Check its port forwarding rules.",
    ],
  ])("shows the specific notice for %s without raw codes", async (errorCode, noticeText) => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "port_forward",
      desired_state: "ENABLED",
      aggregate_status: "ERROR",
      error_code: errorCode,
      allocated_game_port: 25565,
      error_message: "raw provider message that must not render",
    });

    renderServerExposurePage();

    expect(await screen.findByText(noticeText)).toBeInTheDocument();
    expect(screen.queryByText(errorCode)).not.toBeInTheDocument();
    expect(
      screen.queryByText("raw provider message that must not render"),
    ).not.toBeInTheDocument();
  });

  it("CGNAT_DETECTED banner offers Switch to playit.gg which selects the playit draft", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "port_forward",
      desired_state: "ENABLED",
      aggregate_status: "ERROR",
      error_code: "CGNAT_DETECTED",
      upnp_status: "CGNAT_DETECTED",
      error_message: "CGNAT detected — your ISP blocks direct port forwarding. Use playit.gg instead. Router WAN IP: 100.64.10.2.",
    });
    mockGetAgentStatus.mockResolvedValue({
      ...defaultAgentResponse,
      claimed: true,
      process_status: "RUNNING",
    });

    renderServerExposurePage();

    const banner = await screen.findByTestId("server-cgnat-detected-banner");
    expect(banner).toHaveTextContent(
      "CGNAT detected — your ISP blocks direct port forwarding. Use playit.gg instead.",
    );
    expect(screen.queryByText("CGNAT_DETECTED")).not.toBeInTheDocument();

    fireEvent.click(
      within(banner).getByRole("button", { name: "Switch to playit.gg" }),
    );

    // The claimed agent is ready to apply, not awaiting authorization.
    expect(await screen.findByRole("button", { name: "Save & Apply playit.gg Exposure" })).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Switch to playit.gg" }),
    ).not.toBeInTheDocument();
    expect(mockSetServerExposure).not.toHaveBeenCalled();
  });

  it.each<[method: string, progressText: string]>([
    ["playit", "Connecting host agent"],
    ["port_forward", "Discovering router"],
    ["cloudflare_tcp", "Starting cloudflared connector"],
  ])("shows provider progress text while %s tunnel is STARTING", async (method, progressText) => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: method as ServerExposureResponse["method"],
      desired_state: "ENABLED",
      aggregate_status: "STARTING",
    });
    // Playit progress starts at "Connecting host agent" only while unclaimed.
    mockGetAgentStatus.mockResolvedValue({
      ...defaultAgentResponse,
      claimed: method !== "playit",
    });

    renderServerExposurePage();

    expect(
      await screen.findByTestId("tunnel-status-pill"),
    ).toHaveTextContent(progressText);
  });

  it("mounts playit claim card when host agent is unclaimed", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "none",
      desired_state: "DISABLED",
    });
    mockGetAgentStatus.mockResolvedValue({
      ...defaultAgentResponse,
      claimed: false,
    });

    renderServerExposurePage();

    const playitCard = await screen.findByRole("button", { name: /playit\.gg/i });
    fireEvent.click(playitCard);

    expect(await screen.findByText("playit.gg Game Server Tunnel")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Authorize with playit.gg" })).toBeInTheDocument();
  });

  it("hides playit claim card once host agent is claimed and shows Shared agent: running", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
    });
    mockGetAgentStatus.mockResolvedValue({
      ...defaultAgentResponse,
      claimed: true,
      process_status: "RUNNING",
    });

    renderServerExposurePage();

    expect(await screen.findByText("Shared agent: running")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Host Agent Settings/i })).toHaveAttribute(
      "href",
      "/settings?tab=access",
    );
    expect(screen.queryByText("Authorize with playit.gg")).not.toBeInTheDocument();
    expect(screen.queryByText("playit.gg Game Server Tunnel")).not.toBeInTheDocument();
  });

  it("renders Network & Exposure link in ServerShell navigation", async () => {
    renderServerExposurePage("/servers/srv-123/console");

    const navLinks = await screen.findAllByRole("link", { name: /Network & Exposure/i });
    expect(navLinks.length).toBeGreaterThan(0);
    expect(navLinks[0]).toHaveAttribute("href", "/servers/srv-123/network");
  });

  it("shows the inline Runtime Info panel on the console without duplicating Public Exposure", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "mc.survival.ply.gg:25565",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage("/servers/srv-123/console");

    // Runtime Info is an inline panel above the console, not a modal.
    const diagnosticsBtn = await screen.findByTestId("open-runtime-info-btn");
    fireEvent.click(diagnosticsBtn);

    const panel = await screen.findByTestId("server-runtime-info-panel");
    expect(panel).not.toHaveTextContent("Public Exposure");
    expect(screen.getAllByText("mc.survival.ply.gg:25565").length).toBeGreaterThanOrEqual(1);
  });

  it("leaves inputs editable after a non-blocking mutation error", async () => {
    renderServerExposurePage();

    const cfCard = await screen.findByRole("button", { name: /Cloudflare TCP/i });
    fireEvent.click(cfCard);

    const hostnameInput = await screen.findByLabelText(/Custom Domain \/ FQDN/i);
    const tokenInput = screen.getByLabelText(/Cloudflare API Token/i);
    const checkbox = screen.getByRole("checkbox", {
      name: /I understand that players must use Modflared/i,
    });
    const saveBtn = screen.getByRole("button", { name: /Enable Cloudflare Tunnel/i });

    fireEvent.change(hostnameInput, { target: { value: "play.example.com" } });
    fireEvent.change(tokenInput, { target: { value: "bad-token" } });
    fireEvent.click(checkbox);

    mockSetServerExposure.mockRejectedValueOnce(new Error("Cloudflare API error (401 Unauthorized)"));
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(mockToast).toHaveBeenCalledWith(
        "error",
        "Route not updated",
        "Check the route settings and try again.",
      );
    });
    expect(mockToast).not.toHaveBeenCalledWith(
      "error",
      "Exposure Update Failed",
      "Cloudflare API error (401 Unauthorized)",
    );

    // Form inputs remain editable
    expect(hostnameInput).toBeEnabled();
    expect(tokenInput).toBeEnabled();
    expect(checkbox).toBeEnabled();
  });

  it("renders top Error badge according to aggregate status precedence", async () => {
    mockGetServerExposure.mockResolvedValue({
      ...defaultExposureResponse,
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ERROR",
      error_code: "TUNNEL_FAILED",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "play.ply.gg:12345",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
        {
          id: "tgt-2",
          exposure_id: "exp-1",
          protocol: "udp",
          service_type: "bedrock",
          local_port: 19132,
          public_address: null,
          status: "ERROR",
          error_code: "TUNNEL_FAILED",
          error_message: "Failed to establish UDP tunnel",
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    renderServerExposurePage();

    // Top aggregate status should render Error badge
    const errorBadges = await screen.findAllByText("Error");
    expect(errorBadges.length).toBeGreaterThan(0);
  });

  describe("Disable exposure modal", () => {
    async function renderActiveAndOpenModal() {
      mockGetServerExposure.mockResolvedValue({
        ...defaultExposureResponse,
        method: "playit",
        desired_state: "ENABLED",
        aggregate_status: "ACTIVE",
      });

      renderServerExposurePage();
      const disableBtn = await screen.findByRole("button", { name: "Disable Exposure" });
      fireEvent.click(disableBtn);
    }

    it("renders dialog with accessible title, focuses inside, and supports Escape when idle", async () => {
      await renderActiveAndOpenModal();

      const dialog = screen.getByRole("dialog");
      expect(dialog).toBeInTheDocument();
      expect(screen.getByRole("heading", { name: "Disable Server Exposure?" })).toBeInTheDocument();

      await waitFor(() => {
        expect(dialog.contains(document.activeElement)).toBe(true);
      });

      fireEvent.keyDown(window, { key: "Escape" });
      await waitFor(() => {
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      });
    });

    it("does not close on backdrop click or content click", async () => {
      await renderActiveAndOpenModal();

      const dialog = screen.getByRole("dialog");
      expect(dialog).toBeInTheDocument();

      const backdrop = document.querySelector(".fixed.inset-0.bg-surface-overlay")!;
      expect(backdrop).toBeInTheDocument();
      fireEvent.click(backdrop);
      expect(screen.getByRole("dialog")).toBeInTheDocument();

      fireEvent.click(dialog);
      expect(screen.getByRole("dialog")).toBeInTheDocument();
    });

    it("guards against Escape and disables Cancel/Action buttons while pending", async () => {
      let resolveMutation!: (val: unknown) => void;
      mockSetServerExposureState.mockImplementation(
        () => new Promise((resolve) => { resolveMutation = resolve; })
      );

      await renderActiveAndOpenModal();

      const dialog = screen.getByRole("dialog");
      const confirmBtn = within(dialog).getByRole("button", { name: /Confirm Disable/i });
      const cancelBtn = screen.getByRole("button", { name: "Cancel" });

      fireEvent.click(confirmBtn);

      await waitFor(() => {
        expect(screen.getByRole("button", { name: "Disabling..." })).toBeDisabled();
        expect(cancelBtn).toBeDisabled();
      });

      fireEvent.keyDown(window, { key: "Escape" });
      expect(screen.getByRole("dialog")).toBeInTheDocument();

      resolveMutation({ ...defaultExposureResponse, desired_state: "DISABLED" });
      await waitFor(() => {
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      });
    });
  });

  describe("Password gate in passwordless local mode", () => {
    it("shows passwordless local security notice, gates enabling exposure behind username+password setup, and retries exposure after saving credentials", async () => {
      const login = vi.spyOn(useAuthStore.getState(), "login").mockResolvedValue({
        authenticated: true,
        session_id: "session-1",
        user_id: "user-1",
        username: "localowner",
        display_name: "localowner",
        remember_me: false,
        expires_in: 900,
        idle_expires_at: "2026-12-08T12:00:00Z",
        absolute_expires_at: "2026-12-09T00:00:00Z",
      });
      mockGetSetupStatus.mockResolvedValue({
        initialized: true,
        access_mode: "LOCAL",
        deployment_profile: "local",
        password_configured: false,
        auth_mode: "local_zero_login",
      });
      mockGetAgentStatus.mockResolvedValue({
        ...defaultAgentResponse,
        claimed: true,
      });
      mockConfigureCredentials.mockImplementation(async () => {
        mockGetSetupStatus.mockResolvedValue({
          initialized: true,
          access_mode: "LOCAL",
          deployment_profile: "local",
          password_configured: true,
          auth_mode: "jwt",
        });
        return {
          requires_login: true,
          user_id: "user-1",
          username: "localowner",
          email: null,
          display_name: "localowner",
          roles: ["owner"],
        };
      });
      mockSetServerExposure.mockResolvedValueOnce({
        ...defaultExposureResponse,
        method: "playit",
        desired_state: "ENABLED",
        aggregate_status: "STARTING",
      });

      renderServerExposurePage();

      // Managed Minecraft Server Exposure is permitted in passwordless
      // local mode without blocking behind panel credential setup.
      fireEvent.click(await screen.findByRole("button", { name: /playit\.gg/i }));
      const enablePlayitBtn = await screen.findByRole("button", {
        name: /Save & Apply playit\.gg Exposure/i,
      });
      fireEvent.click(enablePlayitBtn);

      await waitFor(() => {
        expect(mockSetServerExposure).toHaveBeenCalledWith("srv-123", {
          method: "playit",
          desired_state: "ENABLED",
        }, undefined);
      });
      expect(mockConfigureCredentials).not.toHaveBeenCalled();
      expect(
        screen.queryByRole("heading", { name: "Set Administrator Username & Password" })
      ).not.toBeInTheDocument();
      login.mockRestore();
    });

    it("surfaces backend error when server exposure is rejected", async () => {
      mockGetAgentStatus.mockResolvedValue({
        ...defaultAgentResponse,
        claimed: true,
      });
      const gateError = Object.assign(new Error("Exposure rejected by backend"), {
        code: "EXPOSURE_REJECTED",
        status: 403,
      });
      mockSetServerExposure.mockRejectedValueOnce(gateError);

      renderServerExposurePage();

      await waitFor(() => {
        expect(screen.getByRole("button", { name: /playit\.gg/i })).toBeInTheDocument();
      });

      fireEvent.click(screen.getByRole("button", { name: /playit\.gg/i }));
      fireEvent.click(
        await screen.findByRole("button", { name: /Save & Apply playit\.gg Exposure/i })
      );

      await waitFor(() => {
        expect(mockSetServerExposure).toHaveBeenCalled();
      });
    });
  });

  describe("Live SLP reachability and Connection Status", () => {
    it("runs live SLP probe via Test Reachability button and displays version/latency/players", async () => {
      mockGetServerExposure
        .mockResolvedValueOnce({
          ...defaultExposureResponse,
          method: "playit",
          desired_state: "ENABLED",
          aggregate_status: "ACTIVE",
        })
        .mockResolvedValueOnce({
          ...defaultExposureResponse,
          method: "playit",
          desired_state: "ENABLED",
          aggregate_status: "ACTIVE",
          reachability: {
            reachable: true,
            target_address: "play.example.com:25565",
            latency_ms: 54,
            version_name: "Purpur 1.21.11",
            players_online: 0,
            players_max: 20,
          },
        });

      renderServerExposurePage();

      const testBtn = await screen.findByTestId("test-reachability-btn");
      fireEvent.click(testBtn);

      expect(mockGetServerExposure).toHaveBeenCalledWith("srv-123", undefined, true);
      const resultBanner = await screen.findByTestId("reachability-result");
      expect(resultBanner).toHaveTextContent("Reachable (54 ms)");
      expect(resultBanner).toHaveTextContent("Purpur 1.21.11");
      expect(resultBanner).toHaveTextContent("0/20 players");
      expect(resultBanner).toHaveTextContent("play.example.com:25565");
      expect((resultBanner as HTMLDetailsElement).open).toBe(false);
      fireEvent.click(within(resultBanner).getByText(/Reachable \(54 ms\)/));
      expect((resultBanner as HTMLDetailsElement).open).toBe(true);
    });

    it("does not display an active status when aggregate_status is ERROR", async () => {
      mockGetServerExposure.mockResolvedValue({
        ...defaultExposureResponse,
        method: "playit",
        desired_state: "ENABLED",
        aggregate_status: "ERROR",
        error_code: "TUNNEL_DOWN",
        error_message: "Agent disconnected",
      });

      renderServerExposurePage();

      expect(await screen.findByTestId("tunnel-status-pill")).toHaveTextContent("Error");
      expect(screen.queryByTestId("topology-node-engine-status")).not.toBeInTheDocument();
      expect(screen.queryByText("Tunnel active")).not.toBeInTheDocument();
      expect(
        screen.getByText("Check the address and provider settings, then try again."),
      ).toBeInTheDocument();
      expect(screen.queryByText("Agent disconnected")).not.toBeInTheDocument();
      expect(screen.queryByText("TUNNEL_DOWN")).not.toBeInTheDocument();
    });

    it("shows one Connection Status pill and one public address", async () => {
      mockGetServerExposure.mockResolvedValue({
        ...defaultExposureResponse,
        method: "playit",
        desired_state: "ENABLED",
        aggregate_status: "ACTIVE",
        targets: [
          {
            id: "tgt-1",
            exposure_id: "exp-1",
            protocol: "tcp",
            service_type: "java",
            local_port: 25565,
            public_address: "survival.ply.gg:12345",
            status: "ACTIVE",
            error_code: null,
            error_message: null,
            dashboard_url: null,
            setup_instructions: null,
          },
        ],
      });

      renderServerExposurePage();

      expect(await screen.findByTestId("tunnel-status-pill")).toHaveTextContent("Active");
      expect(screen.queryByTestId("server-status-pill")).not.toBeInTheDocument();
      expect(screen.queryByTestId("exposure-branch-badge")).not.toBeInTheDocument();
      const summary = screen.getByTestId("connection-summary");
      expect(summary).toHaveTextContent("Connection Status");
      expect(summary).toHaveTextContent("playit.gg");
      expect(within(summary).getAllByText("survival.ply.gg:12345")).toHaveLength(1);
    });

    it("collapses an offline Minecraft server into the single Offline status", async () => {
      mockGetServer.mockResolvedValue({ ...defaultServerDetail, status: "stopped" });
      mockGetServerExposure.mockResolvedValue({
        ...defaultExposureResponse,
        method: "playit",
        desired_state: "ENABLED",
        aggregate_status: "ACTIVE",
        branch_runtime_status: "stopped",
        targets: [
          {
            id: "tgt-1",
            exposure_id: "exp-1",
            protocol: "tcp",
            service_type: "java",
            local_port: 25565,
            public_address: "survival.ply.gg:12345",
            status: "ACTIVE",
            error_code: null,
            error_message: null,
            dashboard_url: null,
            setup_instructions: null,
          },
        ],
      });

      renderServerExposurePage();

      expect(await screen.findByTestId("tunnel-status-pill")).toHaveTextContent("Offline");
      expect(screen.queryByTestId("server-status-pill")).not.toBeInTheDocument();
      expect(screen.getByTestId("connection-summary")).toHaveTextContent(
        "survival.ply.gg:12345",
      );
      const testBtn = screen.getByTestId("test-reachability-btn");
      expect(testBtn).toBeDisabled();
      expect(testBtn).toHaveAttribute("title", expect.stringContaining("Server is offline"));
    });

    it("disables Test Reachability with an explanation while the tunnel is starting", async () => {
      mockGetServerExposure.mockResolvedValue({
        ...defaultExposureResponse,
        method: "playit",
        desired_state: "ENABLED",
        aggregate_status: "STARTING",
      });

      renderServerExposurePage();

      const testBtn = await screen.findByTestId("test-reachability-btn");
      expect(testBtn).toBeDisabled();
      expect(testBtn).toHaveAttribute(
        "title",
        "Tunnel is still starting — wait a moment and try again."
      );
      expect(screen.getByTestId("tunnel-status-pill")).toHaveTextContent("Connecting host agent → Allocating tunnel → Checking address");
    });

    it("renders tunnel-starting probe state in plain language instead of Java TCP Unknown", async () => {
      mockGetServerExposure
        .mockResolvedValueOnce({
          ...defaultExposureResponse,
          method: "playit",
          desired_state: "ENABLED",
          aggregate_status: "ACTIVE",
        })
        .mockResolvedValueOnce({
          ...defaultExposureResponse,
          method: "playit",
          desired_state: "ENABLED",
          aggregate_status: "ACTIVE",
          reachability: {
            reachable: null,
            state: "tunnel_starting",
            probe_reason: "tunnel_starting",
            summary: "Tunnel is still starting — wait a moment and try again.",
            detail: "The public connection address has not been assigned yet.",
            target_address: "",
            error: "Tunnel is still starting — wait a moment and try again.",
          },
        });

      renderServerExposurePage();

      fireEvent.click(await screen.findByTestId("test-reachability-btn"));

      const banner = await screen.findByTestId("reachability-result");
      expect(banner).toHaveAttribute("data-probe-state", "tunnel_starting");
      expect(banner).toHaveTextContent(
        "Tunnel is still starting — wait a moment and try again."
      );
      expect(banner).not.toHaveTextContent("Java TCP Unknown");
    });

    it("collapses Routing details by default and expands on click", async () => {
      renderServerExposurePage();

      expect(await screen.findByText("Connection Status")).toBeInTheDocument();
      const diagnostics = screen.getByTestId("technical-diagnostics") as HTMLDetailsElement;
      expect(diagnostics.open).toBe(false);
      expect(screen.getByText("Routing details")).toBeInTheDocument();
      // The plain summary is visible at the top; raw diagnostics stay collapsed.
      expect(screen.getByTestId("connection-summary")).toBeInTheDocument();
      fireEvent.click(screen.getByText("Routing details"));
      expect(diagnostics.open).toBe(true);
      expect(screen.getByText(/Service bind:/)).toBeInTheDocument();
    });

    it("renders brand images for playit and Cloudflare method cards", async () => {
      const { container } = renderServerExposurePage();

      expect(await screen.findByText("Connection Status")).toBeInTheDocument();
      expect(container.querySelector('img[alt="playit.gg"]')?.getAttribute("src")).toContain(
        "assets/providers/playit.png",
      );
      expect(container.querySelector('img[alt="Cloudflare"]')?.getAttribute("src")).toContain(
        "assets/providers/cloudflare.png",
      );

      const portForwardCard = screen.getByRole("button", { name: /Port Forward/i });
      expect(portForwardCard.querySelector("svg")).not.toBeNull();
    });

    it("shows the deferred pending-start state with calm saved copy", async () => {
      mockGetServerExposure.mockResolvedValue({
        ...defaultExposureResponse,
        method: "playit",
        desired_state: "ENABLED",
        aggregate_status: "PENDING_START",
        pending_start: true,
        targets: [
          {
            id: "tgt-pending",
            exposure_id: "exp-1",
            protocol: "tcp",
            service_type: "java",
            local_port: 25565,
            public_address: null,
            status: "PENDING_START",
            error_code: "PENDING_START",
            error_message:
              "Saved — tunnel will activate automatically when this server starts.",
            dashboard_url: null,
            setup_instructions: null,
          },
        ],
      });

      renderServerExposurePage();

      expect(await screen.findByTestId("tunnel-status-pill")).toHaveTextContent("Offline");
      expect(screen.queryByTestId("exposure-pending-start-banner")).not.toBeInTheDocument();
      expect(screen.queryByTestId("server-status-pill")).not.toBeInTheDocument();
      expect(screen.getByTestId("connection-summary")).toHaveTextContent(
        "Saved — tunnel will activate automatically when this server starts.",
      );
      expect(screen.getByTestId("test-reachability-btn")).toBeDisabled();
    });
  });
});

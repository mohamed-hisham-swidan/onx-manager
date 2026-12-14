import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { PluginListPage, parsePluginMetadata } from "./PluginListPage";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useLastUsedServerStore } from "@/stores/lastUsedServerStore";
import { toast } from "@/stores/toastStore";
import type { PluginResponse } from "@/types";

const mockNavigate = vi.fn();
const mockResolveAddonConfig = vi.fn();

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>("react-router-dom");
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

const mockPlugins: PluginResponse[] = [
  {
    plugin_id: "plg-1",
    server_id: "srv-1",
    name: "Essentials",
    version: "2.0.0",
    description: "Essential commands",
    author: "dev",
    status: "enabled",
    dependencies: [],
    installed_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:00:00Z",
    source: "modrinth",
    filename: "Essentials-2.0.0.jar",
    external_url: "https://modrinth.com/plugin/essentials",
  },
  {
    plugin_id: "plg-2",
    server_id: "srv-1",
    name: "WorldGuard",
    version: "1.0.0",
    description: "World protection",
    author: "dev",
    status: "disabled",
    dependencies: [],
    installed_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:00:00Z",
    source: "detected",
    filename: "WorldGuard-1.0.0.jar",
  },
  {
    plugin_id: "plg-3",
    server_id: "srv-1",
    name: "ManualPlugin",
    version: "3.1.0",
    description: "",
    author: "",
    status: "installed",
    dependencies: [],
    installed_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:00:00Z",
    source: "manual",
    filename: null,
  },
];

let mockPluginsData: PluginResponse[] = mockPlugins;
let mockIsLoading = false;
let mockError: Error | null = null;
const mockUploadPluginMutateAsync = vi.fn();
const mockUninstallMutate = vi.fn();
const mockEnableMutate = vi.fn();
const mockDisableMutate = vi.fn();

vi.mock("@/stores/toastStore", () => ({
  toast: vi.fn(),
  useToastStore: vi.fn(() => ({ toasts: [], dismiss: vi.fn() })),
}));

vi.mock("@/services/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/api")>();
  const client = actual.createApiClient("http://localhost:8000");
  return {
    ...actual,
    createAuthenticatedApi: () => ({ ...client, resolveAddonConfig: mockResolveAddonConfig }),
  };
});

vi.mock("@/server_manager/hooks/useServers", () => ({
  useServersList: vi.fn(() => ({
    data: [{ server_id: "srv-1", name: "Test Server", server_type: "paper" }],
  })),
}));

vi.mock("@/server_manager/hooks/usePlugins", () => ({
  usePluginsList: vi.fn(() => ({
    data: mockPluginsData,
    isLoading: mockIsLoading,
    error: mockError,
  })),
  useEnablePlugin: vi.fn(() => ({ mutate: mockEnableMutate, isPending: false })),
  useDisablePlugin: vi.fn(() => ({ mutate: mockDisableMutate, isPending: false })),
  useUninstallPlugin: vi.fn(() => ({ mutate: mockUninstallMutate, isPending: false })),
  useUploadPluginOrMod: vi.fn(() => ({
    mutateAsync: mockUploadPluginMutateAsync,
    isPending: false,
  })),
}));

function renderPage() {
  const qc = new QueryClient();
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
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <PluginListPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function selectServer() {
  fireEvent.change(screen.getByLabelText("Choose a server"), { target: { value: "srv-1" } });
}

describe("PluginListPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPluginsData = mockPlugins;
    mockIsLoading = false;
    mockError = null;
    mockUploadPluginMutateAsync.mockResolvedValue({
      plugin_id: "plg-new",
      name: "DroppedPlugin",
      version: "1.0.0",
    });
    mockResolveAddonConfig.mockResolvedValue({
      status: "found",
      path: "plugins/Essentials",
      file: null,
      highlight: null,
      imported_files: 0,
      message: null,
    });
    useLastUsedServerStore.setState({ lastUsedServerId: "" });
    localStorage.removeItem("onx_last_used_server");
    localStorage.removeItem("onx_plugins_view_mode");
  });

  it("renders page header", () => {
    renderPage();
    expect(screen.getByRole("heading", { name: "Plugins" })).toBeInTheDocument();
  });

  it("shows empty state when no server selected", () => {
    renderPage();
    expect(screen.getByText("Select a server")).toBeInTheDocument();
  });

  it("hides marketplace browsing until a server is selected", () => {
    renderPage();
    expect(screen.queryByRole("button", { name: "Browse Marketplace" })).not.toBeInTheDocument();
    selectServer();
    expect(screen.getByRole("button", { name: "Browse Marketplace" })).toBeInTheDocument();
  });

  it("renders plugin cards by default after selecting a server", () => {
    renderPage();
    selectServer();
    const cards = within(screen.getByRole("list", { name: "Installed plugins" }));
    expect(screen.queryByRole("table", { name: "Installed plugins" })).not.toBeInTheDocument();
    expect(cards.getByRole("heading", { name: "Essentials" })).toBeInTheDocument();
    expect(cards.getByRole("heading", { name: "WorldGuard" })).toBeInTheDocument();
    // State is communicated by the toggle switch, not a raw status pill
    expect(screen.queryByText("enabled")).not.toBeInTheDocument();
    expect(screen.queryByText("disabled")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Disable Essentials")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByLabelText("Enable WorldGuard")).toHaveAttribute("aria-checked", "false");
  });

  it("renders filename for modrinth plugins without a source badge", () => {
    renderPage();
    selectServer();
    expect(screen.getByText("Essentials-2.0.0.jar")).toBeInTheDocument();
    expect(screen.queryByText("Marketplace")).not.toBeInTheDocument();
  });

  it("renders filename for on-disk plugins without a detected pill", () => {
    renderPage();
    selectServer();
    expect(screen.queryByText("Detected on disk")).not.toBeInTheDocument();
    expect(screen.getByText("WorldGuard-1.0.0.jar")).toBeInTheDocument();
  });

  it("renders legacy manual plugin cards without a Manual pill", () => {
    renderPage();
    selectServer();
    expect(screen.getByText("ManualPlugin")).toBeInTheDocument();
    expect(screen.queryByText("Manual")).not.toBeInTheDocument();
  });

  it("shows enable/disable and uninstall actions", () => {
    renderPage();
    selectServer();
    expect(screen.getByLabelText("Disable Essentials")).toBeInTheDocument();
    expect(screen.getByLabelText("Enable WorldGuard")).toBeInTheDocument();
    expect(screen.getByLabelText("Disable ManualPlugin")).toBeInTheDocument();
    expect(screen.getAllByLabelText(/Uninstall/)).toHaveLength(3);
  });

  it("treats freshly installed plugins (status=installed, is_disabled_on_disk=false) as enabled by default", () => {
    mockPluginsData = [
      {
        plugin_id: "plg-new",
        server_id: "srv-1",
        name: "VeinMiner",
        version: "2.14.0",
        description: "",
        author: "Mirr",
        status: "installed",
        is_disabled_on_disk: false,
        dependencies: [],
        installed_at: "2024-01-01T00:00:00Z",
        updated_at: "2024-01-01T00:00:00Z",
        source: "modrinth",
        filename: "veinminer.jar",
      },
    ];
    renderPage();
    selectServer();
    const toggle = screen.getByRole("switch", { name: "Disable VeinMiner" });
    expect(toggle).toHaveAttribute("aria-checked", "true");
  });

  it("shows loading state", () => {
    mockIsLoading = true;
    renderPage();
    selectServer();
    expect(document.querySelector(".animate-pulse")).toBeInTheDocument();
  });

  it("shows error state", () => {
    mockError = new Error("Load failed");
    renderPage();
    selectServer();
    expect(screen.getByText("Load failed")).toBeInTheDocument();
  });

  it("shows empty state when server has no plugins", () => {
    mockPluginsData = [];
    renderPage();
    selectServer();
    expect(screen.getByText("No plugins installed")).toBeInTheDocument();
  });

  it.each(["Cards", "List"])("uses inline two-click Sure? confirmation to uninstall in %s", (view) => {
    renderPage();
    selectServer();
    if (view === "List") fireEvent.click(screen.getByRole("button", { name: "Compact list view" }));
    const uninstallBtn = screen.getByLabelText("Uninstall Essentials");
    fireEvent.click(uninstallBtn);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(uninstallBtn).toHaveTextContent("Sure?");
    expect(mockUninstallMutate).not.toHaveBeenCalled();

    fireEvent.click(uninstallBtn);
    expect(mockUninstallMutate).toHaveBeenCalledWith("plg-1", expect.any(Object));
  });

  it("navigates to the marketplace from the action bar", () => {
    renderPage();
    selectServer();
    mockNavigate.mockReset();
    fireEvent.click(screen.getByRole("button", { name: "Browse Marketplace" }));
    expect(mockNavigate).toHaveBeenCalledWith("/marketplace?server=srv-1");
  });

  it("starts empty when there is no last used server saved yet", () => {
    renderPage();
    expect(screen.getByLabelText("Choose a server")).toHaveValue("");
    expect(screen.getByText("Select a server")).toBeInTheDocument();
  });

  it("pre-fills the server select from the last used server", () => {
    useLastUsedServerStore.setState({ lastUsedServerId: "srv-1" });
    renderPage();
    expect(screen.getByLabelText("Choose a server")).toHaveValue("srv-1");
    expect(screen.getByText("Essentials")).toBeInTheDocument();
  });

  it("hides server select dropdown when route serverId is present", () => {
    const qc = new QueryClient();
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-1/plugins"]}>
          <Routes>
            <Route path="/servers/:serverId/plugins" element={<PluginListPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.queryByLabelText("Choose a server")).not.toBeInTheDocument();
    expect(screen.getByText("Essentials")).toBeInTheDocument();
  });

  it("shows server select dropdown when route serverId is absent", () => {
    renderPage();
    expect(screen.getByLabelText("Choose a server")).toBeInTheDocument();
  });

  describe("parsePluginMetadata helper", () => {
    it("parses semver plugin name and jar filename into clean title and version", () => {
      const meta = parsePluginMetadata({
        plugin_id: "plg-via",
        server_id: "srv-1",
        name: "5.12.2",
        filename: "ViaVersion-5.12.2.jar",
        version: "5.12.2",
        description: "",
        author: "",
        status: "enabled",
        dependencies: [],
        installed_at: "",
        updated_at: "",
      });
      expect(meta.title).toBe("ViaVersion");
      expect(meta.version).toBe("5.12.2");
      expect(meta.author).toBe("");
    });

    it("parses hyphenated package filename like veinminer-paper-2.12.3.jar", () => {
      const meta = parsePluginMetadata({
        plugin_id: "plg-vein",
        server_id: "srv-1",
        name: "veinminer-paper-2.12.3.jar",
        filename: "veinminer-paper-2.12.3.jar",
        version: "",
        description: "",
        author: "",
        status: "enabled",
        dependencies: [],
        installed_at: "",
        updated_at: "",
      });
      expect(meta.title).toBe("VeinMiner Paper");
      expect(meta.version).toBe("2.12.3");
      expect(meta.author).toBe("");
      expect(meta.loaders).not.toContain("Bukkit");
    });

    it("preserves established human plugin names like WorldEdit and EssentialsX", () => {
      const meta = parsePluginMetadata({
        plugin_id: "plg-we",
        server_id: "srv-1",
        name: "WorldEdit",
        filename: "worldedit-bukkit-7.3.0.jar",
        version: "7.3.0",
        description: "",
        author: "EngineHub",
        status: "enabled",
        dependencies: [],
        installed_at: "",
        updated_at: "",
      });
      expect(meta.title).toBe("WorldEdit");
      expect(meta.version).toBe("7.3.0");
      expect(meta.author).toBe("EngineHub");
    });

    it("never displays a bare semver as the primary title", () => {
      const meta = parsePluginMetadata({
        plugin_id: "plg-bare",
        server_id: "srv-1",
        name: "1.2.3",
        filename: null,
        version: "1.2.3",
        description: "",
        author: "",
        status: "enabled",
        dependencies: [],
        installed_at: "",
        updated_at: "",
      });
      expect(meta.title).not.toBe("1.2.3");
      expect(meta.title).toBe("Plugin 1.2.3");
    });
  });

  describe("PluginListPage cards grid and metadata UI", () => {
    it("renders ViaVersion title instead of bare version when backend returns semver name", () => {
      mockPluginsData = [
        {
          plugin_id: "plg-via",
          server_id: "srv-1",
          name: "5.12.2",
          filename: "ViaVersion-5.12.2.jar",
          version: "5.12.2",
          description: "Allows newer clients to connect",
          author: "",
          status: "enabled",
          dependencies: [],
          installed_at: "2024-01-01T00:00:00Z",
          updated_at: "2024-01-01T00:00:00Z",
          source: "detected",
          external_url: "https://modrinth.com/plugin/viaversion",
        },
      ];
      renderPage();
      selectServer();

      expect(screen.getByText("ViaVersion")).toBeInTheDocument();
      expect(screen.getByText("v5.12.2")).toBeInTheDocument();
      expect(screen.queryByText("Local .jar / Modrinth")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Config" })).toBeInTheDocument();
    });

    it("switches to List, restores it on return, and switches back to Cards", () => {
      const { unmount } = renderPage();
      selectServer();
      expect(screen.getByRole("button", { name: "Grid card view" })).toHaveAttribute("aria-pressed", "true");

      fireEvent.click(screen.getByRole("button", { name: "Compact list view" }));
      const list = within(screen.getByRole("table", { name: "Installed plugins" }));
      expect(list.getByText("Essentials")).toBeInTheDocument();
      expect(list.getByText("v2.0.0")).toBeInTheDocument();
      unmount();

      renderPage();
      selectServer();
      expect(screen.getByRole("button", { name: "Compact list view" })).toHaveAttribute("aria-pressed", "true");
      expect(screen.getByRole("table", { name: "Installed plugins" })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Grid card view" }));
      expect(screen.getByRole("heading", { name: "Essentials" })).toBeInTheDocument();
      expect(screen.queryByRole("table", { name: "Installed plugins" })).not.toBeInTheDocument();
    });

    it.each(["Cards", "List"])("can toggle and configure installed plugins in %s", async (view) => {
      renderPage();
      selectServer();
      if (view === "List") fireEvent.click(screen.getByRole("button", { name: "Compact list view" }));

      fireEvent.click(screen.getByRole("switch", { name: "Disable Essentials" }));
      expect(mockDisableMutate).toHaveBeenCalledWith("plg-1", expect.any(Object));
      fireEvent.click(screen.getByRole("switch", { name: "Enable WorldGuard" }));
      expect(mockEnableMutate).toHaveBeenCalledWith("plg-2", expect.any(Object));
      fireEvent.click(screen.getByTitle("Configure Essentials"));
      await waitFor(() => {
        expect(mockResolveAddonConfig).toHaveBeenCalledWith(
          "srv-1",
          expect.objectContaining({
            addon_kind: "plugin",
            candidates: expect.arrayContaining(["Essentials"]),
          }),
        );
        expect(mockNavigate).toHaveBeenCalledWith("/servers/srv-1/files?path=plugins%2FEssentials");
      });
    });
  });

  describe("smart config and reveal navigation", () => {
    it("resolves config and navigates on Config click without revealing the jar", async () => {
      renderPage();
      selectServer();
      fireEvent.click(screen.getByTitle("Configure Essentials"));
      await waitFor(() => {
        expect(mockNavigate).toHaveBeenCalledWith("/servers/srv-1/files?path=plugins%2FEssentials");
      });
      expect(
        mockNavigate.mock.calls.every(([dest]) => !String(dest).includes("highlight=")),
      ).toBe(true);
    });

    it("shows the not-generated message without navigating on Config click", async () => {
      mockResolveAddonConfig.mockResolvedValue({
        status: "not_generated",
        path: null,
        file: null,
        highlight: null,
        imported_files: 0,
        message: "No config files yet — start the server once to generate them.",
      });
      renderPage();
      selectServer();
      fireEvent.click(screen.getByTitle("Configure Essentials"));
      await waitFor(() => {
        expect(toast).toHaveBeenCalledWith(
          "info",
          "No config yet",
          expect.stringContaining("No config files yet"),
        );
      });
      expect(mockNavigate).not.toHaveBeenCalled();
    });

    it("reveals the jar on card and list-title clicks while Toggle does not reveal", () => {
      renderPage();
      selectServer();
      fireEvent.click(screen.getByRole("switch", { name: "Disable Essentials" }));
      expect(mockDisableMutate).toHaveBeenCalledWith("plg-1", expect.any(Object));
      expect(mockNavigate).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole("heading", { name: "Essentials" }));
      expect(mockNavigate).toHaveBeenCalledWith(
        "/servers/srv-1/files?path=plugins&highlight=Essentials-2.0.0.jar",
      );

      mockNavigate.mockClear();
      fireEvent.click(screen.getByRole("button", { name: "Compact list view" }));
      fireEvent.click(screen.getByText("Essentials"));
      expect(mockNavigate).toHaveBeenCalledWith(
        "/servers/srv-1/files?path=plugins&highlight=Essentials-2.0.0.jar",
      );
    });

    it("handles imported config toast and branch-aware reveals on a working branch", async () => {
      mockResolveAddonConfig.mockResolvedValue({
        status: "imported",
        path: "plugins/Essentials",
        file: null,
        highlight: null,
        imported_files: 2,
        message: null,
      });
      mockPluginsData = [
        { ...mockPlugins[0], is_committed: true },
        { ...mockPlugins[1], is_committed: false },
      ];
      const qc = new QueryClient();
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
          <MemoryRouter initialEntries={["/servers/srv-1/plugins"]}>
            <ServerBranchContext.Provider
              value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), branch: "dev", setBranch: vi.fn(), gitBacked: true }}
            >
              <Routes>
                <Route path="/servers/:serverId/plugins" element={<PluginListPage />} />
              </Routes>
            </ServerBranchContext.Provider>
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(await screen.findByText("Essentials")).toBeInTheDocument();

      fireEvent.click(screen.getByTitle("Configure Essentials"));
      await waitFor(() => {
        expect(mockResolveAddonConfig).toHaveBeenCalledWith(
          "srv-1",
          expect.objectContaining({ branch: "dev" }),
        );
        expect(toast).toHaveBeenCalledWith(
          "info",
          "Config imported",
          expect.stringContaining("Imported 2 generated config file(s) into dev"),
        );
        expect(mockNavigate).toHaveBeenCalledWith(
          "/servers/srv-1/files?path=plugins%2FEssentials&branch=dev",
        );
      });

      mockNavigate.mockClear();
      fireEvent.click(screen.getByRole("heading", { name: "Essentials" }));
      expect(toast).toHaveBeenCalledWith(
        "info",
        "Tracked in lockfile",
        expect.stringContaining("onx-jars.lock.json"),
      );
      expect(mockNavigate).toHaveBeenCalledWith(
        "/servers/srv-1/files?highlight=onx-jars.lock.json&branch=dev",
      );

      mockNavigate.mockClear();
      fireEvent.click(screen.getByRole("heading", { name: "WorldGuard" }));
      expect(mockNavigate).toHaveBeenCalledWith(
        "/servers/srv-1/files?path=plugins&highlight=WorldGuard-1.0.0.jar&branch=dev",
      );
    });
  });

  describe("Drag & drop .jar upload validation", () => {
    it("uploads valid .jar via drag-and-drop and surfaces backend validation errors", async () => {
      const qc = new QueryClient();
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
          <MemoryRouter initialEntries={["/servers/srv-1/plugins"]}>
            <Routes>
              <Route path="/servers/:serverId/plugins" element={<PluginListPage />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const dropzone = document.body;
      const jarFile = new File(["jar-bytes"], "MyPlugin.jar", { type: "application/java-archive" });
      expect(screen.queryByTestId("full-area-drop-overlay")).not.toBeInTheDocument();
      const drag = { dataTransfer: { files: [jarFile], types: ["Files"] } };
      fireEvent.dragEnter(dropzone, drag);
      expect(screen.getByTestId("full-area-drop-overlay")).toBeInTheDocument();
      fireEvent.drop(dropzone, drag);
      expect(screen.queryByTestId("full-area-drop-overlay")).not.toBeInTheDocument();

      await waitFor(() => {
        expect(mockUploadPluginMutateAsync).toHaveBeenCalledWith(jarFile);
      });
      expect(toast).toHaveBeenCalledWith(
        "success",
        "Plugin uploaded",
        expect.stringContaining("DroppedPlugin"),
      );
      await waitFor(() => expect(screen.getByRole("button", { name: "Upload .jar" })).toBeEnabled());

      // Rejects non-.jar client-side without calling backend
      mockUploadPluginMutateAsync.mockClear();
      const txtFile = new File(["hello"], "readme.txt", { type: "text/plain" });
      fireEvent.drop(dropzone, { dataTransfer: { files: [txtFile], types: ["Files"] } });
      expect(mockUploadPluginMutateAsync).not.toHaveBeenCalled();
      expect(toast).toHaveBeenCalledWith(
        "error",
        "Invalid file type",
        expect.stringContaining("not a .jar file"),
      );

      // Surfaces exact backend validation error when JAR is invalid
      mockUploadPluginMutateAsync.mockRejectedValueOnce(
        new Error("Not a valid plugin JAR: missing plugin.yml / paper-plugin.yml / bungee.yml / velocity-plugin.json"),
      );
      const badJar = new File(["corrupt"], "bad.jar", { type: "application/java-archive" });
      fireEvent.drop(dropzone, { dataTransfer: { files: [badJar], types: ["Files"] } });
      await waitFor(() => {
        expect(toast).toHaveBeenCalledWith(
          "error",
          "Failed to upload bad.jar",
          expect.stringContaining("missing plugin.yml"),
        );
      });
    });

    it("blocks drag-and-drop upload on protected main branch and allows working branch", async () => {
      const qc = new QueryClient();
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
      const { unmount } = render(
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={["/servers/srv-1/plugins"]}>
            <ServerBranchContext.Provider value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), branch: "main", setBranch: vi.fn(), gitBacked: true, isMainProtected: true }}>
              <Routes>
                <Route path="/servers/:serverId/plugins" element={<PluginListPage />} />
              </Routes>
            </ServerBranchContext.Provider>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const jarFile = new File(["jar-bytes"], "BranchPlugin.jar", { type: "application/java-archive" });
      const drag = { dataTransfer: { files: [jarFile], types: ["Files"] } };
      expect(screen.getByRole("button", { name: "Upload .jar" })).toBeDisabled();
      fireEvent.dragEnter(document.body, drag);
      expect(screen.queryByTestId("full-area-drop-overlay")).not.toBeInTheDocument();
      fireEvent.drop(document.body, drag);
      expect(mockUploadPluginMutateAsync).not.toHaveBeenCalled();
      unmount();

      // Working branch dev allows drop
      render(
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={["/servers/srv-1/plugins"]}>
            <ServerBranchContext.Provider value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), branch: "dev", setBranch: vi.fn(), gitBacked: true }}>
              <Routes>
                <Route path="/servers/:serverId/plugins" element={<PluginListPage />} />
              </Routes>
            </ServerBranchContext.Provider>
          </MemoryRouter>
        </QueryClientProvider>,
      );
      fireEvent.drop(document.body, {
        dataTransfer: { files: [jarFile], types: ["Files"] },
      });
      await waitFor(() => {
        expect(mockUploadPluginMutateAsync).toHaveBeenCalledWith(jarFile);
      });
    });

    it("allows editing on main when main is not protected", async () => {
      const qc = new QueryClient();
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
          <MemoryRouter initialEntries={["/servers/srv-1/plugins"]}>
            <ServerBranchContext.Provider value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), branch: "main", setBranch: vi.fn(), gitBacked: true, isMainProtected: false }}>
              <Routes>
                <Route path="/servers/:serverId/plugins" element={<PluginListPage />} />
              </Routes>
            </ServerBranchContext.Provider>
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(await screen.findByText("Essentials")).toBeInTheDocument();
      expect(screen.queryByTestId("plugins-main-protected-banner")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Upload .jar" })).not.toBeDisabled();
    });

    it("does not render Change Version or a duplicate marketplace CTA in the header", () => {
      const qc = new QueryClient();
      render(
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={["/servers/srv-1/plugins"]}>
            <Routes>
              <Route path="/servers/:serverId/plugins" element={<PluginListPage />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      expect(screen.queryByTestId("plugins-open-change-version-btn")).not.toBeInTheDocument();
      expect(screen.queryByText("Change Version")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Browse Marketplace" })).toBeInTheDocument();
    });

    it("renders non-plugin guard with Manage Mods link on Fabric servers and never lists mods as plugins", async () => {
      const { useServersList } = await import("@/server_manager/hooks/useServers");
      vi.mocked(useServersList).mockReturnValueOnce({
        data: [{ server_id: "srv-fab", name: "Fabric World", server_type: "fabric" }],
      } as unknown as ReturnType<typeof useServersList>);

      const qc = new QueryClient();
      render(
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={["/servers/srv-fab/plugins"]}>
            <Routes>
              <Route path="/servers/:serverId/plugins" element={<PluginListPage />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const guard = screen.getByTestId("non-plugin-server-guard");
      expect(guard).toHaveTextContent("fabric");
      const modsLink = screen.getByRole("link", { name: "Manage Mods" });
      expect(modsLink).toHaveAttribute("href", "/servers/srv-fab/mods");
      expect(screen.queryByText("Essentials")).not.toBeInTheDocument();
    });
  });
});

import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerModsPage } from "./ServerModsPage";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useLastUsedServerStore } from "@/stores/lastUsedServerStore";
import { toast } from "@/stores/toastStore";
import { CUSTOM_MOD_ICONS_STORAGE_KEY } from "@/server_manager/utils/customModIcons";

const mockNavigate = vi.fn();
const mockResolveAddonConfig = vi.fn();

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>("react-router-dom");
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

vi.mock("@/stores/toastStore", () => ({
  toast: vi.fn(),
}));

vi.mock("@/services/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/api")>();
  const client = actual.createApiClient("http://localhost:8000");
  return {
    ...actual,
    createAuthenticatedApi: () => ({ ...client, resolveAddonConfig: mockResolveAddonConfig }),
  };
});

const mockMods = [
  {
    plugin_id: "mod-1",
    server_id: "srv-mc-100",
    name: "Sodium",
    mod_id: "sodium",
    version: "0.5.8",
    description: "Modern rendering engine",
    author: "JellySquid",
    status: "enabled",
    loader: "fabric",
    is_disabled_on_disk: false,
    warning: "Client-only mod detected — may fail or be ignored on dedicated server",
    dependencies: [],
    installed_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:00:00Z",
    filename: "sodium-fabric-0.5.8.jar",
  },
  {
    plugin_id: "mod-2",
    server_id: "srv-mc-100",
    name: "JEI",
    mod_id: "jei",
    version: "15.2.0.27",
    description: "Just Enough Items",
    author: "mezz",
    status: "disabled",
    loader: "forge",
    is_disabled_on_disk: true,
    warning: null,
    dependencies: [],
    installed_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:00:00Z",
    filename: "jei-1.20.1-forge.jar.disabled",
  },
  {
    plugin_id: "mod-3",
    server_id: "srv-mc-100",
    name: "Cloth Config",
    mod_id: "cloth-config",
    version: "13.0.121",
    description: "Configuration library",
    author: "shedaniel",
    status: "enabled",
    loader: "neoforge",
    is_disabled_on_disk: false,
    warning: null,
    dependencies: [],
    installed_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:00:00Z",
    filename: "cloth-config-neoforge.jar",
  },
];

let mockModsData: Array<(typeof mockMods)[number] & { icon_url?: string | null }> = mockMods;
let mockServersData: Array<{ server_id: string; name: string; server_type?: string }> = [
  { server_id: "srv-mc-100", name: "Modded Server" },
];
let mockIsLoading = false;
let mockError: Error | null = null;
const mockUploadMutate = vi.fn();
const mockUploadMutateAsync = vi.fn();
const mockToggleMutate = vi.fn();
const mockUninstallMutate = vi.fn();

vi.mock("@/server_manager/hooks/useServers", () => ({
  useServersList: vi.fn(() => ({
    data: mockServersData,
  })),
}));

vi.mock("@/server_manager/hooks/usePlugins", () => ({
  usePluginsList: vi.fn(() => ({
    data: mockModsData,
    isLoading: mockIsLoading,
    error: mockError,
  })),
  useUploadPluginOrMod: vi.fn(() => ({
    mutate: mockUploadMutate,
    mutateAsync: mockUploadMutateAsync,
    isPending: false,
  })),
  useToggleModState: vi.fn(() => ({
    mutate: mockToggleMutate,
    isPending: false,
  })),
  useUninstallPlugin: vi.fn(() => ({
    mutate: mockUninstallMutate,
    isPending: false,
  })),
}));

function renderServerModsPage(initialEntry = "/servers/srv-mc-100/mods") {
  const qc = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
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
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/servers/:serverId/mods" element={<ServerModsPage />} />
          <Route path="/mods" element={<ServerModsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ServerModsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUploadMutateAsync.mockResolvedValue({ name: "uploaded" });
    mockResolveAddonConfig.mockResolvedValue({
      status: "found",
      path: "config",
      file: "config/sodium.toml",
      highlight: "sodium.toml",
      imported_files: 0,
      message: null,
    });
    localStorage.clear();
    mockModsData = mockMods;
    mockServersData = [{ server_id: "srv-mc-100", name: "Modded Server" }];
    mockIsLoading = false;
    mockError = null;
    useLastUsedServerStore.setState({ lastUsedServerId: "" });
  });

  it("shows a compact upload action and only shows the overlay during a file drag", () => {
    renderServerModsPage();
    expect(screen.getByRole("heading", { name: "Mods" })).toBeInTheDocument();
    expect(screen.getByText("Browse Marketplace")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Upload .jar" })).toBeEnabled();
    const overlay = "mods-full-area-drop-overlay";
    expect(screen.queryByTestId(overlay)).not.toBeInTheDocument();
    fireEvent.dragEnter(document.body, { dataTransfer: { types: ["text/plain"] } });
    expect(screen.queryByTestId(overlay)).not.toBeInTheDocument();

    const file = new File(["mod"], "sodium.jar");
    const drag = { dataTransfer: { types: ["Files"], files: [file] } };
    fireEvent.dragEnter(document.body, drag);
    expect(screen.getByTestId(overlay)).toBeInTheDocument();
    fireEvent.dragLeave(document.body, drag);
    expect(screen.queryByTestId(overlay)).not.toBeInTheDocument();
    fireEvent.dragEnter(document.body, drag);
    fireEvent.drop(document.body, drag);
    expect(mockUploadMutateAsync).toHaveBeenCalledWith(file);
    expect(screen.queryByTestId(overlay)).not.toBeInTheDocument();
  });

  it("renders mod cards by default with names, IDs, versions, and filenames", () => {
    renderServerModsPage();
    const cards = within(screen.getByRole("list", { name: "Installed mods" }));
    expect(screen.getByRole("button", { name: "Grid card view" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("table", { name: "Installed mods" })).not.toBeInTheDocument();
    expect(cards.getByRole("heading", { name: "Sodium" })).toBeInTheDocument();
    expect(cards.getByText("sodium")).toBeInTheDocument();
    expect(cards.getByText("0.5.8")).toBeInTheDocument();
    expect(cards.getByText("sodium-fabric-0.5.8.jar")).toBeInTheDocument();
    expect(cards.getByRole("heading", { name: "JEI" })).toBeInTheDocument();
    expect(cards.getByRole("heading", { name: "Cloth Config" })).toBeInTheDocument();
  });

  it.each(["list", "table"] as const)("renders loader badges correctly in the %s", (role) => {
    renderServerModsPage();
    if (role === "table") fireEvent.click(screen.getByRole("button", { name: "Compact list view" }));
    const collection = within(screen.getByRole(role, { name: "Installed mods" }));
    expect(collection.getByText("Fabric")).toBeInTheDocument();
    expect(collection.getByText("Forge")).toBeInTheDocument();
    expect(collection.getByText("NeoForge")).toBeInTheDocument();
  });

  it("switches to List, restores it on return, and switches back to Cards", () => {
    const { unmount } = renderServerModsPage();
    fireEvent.click(screen.getByRole("button", { name: "Compact list view" }));
    expect(within(screen.getByRole("table", { name: "Installed mods" })).getByText("Sodium")).toBeInTheDocument();
    unmount();

    renderServerModsPage();
    expect(screen.getByRole("button", { name: "Compact list view" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("table", { name: "Installed mods" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Grid card view" }));
    expect(screen.getByRole("heading", { name: "Sodium" })).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Installed mods" })).not.toBeInTheDocument();
  });

  it("renders client-only warning badge when warning is present", () => {
    renderServerModsPage();
    const warningBadges = screen.getAllByText("Client-only");
    expect(warningBadges.length).toBe(1);
    expect(warningBadges[0].closest("span")).toHaveAttribute(
      "title",
      "Client-only mod detected — may fail or be ignored on dedicated server",
    );
  });

  it("handles status toggle clicks and invokes toggle mutation", () => {
    renderServerModsPage();
    const sodiumToggle = screen.getByRole("switch", { name: "Disable Sodium" });
    expect(sodiumToggle).toHaveAttribute("aria-checked", "true");

    fireEvent.click(sodiumToggle);
    expect(mockToggleMutate).toHaveBeenCalledWith(
      {
        mod_id: "sodium",
        plugin_id: "mod-1",
        enabled: false,
      },
      expect.any(Object),
    );
  });

  it("handles enabling a disabled mod", () => {
    renderServerModsPage();
    const jeiToggle = screen.getByRole("switch", { name: "Enable JEI" });
    expect(jeiToggle).toHaveAttribute("aria-checked", "false");

    fireEvent.click(jeiToggle);
    expect(mockToggleMutate).toHaveBeenCalledWith(
      {
        mod_id: "jei",
        plugin_id: "mod-2",
        enabled: true,
      },
      expect.any(Object),
    );
  });

  it("handles custom jar file upload via file input", () => {
    renderServerModsPage();
    const fileInput = screen.getByTestId("mod-file-input");
    const testFile = new File(["dummy content"], "iris-1.7.0.jar", { type: "application/java-archive" });

    fireEvent.change(fileInput, { target: { files: [testFile] } });
    expect(mockUploadMutateAsync).toHaveBeenCalledWith(testFile);
  });

  it("rejects non-jar files on upload with toast error", () => {
    renderServerModsPage();
    const fileInput = screen.getByTestId("mod-file-input");
    const invalidFile = new File(["not a jar"], "malicious.exe", { type: "application/octet-stream" });

    fireEvent.change(fileInput, { target: { files: [invalidFile] } });
    expect(mockUploadMutateAsync).not.toHaveBeenCalled();
    expect(toast).toHaveBeenCalledWith("error", "Invalid file", "Only .jar mod files are supported.");
  });

  it("uploads multiple jar files sequentially with progress feedback", async () => {
    let resolveFirst: (value: { name: string }) => void = () => {};
    const firstUpload = new Promise<{ name: string }>((resolve) => {
      resolveFirst = resolve;
    });
    mockUploadMutateAsync
      .mockImplementationOnce(() => firstUpload)
      .mockResolvedValueOnce({ name: "second" });

    renderServerModsPage();
    const fileInput = screen.getByTestId("mod-file-input");
    const firstFile = new File(["a"], "alpha.jar");
    const secondFile = new File(["b"], "beta.jar");

    fireEvent.change(fileInput, { target: { files: [firstFile, secondFile] } });

    expect(mockUploadMutateAsync).toHaveBeenCalledTimes(1);
    expect(mockUploadMutateAsync).toHaveBeenCalledWith(firstFile);
    expect(screen.getByTestId("mods-upload-progress")).toHaveTextContent("Uploading 1 of 2");
    expect(screen.getByTestId("mods-upload-progress")).toHaveTextContent("alpha.jar");

    resolveFirst({ name: "first" });

    await waitFor(() => {
      expect(mockUploadMutateAsync).toHaveBeenCalledTimes(2);
    });
    expect(mockUploadMutateAsync).toHaveBeenLastCalledWith(secondFile);

    await waitFor(() => {
      expect(screen.queryByTestId("mods-upload-progress")).not.toBeInTheDocument();
    });
    expect(toast).toHaveBeenCalledWith("success", "Mod uploaded", '"alpha.jar" uploaded successfully.');
    expect(toast).toHaveBeenCalledWith("success", "Mod uploaded", '"beta.jar" uploaded successfully.');
  });

  it("reports aggregated failures after a multi-file upload", async () => {
    mockUploadMutateAsync
      .mockRejectedValueOnce(new Error("bad jar"))
      .mockResolvedValueOnce({ name: "ok" });

    renderServerModsPage();
    const fileInput = screen.getByTestId("mod-file-input");
    fireEvent.change(fileInput, {
      target: {
        files: [new File(["a"], "broken.jar"), new File(["b"], "fine.jar")],
      },
    });

    await waitFor(() => {
      expect(toast).toHaveBeenCalledWith("error", "Upload failed", "broken.jar: bad jar");
    });
    expect(mockUploadMutateAsync).toHaveBeenCalledTimes(2);
  });

  it("hands mrpack drops to the modpack wizard instead of jar upload", async () => {
    renderServerModsPage();
    const packFile = new File(["pack"], "example-pack.mrpack");
    const drag = { dataTransfer: { types: ["Files"], files: [packFile] } };
    fireEvent.dragEnter(document.body, drag);
    fireEvent.drop(document.body, drag);

    expect(mockUploadMutateAsync).not.toHaveBeenCalled();
    expect(await screen.findByTestId("modpack-install-modal")).toBeInTheDocument();
    expect(screen.getByText("example-pack.mrpack")).toBeInTheDocument();
  });

  it("filters mods by search query", () => {
    renderServerModsPage();
    const searchInput = screen.getByPlaceholderText("Filter installed mods...");
    fireEvent.change(searchInput, { target: { value: "Sodium" } });

    expect(screen.getByText("Sodium")).toBeInTheDocument();
    expect(screen.queryByText("JEI")).not.toBeInTheDocument();
    expect(screen.queryByText("Cloth Config")).not.toBeInTheDocument();
  });

  it("filters trimmed/case-insensitive across name/ID/file/description, shows count, echoes no-match query, and resets search+page via Clear/Escape", () => {
    mockModsData = Array.from({ length: 20 }, (_, i) => ({
      ...mockMods[0],
      plugin_id: `mod-${i + 1}`,
      name: i === 18 ? "Lithium" : `Mod Item ${i + 1}`,
      mod_id: i === 18 ? "lithium" : `mod-id-${i + 1}`,
      filename: i === 18 ? "lithium-mc1.21.jar" : `mod-${i + 1}.jar`,
      description: i === 18 ? "Server physics optimizer" : `Description ${i + 1}`,
    }));

    renderServerModsPage();
    // Navigate to page 2 first
    fireEvent.click(screen.getByRole("button", { name: "Page 2" }));
    expect(screen.getByText("Lithium")).toBeInTheDocument();

    const searchInput = screen.getByRole("searchbox", {
      name: "Filter installed mods",
    }) as HTMLInputElement;

    // Trimmed, case-insensitive match on description
    fireEvent.change(searchInput, { target: { value: "  PHYSICS OPTIMIZER  " } });
    expect(screen.getByTestId("mods-search-count")).toHaveTextContent("Showing 1 of 20 mods");
    expect(screen.getByText("Lithium")).toBeInTheDocument();
    expect(screen.queryByText("Mod Item 1")).not.toBeInTheDocument();

    // No-match empty state echoes trimmed query and offers Clear search
    fireEvent.change(searchInput, { target: { value: "  nonexistent-mod  " } });
    expect(screen.getByText('No mods matched "nonexistent-mod".')).toBeInTheDocument();
    fireEvent.click(screen.getByText("Clear search"));
    expect(searchInput.value).toBe("");
    expect(screen.getByText("Mod Item 1")).toBeInTheDocument();

    // Escape clears search and keeps page reset to 1
    fireEvent.change(searchInput, { target: { value: "lithium" } });
    expect(screen.getByTestId("mods-search-count")).toHaveTextContent("Showing 1 of 20 mods");
    fireEvent.keyDown(searchInput, { key: "Escape", code: "Escape" });
    expect(searchInput.value).toBe("");
    expect(screen.getByText("Mod Item 1")).toBeInTheDocument();

    // Clear button (×) inside search input also resets search & page
    fireEvent.click(screen.getByRole("button", { name: "Page 2" }));
    fireEvent.change(searchInput, { target: { value: "lithium-mc1.21.jar" } });
    expect(screen.getByText("Lithium")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear filter" }));
    expect(searchInput.value).toBe("");
    expect(screen.getByText("Mod Item 1")).toBeInTheDocument();
  });

  it.each(["Cards", "List"])("uses inline two-click Sure? confirmation to uninstall in %s", (view) => {
    renderServerModsPage();
    if (view === "List") fireEvent.click(screen.getByRole("button", { name: "Compact list view" }));
    const deleteButton = screen.getByRole("button", { name: "Uninstall Sodium" });
    fireEvent.click(deleteButton);

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(deleteButton).toHaveTextContent("Sure?");
    expect(mockUninstallMutate).not.toHaveBeenCalled();

    fireEvent.click(deleteButton);
    expect(mockUninstallMutate).toHaveBeenCalledWith("mod-1", expect.any(Object));
  });

  it("renders empty state when no mods are installed", () => {
    mockModsData = [];
    renderServerModsPage();
    expect(screen.getByText("No mods found")).toBeInTheDocument();
    expect(screen.getByText("Upload a mod or browse the marketplace to get started.")).toBeInTheDocument();
  });

  it("renders server selector when no serverId in route", () => {
    renderServerModsPage("/mods");
    expect(screen.getByLabelText("Choose a server")).toBeInTheDocument();
  });

  it("provides an accessible name on the hidden file input element", () => {
    renderServerModsPage();
    const fileInput = screen.getByLabelText("Choose custom mod jar file");
    expect(fileInput).toBeInTheDocument();
    expect(fileInput).toHaveAttribute("type", "file");
  });

  it("hides Install Modpack and shows Manage Plugins banner on Paper servers", () => {
    mockServersData = [{ server_id: "srv-paper-1", name: "Paper Server", server_type: "paper" }];
    renderServerModsPage("/servers/srv-paper-1/mods");

    expect(screen.queryByTestId("open-modpack-wizard-btn")).not.toBeInTheDocument();
    expect(screen.queryByTestId("open-safe-upgrade-wizard-btn")).not.toBeInTheDocument();
    const banner = screen.getByTestId("non-modded-server-banner");
    expect(banner).toHaveTextContent("paper");
    const pluginsLink = screen.getByRole("link", { name: "Manage Plugins" });
    expect(pluginsLink).toHaveAttribute("href", "/servers/srv-paper-1/plugins");
  });

  it("shows Install Modpack action on modded Fabric servers without non-modded banner", () => {
    mockServersData = [{ server_id: "srv-fabric-1", name: "Fabric Server", server_type: "fabric" }];
    renderServerModsPage("/servers/srv-fabric-1/mods");

    expect(screen.getByTestId("open-modpack-wizard-btn")).toBeInTheDocument();
    expect(screen.queryByTestId("non-modded-server-banner")).not.toBeInTheDocument();
  });

  it("does not show a Change Version button or branch badge in the header", () => {
    mockServersData = [{ server_id: "srv-paper-1", name: "Paper Server", server_type: "paper" }];
    renderServerModsPage("/servers/srv-paper-1/mods");
    expect(screen.queryByText("Change Version")).not.toBeInTheDocument();
    expect(screen.queryByTestId("mods-branch-badge")).not.toBeInTheDocument();
  });

  it("disables both upload paths on protected main", () => {
    mockServersData = [{ server_id: "srv-1", name: "Fabric Server", server_type: "fabric" }];
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-1/mods"]}>
          <ServerBranchContext.Provider
            value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), branch: "main", setBranch: vi.fn(), gitBacked: true, serverMode: "advanced", isMainProtected: true }}
          >
            <Routes>
              <Route path="/servers/:serverId/mods" element={<ServerModsPage />} />
            </Routes>
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByRole("button", { name: "Upload .jar" })).toBeDisabled();
    expect(screen.getByTestId("mods-main-protected-banner")).toHaveTextContent(
      "Branch \u201Cmain\u201D is protected",
    );
    const drag = { dataTransfer: { types: ["Files"], files: [new File(["mod"], "mod.jar")] } };
    fireEvent.dragEnter(document.body, drag);
    expect(screen.queryByTestId("mods-full-area-drop-overlay")).not.toBeInTheDocument();
    fireEvent.drop(document.body, drag);
    expect(mockUploadMutateAsync).not.toHaveBeenCalled();
  });

  it("allows uploads on main when main is not protected", () => {
    mockServersData = [{ server_id: "srv-1", name: "Fabric Server", server_type: "fabric" }];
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
        <MemoryRouter initialEntries={["/servers/srv-1/mods"]}>
          <ServerBranchContext.Provider
            value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), branch: "main", setBranch: vi.fn(), gitBacked: true, serverMode: "advanced", isMainProtected: false }}
          >
            <Routes>
              <Route path="/servers/:serverId/mods" element={<ServerModsPage />} />
            </Routes>
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.queryByTestId("mods-main-protected-banner")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Upload .jar" })).not.toBeDisabled();
  });

  it("renders mod icon_url (https and data URI) and resets error state when icon_url updates", () => {
    mockModsData = [
      {
        ...mockMods[0],
        icon_url: "https://cdn.modrinth.com/data/sodium/icon.png",
      },
    ];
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

    const renderUi = () => (
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-mc-100/mods"]}>
          <Routes>
            <Route path="/servers/:serverId/mods" element={<ServerModsPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    const { rerender } = render(renderUi());
    const img = screen.getByAltText("Sodium icon") as HTMLImageElement;
    expect(img).toHaveAttribute("src", "https://cdn.modrinth.com/data/sodium/icon.png");

    fireEvent.error(img);
    expect(screen.queryByAltText("Sodium icon")).not.toBeInTheDocument();

    // Updating icon_url to a data URI resets the error state and renders the new icon
    mockModsData = [
      {
        ...mockMods[0],
        icon_url: "data:image/png;base64,iVBORw0KGgo=",
      },
    ];
    rerender(renderUi());
    const recoveredImg = screen.getByAltText("Sodium icon") as HTMLImageElement;
    expect(recoveredImg).toHaveAttribute("src", "data:image/png;base64,iVBORw0KGgo=");
  });

  it("supports setting a custom icon via file drop or input and clearing it back to default", async () => {
    mockModsData = [
      {
        ...mockMods[0],
        icon_url: "https://cdn.modrinth.com/data/sodium/icon.png",
      },
    ];

    const fakeDataUrl = "data:image/webp;base64,UklGRh4AAABXRUJQVlA4";
    const origCreateObjectUrl = URL.createObjectURL;
    const origRevokeObjectUrl = URL.revokeObjectURL;
    const origImage = globalThis.Image;
    const origGetContext = HTMLCanvasElement.prototype.getContext;
    const origToDataURL = HTMLCanvasElement.prototype.toDataURL;

    URL.createObjectURL = vi.fn(() => "blob:mock-icon");
    URL.revokeObjectURL = vi.fn();
    globalThis.Image = class MockImage {
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      set src(_val: string) {
        queueMicrotask(() => this.onload?.());
      }
    } as unknown as typeof Image;
    HTMLCanvasElement.prototype.getContext = vi.fn(
      () =>
        ({
          clearRect: vi.fn(),
          drawImage: vi.fn(),
        }) as unknown as CanvasRenderingContext2D,
    ) as unknown as typeof HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.toDataURL = vi.fn(() => fakeDataUrl);

    try {
      renderServerModsPage();
      const setBtn = screen.getByRole("button", { name: "Set custom icon for Sodium" });
      const iconTile = setBtn.parentElement!;
      const iconFile = new File(["pngbytes"], "custom.png", { type: "image/png" });

      fireEvent.drop(iconTile, { dataTransfer: { files: [iconFile] } });

      await waitFor(() => {
        expect(screen.getByAltText("Sodium icon")).toHaveAttribute("src", fakeDataUrl);
      });
      expect(localStorage.getItem(CUSTOM_MOD_ICONS_STORAGE_KEY)).toContain(fakeDataUrl);

      fireEvent.click(screen.getByRole("button", { name: "Compact list view" }));
      const list = within(screen.getByRole("table", { name: "Installed mods" }));
      expect(list.getByAltText("Sodium icon")).toHaveAttribute("src", fakeDataUrl);

      const resetBtn = screen.getByRole("button", { name: "Reset custom icon" });
      fireEvent.click(resetBtn);

      expect(screen.getByAltText("Sodium icon")).toHaveAttribute(
        "src",
        "https://cdn.modrinth.com/data/sodium/icon.png",
      );
      expect(screen.queryByRole("button", { name: "Reset custom icon" })).not.toBeInTheDocument();

      // Also test setting via the hidden file input
      const input = screen.getByLabelText("Upload custom icon for Sodium");
      fireEvent.change(input, { target: { files: [iconFile] } });
      await waitFor(() => {
        expect(screen.getByAltText("Sodium icon")).toHaveAttribute("src", fakeDataUrl);
      });
    } finally {
      URL.createObjectURL = origCreateObjectUrl;
      URL.revokeObjectURL = origRevokeObjectUrl;
      globalThis.Image = origImage;
      HTMLCanvasElement.prototype.getContext = origGetContext;
      HTMLCanvasElement.prototype.toDataURL = origToDataURL;
    }
  });

  it("renders the Installed Mods pill with Config and Uninstall actions and no toggle text label on cards", () => {
    renderServerModsPage();
    expect(screen.getByText("Installed Mods")).toBeInTheDocument();
    expect(screen.getByText("Installed Mods").parentElement?.textContent).toContain("3");
    expect(screen.getAllByRole("button", { name: "Config" })).toHaveLength(3);
    expect(screen.getAllByLabelText(/Uninstall/)).toHaveLength(3);
    expect(screen.queryByText("Enabled")).not.toBeInTheDocument();
    expect(screen.queryByText("Disabled")).not.toBeInTheDocument();
  });

  it("resolves config on Config click and navigates to the resolved file", async () => {
    renderServerModsPage();
    fireEvent.click(screen.getByTitle("Configure Sodium"));
    await waitFor(() => {
      expect(mockResolveAddonConfig).toHaveBeenCalledWith(
        "srv-mc-100",
        expect.objectContaining({
          addon_kind: "mod",
          candidates: expect.arrayContaining(["sodium", "Sodium"]),
        }),
      );
      expect(mockNavigate).toHaveBeenCalledWith(
        "/servers/srv-mc-100/files?path=config&file=config%2Fsodium.toml&highlight=sodium.toml",
      );
    });
  });

  it("shows the protected-branch message without navigating on Config click", async () => {
    mockResolveAddonConfig.mockResolvedValue({
      status: "protected_branch",
      path: null,
      file: null,
      highlight: null,
      imported_files: 0,
      message:
        "Config was generated on the live server. Switch to a branch or unprotect main to import and edit it.",
    });
    renderServerModsPage();
    fireEvent.click(screen.getByTitle("Configure Sodium"));
    await waitFor(() => {
      expect(toast).toHaveBeenCalledWith(
        "info",
        "Config is on the live server",
        expect.stringContaining("Config was generated on the live server"),
      );
    });
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it("reveals the mod jar on card and list-title clicks while inner controls do not reveal", () => {
    renderServerModsPage();
    fireEvent.click(screen.getByRole("switch", { name: "Disable Sodium" }));
    expect(mockNavigate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Set custom icon for Sodium" }));
    expect(mockNavigate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("heading", { name: "Sodium" }));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/servers/srv-mc-100/files?path=mods&highlight=sodium-fabric-0.5.8.jar",
    );

    mockNavigate.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Compact list view" }));
    fireEvent.click(screen.getByText("Sodium"));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/servers/srv-mc-100/files?path=mods&highlight=sodium-fabric-0.5.8.jar",
    );
  });

  it("reveals the lockfile on a working branch for committed mods", async () => {
    mockModsData = [
      { ...mockMods[0], is_committed: true } as unknown as (typeof mockMods)[number],
    ];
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
        <MemoryRouter initialEntries={["/servers/srv-mc-100/mods"]}>
          <ServerBranchContext.Provider
            value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), branch: "dev", setBranch: vi.fn(), gitBacked: true }}
          >
            <Routes>
              <Route path="/servers/:serverId/mods" element={<ServerModsPage />} />
            </Routes>
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("heading", { name: "Sodium" }));
    expect(toast).toHaveBeenCalledWith(
      "info",
      "Tracked in lockfile",
      expect.stringContaining("onx-jars.lock.json"),
    );
    expect(mockNavigate).toHaveBeenCalledWith(
      "/servers/srv-mc-100/files?highlight=onx-jars.lock.json&branch=dev",
    );
  });
});

